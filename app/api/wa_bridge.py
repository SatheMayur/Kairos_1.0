"""WhatsApp bridge API — used by the Baileys bridge process (polling architecture).

The bridge (bridge.js) calls these endpoints every few seconds:
  GET  /wa/poll          — fetch PENDING outgoing messages
  POST /wa/ack           — mark messages as SENT or FAILED
  POST /wa/inbound       — deliver inbound WhatsApp message to the pipeline

This eliminates the need for any public URL on the bridge machine.
"""
import asyncio
import random
import time
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.deps import get_db, require_role
from app.config import get_settings
from app.models.candidate import Candidate
from app.models.job import Job
from app.models.outreach import OutreachLog, OutreachChannel, OutreachStatus
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.models.wa_queue import WAQueue, WAQueueStatus
from app.utils.logging import get_logger
from app.utils.phone import norm_phone, normalize_indian_mobile

router = APIRouter(prefix="/wa", tags=["whatsapp-bridge"])
logger = get_logger(__name__)
settings = get_settings()

BRIDGE_SECRET = settings.bridge_api_secret

# Roles allowed to send/relink/change WhatsApp settings from the dashboard —
# everyone except READ_ONLY (who must not be able to message candidates as the
# company or unlink the device). The bridge's own poll/ack/inbound endpoints are
# unaffected: they are public + bridge-key authed, not part of this set.
_WA_SENDER_ROLES = ("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")

_last_claim_ts: float = 0.0   # monotonic ts of the last message handed to the bridge

# Serializes the claim step of /wa/poll. Without it, two overlapping polls
# (bridge poll ticks every 3 s regardless of how long the previous one took)
# can both SELECT the same PENDING rows before either claim commits — and the
# same message goes out twice. asyncio.Lock is enough: the app runs as a
# single local process.
_poll_lock = asyncio.Lock()


def _auth(x_bridge_key: str = Header(default="")):
    if not BRIDGE_SECRET or x_bridge_key != BRIDGE_SECRET:
        raise HTTPException(status_code=401, detail="Invalid bridge key")


@router.get("/poll")
async def poll_queue(
    db: AsyncSession = Depends(get_db),
    _: None = Depends(_auth),
):
    """Return up to 20 PENDING outgoing messages and CLAIM them, so the bridge's
    next 3-second poll never re-fetches (and re-sends) the same message before the
    ack lands. A claim that goes unacked for 3 min is retried (max 3 attempts),
    so a crashed send isn't lost — but a slow ack can't cause duplicate sends."""
    from app.models.wa_connection import WaConnection

    # Query FIRST, mutate after: dirtying a row before a SELECT makes SQLAlchemy
    # autoflush mid-query ("raised as a result of Query-invoked autoflush"), and
    # the every-3s heartbeat UPDATE then collides with concurrent polls on sqlite.
    now = datetime.utcnow()

    # ── Anti-ban throttle (Kirti): hand the bridge ONE message at a time, with a
    # human-ish gap between sends. Burst-sending a backlog right after linking is
    # the classic pattern Meta bans unofficial-API numbers for. Gap jitters
    # 1.0–1.5× so the cadence never looks machine-regular. Set
    # WA_SEND_MIN_GAP_SECONDS=0 to disable.
    global _last_claim_ts

    async with _poll_lock:               # one claim at a time — overlapping polls must not double-hand a row
        gap = settings.wa_send_min_gap_seconds
        throttled = bool(
            gap > 0 and _last_claim_ts
            and (time.monotonic() - _last_claim_ts) < gap * (1 + random.random() * 0.5)
        )

        rows = []
        if not throttled:
            stale = now - timedelta(minutes=3)
            res = await db.execute(
                select(WAQueue)
                .where(
                    WAQueue.status == WAQueueStatus.PENDING,
                    or_(WAQueue.last_retry_at.is_(None), WAQueue.last_retry_at < stale),  # unclaimed or stale
                    WAQueue.retry_count < 3,                                              # give up after 3 tries
                )
                .order_by(WAQueue.created_at)
                .limit(1 if gap > 0 else 20)
            )
            rows = res.scalars().all()
            if rows and gap > 0:
                _last_claim_ts = time.monotonic()

        # ── Dead-letter: exhausted rows must not sit invisible forever ─────
        # A row that used all 3 claims and never got a SENT/FAILED ack would
        # otherwise stay PENDING but be excluded from every future poll —
        # invisible in the queue and in the failed count. Surface it as FAILED
        # so the dashboard shows it and a human can retry deliberately.
        dead_res = await db.execute(
            select(WAQueue).where(
                WAQueue.status == WAQueueStatus.PENDING,
                WAQueue.retry_count >= 3,
                WAQueue.last_retry_at.isnot(None),
                WAQueue.last_retry_at < now - timedelta(minutes=3),
            )
        )
        for r in dead_res.scalars().all():
            r.status = WAQueueStatus.FAILED
            r.error = r.error or "no ack after 3 send attempts — delivery unknown (dead-letter)"
            logger.warning("WA queue item %d dead-lettered after 3 unacked attempts (phone=%s)", r.id, r.phone)

        conn_row = await db.get(WaConnection, 1)
        if conn_row:
            conn_row.last_poll_at = now      # bridge heartbeat

        # ── Just-in-time validation: check live job/candidate state ────────
        # Messages for closed/paused jobs or rejected/hired candidates are
        # CANCELLED here and never sent. Legacy rows (no job_id) pass through.
        from app.services.wa_queue_validator import validate_queue_item
        from app.services.conversation_policy import gate_check_for_send, record_event
        from app.models.conversation import Conversation

        valid_rows = []
        for r in rows:
            is_valid, cancel_reason = await validate_queue_item(
                db, job_id=r.job_id, candidate_id=r.candidate_id,
            )
            # ── Ownership pre-send gate (AI rows only) ──────────────────────
            # Last line of defence: the check and the claim commit together
            # under _poll_lock, so a recruiter takeover between queueing and
            # this poll kills the message here instead of sending over them.
            if is_valid and (r.origin or "SYSTEM") == "AI":
                conv = (await db.get(Conversation, r.conversation_id)) if r.conversation_id else None
                gate_ok, gate_reason = gate_check_for_send(conv, r, now)
                if not gate_ok:
                    is_valid, cancel_reason = False, gate_reason
                    if r.conversation_id:
                        await record_event(
                            db, r.conversation_id, "GATE_BLOCKED",
                            reason=gate_reason, payload={"queue_id": r.id},
                        )
            if is_valid:
                r.last_retry_at = now        # claim: stops the next poll re-sending
                r.retry_count = (r.retry_count or 0) + 1
                r.claimed_at = now
                valid_rows.append(r)
            else:
                r.status = WAQueueStatus.CANCELLED
                r.cancel_reason = cancel_reason
                logger.warning(
                    "WA queue item %d CANCELLED at poll time: %s (phone=%s job=%s candidate=%s)",
                    r.id, cancel_reason, r.phone, r.job_id, r.candidate_id,
                )

        await db.commit()                    # persist claims + cancellations
    return [{"id": r.id, "phone": r.phone, "message": r.message} for r in valid_rows]


@router.get("/command")
async def get_pending_command(
    db: AsyncSession = Depends(get_db),
    _: None = Depends(_auth),
):
    """Bridge polls this for one-shot commands (e.g. RELINK, PAIR). Consumed once."""
    from app.models.wa_connection import WaConnection
    row = await db.get(WaConnection, 1)
    cmd = row.pending_command if row else None
    phone = row.pair_phone if row else None
    if row and cmd:
        row.pending_command = None
    return {"command": cmd, "phone": phone}


@router.post("/ack")
async def ack_messages(
    payload: dict,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(_auth),
):
    """Bridge reports send results. payload: {results: [{id, status, msg_id?, error?}]}

    Idempotent: the bridge may replay an ack after a failed/late delivery
    (durable ack backlog), so a result can arrive more than once and possibly
    after the row moved on. Rules:
      - already SENT → keep SENT (only fill in a missing wa_msg_id)
      - CANCELLED    → never resurrect into FAILED (a FAILED row is retryable);
                       but if the bridge really sent it, record SENT — truth
                       over intent, the message did go out.
    """
    results = payload.get("results", [])
    for item in results:
        row = await db.get(WAQueue, item["id"])
        if not row:
            continue
        was_sent = item["status"] == "sent"
        if row.status == WAQueueStatus.SENT:
            if was_sent and item.get("msg_id") and not row.wa_msg_id:
                row.wa_msg_id = str(item["msg_id"])[:160]
            continue                      # replayed ack — already recorded
        if row.status == WAQueueStatus.CANCELLED and not was_sent:
            continue                      # stays CANCELLED — don't re-enter the retry loop
        if row.status == WAQueueStatus.CANCELLED and was_sent:
            logger.warning(
                "WA queue item %d was CANCELLED but the bridge already sent it (phone=%s)",
                row.id, row.phone,
            )
        row.status = WAQueueStatus.SENT if was_sent else WAQueueStatus.FAILED
        row.sent_at = datetime.utcnow()
        row.error = item.get("error")
        # WhatsApp message id — lets delivery/read receipts find this row later
        if item.get("msg_id"):
            row.wa_msg_id = str(item["msg_id"])[:160]
    return {"acked": len(results)}


@router.post("/receipt")
async def delivery_receipts(
    payload: dict,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(_auth),
):
    """Bridge reports real WhatsApp delivery/read receipts.

    payload: {receipts: [{msg_id, type: "delivered"|"read"}]}
    Only ever moves state forward (delivered -> read); never fabricates status.
    """
    from sqlalchemy import select as sa_select
    receipts = payload.get("receipts", [])
    updated = 0
    now = datetime.utcnow()
    for item in receipts:
        msg_id = str(item.get("msg_id") or "")[:160]
        kind = item.get("type")
        if not msg_id or kind not in ("delivered", "read"):
            continue
        row = (await db.execute(
            sa_select(WAQueue).where(WAQueue.wa_msg_id == msg_id)
        )).scalars().first()
        if not row:
            continue
        if row.delivered_at is None:
            row.delivered_at = now
        if kind == "read" and row.read_at is None:
            row.read_at = now
        updated += 1
    return {"updated": updated}


@router.post("/inbound")
async def inbound_message(
    payload: dict,
    _: None = Depends(_auth),
):
    """Bridge POSTs inbound WhatsApp messages here. Re-routes to webhook handler."""
    from app.api.webhook import _handle_inbound
    from_jid = payload.get("from", "")
    body_text = payload.get("body", "").strip()
    session = payload.get("session", "default")
    raw_jid = payload.get("raw_jid")
    push_name = payload.get("push_name")
    message_id = payload.get("message_id")
    if not from_jid or not body_text:
        return {"status": "ignored"}
    # Process inline — do NOT fire-and-forget. On serverless the function is frozen
    # the moment it returns, so a detached asyncio task would never finish and the
    # auto-reply would never be sent. The handler is fast (DB ops + queue insert).
    try:
        await _handle_inbound(from_jid, body_text, session, raw_jid=raw_jid,
                              push_name=push_name, message_id=message_id)
    except Exception as exc:
        logger.error("Inbound handler failed for %s: %s", from_jid, exc)
        # A failure must not look like success: 503 tells the sender to retry,
        # and the handler has already released the message so a retry is processed.
        raise HTTPException(status_code=503, detail="Inbound message not processed; retry")
    return {"status": "processed"}


@router.get("/inbound-trace")
async def wa_inbound_trace(db: AsyncSession = Depends(get_db)):
    """Recent inbound-handling steps — shows whether replies arrive and how they're handled."""
    from app.models.watchdog import WatchdogLog
    res = await db.execute(
        select(WatchdogLog).where(WatchdogLog.check_name == "wa_inbound")
        .order_by(WatchdogLog.ran_at.desc()).limit(25)
    )
    return [
        {"at": r.ran_at.isoformat() if r.ran_at else None, "step": r.status, "detail": r.detail}
        for r in res.scalars().all()
    ]


@router.get("/status")
async def bridge_status(_: None = Depends(_auth)):
    """Returns 200 if the bridge API is reachable (used by bridge health check)."""
    return {"status": "ok"}


# ── Dashboard endpoints (no auth — used by /ui/whatsapp) ──────────────────

@router.get("/dashboard/stats")
async def wa_dashboard_stats(db: AsyncSession = Depends(get_db)):
    """KPI counts for the WhatsApp dashboard."""
    # Queue stats
    q_res = await db.execute(select(WAQueue))
    queue_rows = q_res.scalars().all()
    q_pending = sum(1 for r in queue_rows if r.status == WAQueueStatus.PENDING)
    q_sent    = sum(1 for r in queue_rows if r.status == WAQueueStatus.SENT)
    q_failed  = sum(1 for r in queue_rows if r.status == WAQueueStatus.FAILED)

    # Outreach log WA stats
    ol_res = await db.execute(
        select(OutreachLog).where(OutreachLog.channel == OutreachChannel.WHATSAPP)
    )
    wa_logs = ol_res.scalars().all()
    # Whole-word + negation-aware: the old substring check counted
    # "No, not interested" as interested ("interested" is a substring).
    import re as _re
    _neg = _re.compile(r"not\s+interested|no\s+interest|don'?t\s+want|not\s+looking")
    _pos = _re.compile(r"\b(?:yes|haan|interested|ok|okay|sure)\b")
    interested = sum(
        1 for l in wa_logs
        if l.reply_text and not _neg.search(l.reply_text.lower()) and _pos.search(l.reply_text.lower())
    )

    # "Candidates replied" = anyone who has sent us an inbound message. Count
    # distinct candidates with an inbound in a conversation (covers people who
    # messaged in first), plus outreach logs marked REPLIED.
    #
    # Excluded when the sender-identity check (see app.services.sender_identity)
    # found EVERY inbound from that candidate to be a business account,
    # automated bot, or wrong number — e.g. the confirmed Nirmaya Care /
    # whatauto.ai auto-reply that was previously counted as candidate Rahul
    # Srivastava's own reply. A candidate with no identity checks at all
    # (conversations that predate this feature) is never excluded by this —
    # only a confirmed non-candidate signal removes them.
    from app.models.conversation import Conversation
    from app.models.sender_identity import SenderIdentityCheck
    convs = (await db.execute(select(Conversation))).scalars().all()

    identity_checks = (await db.execute(select(SenderIdentityCheck))).scalars().all()
    _non_candidate_types = {"BUSINESS_ACCOUNT", "AUTOMATED_BOT", "WRONG_NUMBER"}
    _types_by_candidate: dict = {}
    for c in identity_checks:
        _types_by_candidate.setdefault(c.candidate_id, set()).add(c.sender_type)

    def _confirmed_non_candidate(candidate_id) -> bool:
        types = _types_by_candidate.get(candidate_id)
        return bool(types) and types.issubset(_non_candidate_types)

    repliers = {cv.candidate_id for cv in convs
                if any(h.get("dir") == "in" for h in (cv.history or []))
                and not _confirmed_non_candidate(cv.candidate_id)}
    repliers |= {l.candidate_id for l in wa_logs if l.status == OutreachStatus.REPLIED}
    replied = len(repliers)

    business_account_replies = sum(
        1 for types in _types_by_candidate.values() if "BUSINESS_ACCOUNT" in types)
    automated_bot_replies = sum(
        1 for types in _types_by_candidate.values() if "AUTOMATED_BOT" in types)
    wrong_number_replies = sum(
        1 for types in _types_by_candidate.values() if "WRONG_NUMBER" in types)
    unverified_contact_replies = sum(
        1 for types in _types_by_candidate.values() if "UNVERIFIED_CONTACT" in types)

    return {
        "queue_pending": q_pending,
        "queue_sent": q_sent,
        "queue_failed": q_failed,
        "outreach_sent": len(wa_logs),
        "replied": replied,
        "interested": interested,
        "business_account_replies": business_account_replies,
        "automated_bot_replies": automated_bot_replies,
        "wrong_number_replies": wrong_number_replies,
        "unverified_contact_replies": unverified_contact_replies,
    }


# Stage ordering for picking the "furthest reached" status within one thread.
# NEEDS_HUMAN is handled separately (attention flag wins the badge), so it is
# deliberately not ranked here.
_STAGE_RANK = {
    "PENDING": 1, "NEW": 1, "NEW_LEAD": 1, "NOT_INTERESTED": 1, "SHORTLISTED": 2, "CONTACTED": 2,
    "ACTIVE": 3, "QUERY_PENDING": 3, "SCHEDULING": 6, "REJECTED": 1, "NOT_SUITABLE": 1, "DROPPED": 1,
    "INTERESTED": 4, "RESUME_REQUESTED": 4, "RESUME_RECEIVED": 5, "DETAILS_REQUESTED": 5,
    "DETAILS_PENDING": 5, "DETAILS_RECEIVED": 6, "INTERVIEW_PENDING": 6,
    "INTERVIEW_SCHEDULED": 7, "INTERVIEW_CONFIRMED": 7, "INTERVIEW_COMPLETED": 7,
    "SELECTED": 8, "OFFER_SENT": 8, "HIRED": 9, "JOINED": 9,
}


def _format_mobile(phone: str | None) -> str:
    mobile = normalize_indian_mobile(phone)
    return f"+91{mobile}" if mobile else ""


def _phone_payload(phone: str | None) -> dict:
    mobile = normalize_indian_mobile(phone)
    needs_review = False
    if phone and phone.strip():
        if not mobile:
            needs_review = True
    formatted = f"+91{mobile}" if mobile else ""
    return {
        "candidate_phone": formatted,
        "candidate_reply_phone": mobile or "",
        "phone_unavailable": bool(phone and not mobile),
        "phone_needs_review": needs_review,
    }


def _display_name(candidate: Candidate | None, phone: str | None, reply_text: str | None = None) -> str:
    from app.utils.names import clean_name, extract_name_from_text, friendly_display_name, is_placeholder_name

    if not candidate:
        return ""

    extracted = extract_name_from_text(reply_text)
    stored = clean_name(candidate.name)
    if extracted:
        stored_words = stored.split()
        stored_l = stored.lower()
        extracted_l = extracted.lower()
        if (
            is_placeholder_name(candidate.name, phone)
            or len(stored_words) <= 1
            or stored_l in extracted_l
            or extracted_l in stored_l
        ):
            return extracted
    return friendly_display_name(candidate.name, phone)


def _name_unconfirmed(candidate: Candidate | None, phone: str | None, reply_text: str | None = None) -> bool:
    from app.utils.names import extract_name_from_text, is_placeholder_name

    return bool(candidate and is_placeholder_name(candidate.name, phone) and not extract_name_from_text(reply_text))


def _get_latest_activity(r: dict) -> str:
    # Get the newest timestamp among replied_at, sent_at, created_at
    timestamps = [r.get("replied_at"), r.get("sent_at"), r.get("created_at")]
    valid = [ts for ts in timestamps if ts]
    return max(valid) if valid else ""


def _collapse_threads(rows: list[dict]) -> list[dict]:
    """Collapse a flat list of outreach-message / conversation rows into ONE row
    per WhatsApp contact — an inbox shows threads, not individual messages.

    Grouping key is the normalized phone (collapses @lid + country-code variants);
    falls back to candidate id when no phone is known. For each thread we keep the
    newest activity as the preview, surface the furthest stage reached, and let a
    'needs you' flag win the badge (so a SCHEDULING thread that also needs a human
    shows as 'Needs you' instead of silently hiding the attention signal).
    """
    groups: dict[str, list[dict]] = {}
    for row in rows:
        key = norm_phone(row.get("candidate_reply_phone")) or f"cand-{row.get('candidate_id')}"
        groups.setdefault(key, []).append(row)

    collapsed: list[dict] = []
    for thread in groups.values():
        thread.sort(key=lambda r: _get_latest_activity(r) or "")          # oldest → newest activity
        rep = dict(thread[-1])                                            # representative message
        
        # Calculate the overall latest activity timestamp for this entire thread
        thread_latest = max((_get_latest_activity(r) for r in thread), default="")
        rep["last_activity_at"] = thread_latest
        rep["sent_at"] = thread_latest                                    # display time on row
        
        best = max(thread, key=lambda r: _STAGE_RANK.get((r.get("pipeline_status") or "").upper(), 0))
        rep["pipeline_status"] = best.get("pipeline_status") or rep.get("pipeline_status") or ""
        if any((r.get("pipeline_status") or "").upper() == "NEEDS_HUMAN" for r in thread):
            rep["pipeline_status"] = "NEEDS_HUMAN"                      # attention wins the badge
        rep["reply"] = next((r.get("reply") for r in reversed(thread) if r.get("reply")), rep.get("reply"))
        rep["message_count"] = len(thread)
        collapsed.append(rep)

    collapsed.sort(key=lambda r: r.get("last_activity_at") or "", reverse=True)
    return collapsed


def get_recruitment_status_display(status_str: str) -> str:
    mapping = {
        "PENDING": "New Lead",
        "NEW_LEAD": "New Lead",
        "CONTACTED": "Contacted",
        "INTERESTED": "Interested",
        "RESUME_REQUESTED": "Resume Requested",
        "RESUME_RECEIVED": "Resume Received",
        "DETAILS_REQUESTED": "Details Requested",
        "DETAILS_PENDING": "Details Pending",
        "DETAILS_RECEIVED": "Details Received",
        "QUERY_PENDING": "Query Pending",
        "SHORTLISTED": "Shortlisted",
        "NOT_SUITABLE": "Not Suitable",
        "INTERVIEW_PENDING": "Interview Pending",
        # SCHEDULED means a slot was proposed/booked — "Confirmed" is only when
        # the candidate actually confirmed (separate status).
        "INTERVIEW_SCHEDULED": "Interview Scheduled",
        "INTERVIEW_CONFIRMED": "Interview Confirmed",
        "SCHEDULING": "Scheduling",
        "INTERVIEW_COMPLETED": "Interview Completed",
        "SELECTED": "Selected",
        "REJECTED": "Rejected",
        "OFFER_SENT": "Offer Sent",
        "JOINED": "Joined",
        "HIRED": "Joined",
        "NOT_INTERESTED": "Not Interested",
        "NO_RESPONSE": "No Response",
        "NEEDS_HUMAN": "Needs You",
        "ACTIVE": "In chat",
        "CLOSED": "Closed",
    }
    val = str(status_str).upper()
    return mapping.get(val, status_str or "New Lead")

def get_next_action_display(status_str: str) -> str:
    val = str(status_str).upper()
    if val in ("INTERVIEW_CONFIRMED", "INTERVIEW_SCHEDULED"):
        return "Interview scheduled"
    elif val == "INTERVIEW_COMPLETED":
        return "Log interview outcome"
    elif val in ("SELECTED", "OFFER_SENT"):
        return "Complete offer / joining"
    elif val in ("DETAILS_PENDING", "DETAILS_REQUESTED"):
        return "Waiting for candidate details"
    elif val == "SCHEDULING":
        return "Scheduling in progress"
    elif val == "NO_RESPONSE":
        return "No response — consider follow-up"
    elif val == "INTERVIEW_PENDING":
        return "Waiting for candidate to pick slot"
    elif val == "QUERY_PENDING":
        return "Answer candidate query"
    elif val == "DETAILS_RECEIVED":
        return "Score candidate against JD"
    elif val == "RESUME_RECEIVED":
        return "Parse resume and ask missing details"
    elif val in ("RESUME_REQUESTED", "INTERESTED"):
        return "Waiting for resume"
    elif val == "CONTACTED":
        return "Waiting for response"
    elif val == "SHORTLISTED":
        return "Pending outreach"
    elif val in ("PENDING", "NEW_LEAD"):
        return "New lead"
    elif val == "NOT_INTERESTED":
        return "Closed"
    elif val in ("REJECTED", "NOT_SUITABLE"):
        return "Rejected"
    elif val in ("JOINED", "HIRED"):
        return "Hired"
    elif val == "NEEDS_HUMAN":
        return "Human follow-up required"
    elif val == "CLOSED":
        return "None — conversation closed"
    return "Waiting for response"

AI_UNDERSTANDING_MAP = {
    "INTERESTED": "Candidate is interested",
    "NOT_INTERESTED": "Candidate declined",
    "SALARY_QUERY": "Asking about salary",
    "SCHEDULE_QUERY": "Asking about interview schedule",
    "MORE_INFO": "Asking for more details",
    "WITHDRAWAL": "Candidate withdrew",
    "GENERAL": "Candidate sent a message",
    "RESUME_RECEIVED": "Candidate sent resume",
    "AGE_REJECTED": "Rejected due to age",
    "LOCATION_REJECTED": "Rejected due to location",
    "REJECTED": "Candidate not suitable — closed",
}

def get_ai_understanding(status_str: str, last_intent: str | None) -> str:
    if last_intent in AI_UNDERSTANDING_MAP:
        return AI_UNDERSTANDING_MAP[last_intent]
    val = str(status_str).upper()
    # A closed conversation is not "in chat"/"waiting" — say so plainly.
    if val == "CLOSED":
        return "Conversation closed"
    # CONTACTED with no reply yet is not "in chat" — don't fabricate activity.
    if val in ("CONTACTED", "PENDING", "NEW_LEAD", "SHORTLISTED", "NO_RESPONSE"):
        return "No reply from candidate yet"
    if val in ("INTERVIEW_CONFIRMED", "INTERVIEW_SCHEDULED"):
        return "Candidate confirmed interview"
    elif val == "INTERESTED":
        return "Candidate is interested"
    elif val == "RESUME_RECEIVED":
        return "Candidate sent resume"
    elif val == "DETAILS_RECEIVED":
        return "Candidate shared details"
    elif val == "QUERY_PENDING":
        return "Candidate has query"
    elif val == "NOT_INTERESTED":
        return "Candidate is not interested"
    elif val == "REJECTED":
        return "Candidate not suitable"
    return "Candidate is in chat"


# ── Official WhatsApp Cloud API settings (UI-managed, secrets never returned) ──

@router.get("/cloud-settings")
async def wa_cloud_settings_status(db: AsyncSession = Depends(get_db)):
    from app.services.app_settings import get_setting
    token = (await get_setting(db, "wa_cloud_access_token")) or settings.wa_cloud_access_token
    phone_id = (await get_setting(db, "wa_cloud_phone_number_id")) or settings.wa_cloud_phone_number_id
    template = (await get_setting(db, "wa_cloud_outreach_template")) or settings.wa_cloud_outreach_template
    return {"configured": bool(token and phone_id),
            "phone_number_id": phone_id or None,
            "template": template or None}


@router.post("/cloud-settings")
async def wa_cloud_settings_save(payload: dict, db: AsyncSession = Depends(get_db), _user=Depends(require_role(*_WA_SENDER_ROLES))):
    """Save Meta Cloud API credentials from the UI. Accepts any subset of:
    access_token, phone_number_id, template, lang."""
    from app.services.app_settings import set_setting
    mapping = {"access_token": "wa_cloud_access_token",
               "phone_number_id": "wa_cloud_phone_number_id",
               "template": "wa_cloud_outreach_template",
               "lang": "wa_cloud_template_lang"}
    saved = []
    for field, key in mapping.items():
        val = (payload.get(field) or "").strip()
        if val:
            await set_setting(db, key, val)
            saved.append(field)
    if not saved:
        raise HTTPException(status_code=422, detail="Kuch bhi save karne ko nahi mila — token ya phone number ID paste karo.")
    await db.commit()
    return {"saved": saved}


@router.post("/cloud-settings/test")
async def wa_cloud_settings_test(payload: dict, db: AsyncSession = Depends(get_db), _user=Depends(require_role(*_WA_SENDER_ROLES))):
    """Send a real test message via the OFFICIAL Cloud API to the given number."""
    to = (payload.get("to") or "").strip()
    if not to:
        raise HTTPException(status_code=422, detail="Test ke liye apna number do (jise Meta test recipients mein add kiya hai).")
    from app.services.whatsapp_openclaw import _cloud_creds, _cloud_configured_creds, _cloud_post
    from app.utils.phone import normalize_indian_mobile
    creds = await _cloud_creds(db)
    if not _cloud_configured_creds(creds):
        raise HTTPException(status_code=422, detail="Pehle Access Token aur Phone Number ID save karo.")
    mobile = normalize_indian_mobile(to)
    if not mobile:
        raise HTTPException(status_code=422, detail="Valid Indian mobile do.")
    # Meta's pre-approved hello_world template works on the sandbox/test number
    # without any custom template approval.
    msg_id, err = await _cloud_post({
        "messaging_product": "whatsapp", "to": f"91{mobile}",
        "type": "template",
        "template": {"name": "hello_world", "language": {"code": "en_US"}},
    }, creds)
    if msg_id:
        return {"ok": True, "message_id": msg_id,
                "note": "hello_world template bheja — phone par check karo!"}
    return {"ok": False, "error": err,
            "hint": "131030 = apna number Meta app ke 'To' recipients mein add karo; 401/190 = token galat/expire."}


@router.get("/dashboard/conversations")
async def wa_conversations(db: AsyncSession = Depends(get_db)):
    """Return all WhatsApp outreach logs enriched with candidate + job info."""
    ol_res = await db.execute(
        select(OutreachLog)
        .where(OutreachLog.channel == OutreachChannel.WHATSAPP)
        .order_by(OutreachLog.created_at.desc())
        .limit(200)
    )
    logs = ol_res.scalars().all()

    # Build candidate + job maps
    cand_ids = list({l.candidate_id for l in logs})
    job_ids  = list({l.job_id for l in logs})

    cands = {}
    if cand_ids:
        cr = await db.execute(select(Candidate).where(Candidate.id.in_(cand_ids)))
        cands = {c.id: c for c in cr.scalars().all()}

    jobs = {}
    if job_ids:
        jr = await db.execute(select(Job).where(Job.id.in_(job_ids)))
        jobs = {j.id: j for j in jr.scalars().all()}

    # Shortlist statuses
    sl_res = await db.execute(
        select(ShortlistEntry).where(ShortlistEntry.candidate_id.in_(cand_ids))
    )
    sl_map = {}
    for e in sl_res.scalars().all():
        sl_map[(e.candidate_id, e.job_id)] = e.status.value

    # Real per-message WhatsApp delivery state (bridge ACKs + receipts).
    # Matched by phone; an exact message-text match wins over "latest for number".
    # Never fabricated: DELIVERED/READ appear only when WhatsApp confirmed them.
    wq_res = await db.execute(
        select(WAQueue).order_by(WAQueue.created_at.desc()).limit(600)
    )
    wq_by_phone: dict = {}
    for q in wq_res.scalars().all():
        digits = "".join(ch for ch in (q.phone or "") if ch.isdigit())[-10:]
        if digits:
            wq_by_phone.setdefault(digits, []).append(q)

    def _wa_delivery(phone, message):
        digits = "".join(ch for ch in (phone or "") if ch.isdigit())[-10:]
        rows = wq_by_phone.get(digits) or []
        if not rows:
            return None  # no queue record -> status unavailable (no fake ticks)
        row = next((r for r in rows if message and r.message == message), rows[0])
        if row.read_at:
            state = "READ"
        elif row.delivered_at:
            state = "DELIVERED"
        elif row.status == WAQueueStatus.SENT:
            state = "SENT"
        elif row.status == WAQueueStatus.FAILED:
            state = "FAILED"
        else:
            state = "QUEUED"
        return {"state": state, "error": row.error}

    result = []
    for log in logs:
        c = cands.get(log.candidate_id)
        j = jobs.get(log.job_id)
        _phone = (c.whatsapp or c.phone) if c else ""
        phone_payload = _phone_payload(_phone)
        result.append({
            "id": log.id,
            "candidate_id": log.candidate_id,
            "candidate_name": _display_name(c, _phone, log.reply_text) if c else f"#{log.candidate_id}",
            "name_unconfirmed": _name_unconfirmed(c, _phone, log.reply_text),
            **phone_payload,
            "job_id": log.job_id,
            "job_title": j.title if j else f"Job #{log.job_id}",
            "type": log.outreach_type.value,
            "status": log.status.value,
            "message": log.message,
            "reply": log.reply_text,
            "wa_delivery": _wa_delivery(_phone, log.message),
            "pipeline_status": sl_map.get((log.candidate_id, log.job_id), ""),
            "sent_at": log.sent_at.isoformat() if log.sent_at else None,
            "replied_at": log.replied_at.isoformat() if log.replied_at else None,
            "created_at": log.created_at.isoformat() if log.created_at else None,
        })

    # Also include inbound-initiated conversations — candidates who messaged US
    # first (most real candidates). They have no outreach log, so they were
    # invisible in this table before.
    from app.models.conversation import Conversation
    conv_res = await db.execute(
        select(Conversation).order_by(Conversation.updated_at.desc()).limit(200)
    )
    convs = conv_res.scalars().all()
    if convs:
        miss_c = [cv.candidate_id for cv in convs if cv.candidate_id not in cands]
        if miss_c:
            for c in (await db.execute(select(Candidate).where(Candidate.id.in_(miss_c)))).scalars().all():
                cands[c.id] = c
        miss_j = [cv.job_id for cv in convs if cv.job_id not in jobs]
        if miss_j:
            for j in (await db.execute(select(Job).where(Job.id.in_(miss_j)))).scalars().all():
                jobs[j.id] = j
        for cv in convs:
            c = cands.get(cv.candidate_id)
            j = jobs.get(cv.job_id)
            hist = cv.history or []
            last_in = next((h.get("text") for h in reversed(hist) if h.get("dir") == "in"), None)
            last_out = next((h.get("text") for h in reversed(hist) if h.get("dir") == "out"), None)
            _phone = (c.whatsapp or c.phone) if c else ""
            phone_payload = _phone_payload(_phone)
            result.append({
                "id": f"conv-{cv.id}",
                "candidate_id": cv.candidate_id,
                "candidate_name": _display_name(c, _phone, last_in) if c else f"#{cv.candidate_id}",
                "name_unconfirmed": _name_unconfirmed(c, _phone, last_in),
                **phone_payload,
                "job_id": cv.job_id,
                "job_title": j.title if j else f"Job #{cv.job_id}",
                "type": "REPLY",
                "status": "REPLIED" if last_in else "SENT",
                "message": last_out or "",
                "reply": last_in,
                "wa_delivery": _wa_delivery(_phone, last_out),
                "pipeline_status": cv.status,
                "sent_at": cv.updated_at.isoformat() if cv.updated_at else None,
                "replied_at": cv.updated_at.isoformat() if cv.updated_at else None,
                "created_at": cv.created_at.isoformat() if cv.created_at else None,
            })

    # Collapse to one row per contact so the inbox shows threads, not every
    # individual outreach message + conversation record for the same person.
    collapsed = _collapse_threads(result)
    
    from app.utils.names import clean_name, is_placeholder_name
    from app.models.conversation import Conversation
    
    conv_map = {}
    if collapsed:
        cand_ids_col = [r["candidate_id"] for r in collapsed]
        job_ids_col = [r["job_id"] for r in collapsed]
        conv_res = await db.execute(
            select(Conversation).where(
                Conversation.candidate_id.in_(cand_ids_col),
                Conversation.job_id.in_(job_ids_col)
            )
        )
        for cv in conv_res.scalars().all():
            conv_map[(cv.candidate_id, cv.job_id)] = cv
            
    for row in collapsed:
        c_name = row.get("candidate_name") or ""
        c_phone = row.get("candidate_reply_phone") or ""
        
        c_obj = cands.get(row["candidate_id"])
        
        if not c_obj or is_placeholder_name(c_name, c_phone):
            row["name_status"] = "UNCONFIRMED"
        elif len(clean_name(c_name).split()) < 2:
            row["name_status"] = "NEEDS_REVIEW"
        else:
            row["name_status"] = "CONFIRMED"
            
        row["last_message"] = row.get("reply") or row.get("message") or ""
        
        pl_status = row.get("pipeline_status") or "PENDING"
        row["pipeline_status_display"] = get_recruitment_status_display(pl_status)
        row["next_action"] = get_next_action_display(pl_status)
        
        cv = conv_map.get((row["candidate_id"], row["job_id"]))
        last_intent = cv.last_intent if cv else None
        row["ai_understanding"] = get_ai_understanding(pl_status, last_intent)

        # Conversation ownership — drives the AI/Human badge + takeover controls
        row["owner_mode"] = (cv.owner_mode or "AI_OWNED") if cv else "AI_OWNED"
        row["taken_over_by"] = cv.taken_over_by if cv else None
        row["human_takeover_at"] = (
            cv.human_takeover_at.isoformat() if (cv and cv.human_takeover_at) else None
        )

        # Full chronological thread for the chat panel. The old message/reply
        # pair could only show the LAST exchange, always rendered out-then-in —
        # for inbound-initiated chats that reversed the real order and mislabeled
        # our own reply as "Their reply". Each out-turn carries its own real
        # delivery state (bridge ACKs + receipts), never fabricated.
        if cv and (cv.history or []):
            c_obj2 = cands.get(row["candidate_id"])
            _ph = ((c_obj2.whatsapp or c_obj2.phone) if c_obj2 else "") or row.get("candidate_reply_phone") or ""
            turns = []
            for h in (cv.history or []):
                t = {"dir": h.get("dir"), "text": h.get("text") or "", "ts": h.get("ts")}
                if t["dir"] == "out":
                    t["delivery"] = _wa_delivery(_ph, t["text"])
                turns.append(t)
            row["history"] = turns

    return collapsed


@router.get("/dashboard/queue")
async def wa_queue_list(db: AsyncSession = Depends(get_db)):
    """Return recent wa_queue entries for the dashboard."""
    res = await db.execute(
        select(WAQueue).order_by(WAQueue.created_at.desc()).limit(100)
    )
    rows = res.scalars().all()
    return [{
        "id": r.id,
        "phone": r.phone,
        "message": r.message,
        "status": r.status.value,
        "created_at": r.created_at.isoformat() if r.created_at else None,
        "sent_at": r.sent_at.isoformat() if r.sent_at else None,
        "error": r.error,
    } for r in rows]


# ── QR / connection endpoints ─────────────────────────────────────────────

@router.post("/qr")
async def bridge_post_qr(
    payload: dict,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(_auth),
):
    """Bridge POSTs QR string or connected status here.
    payload: {qr: "<qr_string>"} or {status: "CONNECTED"}
    """
    from datetime import datetime
    from app.models.wa_connection import WaConnection
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    status = payload.get("status")
    qr_data = payload.get("qr")

    # Upsert single row (id=1)
    row = await db.get(WaConnection, 1)
    if not row:
        row = WaConnection(id=1, status="DISCONNECTED")
        db.add(row)

    if status == "CONNECTED":
        row.status = "CONNECTED"
        row.qr_data = None
    elif qr_data:
        row.status = "QR_READY"
        row.qr_data = qr_data

    row.updated_at = datetime.utcnow()
    await db.commit()
    return {"ok": True}


@router.get("/qr-image")
async def wa_qr_image(db: AsyncSession = Depends(get_db)):
    """Return the current QR code as a PNG. No auth — displayed by dashboard."""
    from app.models.wa_connection import WaConnection
    import io, qrcode as _qrcode
    from fastapi.responses import StreamingResponse

    row = await db.get(WaConnection, 1)
    if not row or not row.qr_data or row.status != "QR_READY":
        raise HTTPException(status_code=404, detail="No QR available")

    img = _qrcode.make(row.qr_data, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/png",
                             headers={"Cache-Control": "no-store"})


@router.get("/connection")
async def get_connection_status(db: AsyncSession = Depends(get_db)):
    """Dashboard polls this for the *real* connection state. No auth required.

    The stored status can say CONNECTED long after the bridge process died, so we
    treat it as live only if it polled recently. Otherwise the bridge is actually
    down (computer off / window closed) and nothing can send or receive — report
    that honestly instead of a misleading green 'connected'.
    """
    from app.models.wa_connection import WaConnection
    row = await db.get(WaConnection, 1)
    if not row:
        return {"status": "DISCONNECTED", "qr_data": None, "live": False, "last_poll_at": None}

    STALE_MINUTES = 3  # bridge polls every 3s; no poll in 3 min ⇒ process is dead
    minutes_since = None
    if row.last_poll_at:
        minutes_since = (datetime.utcnow() - row.last_poll_at).total_seconds() / 60.0
    live = row.status == "CONNECTED" and minutes_since is not None and minutes_since <= STALE_MINUTES

    effective = row.status
    if row.status == "CONNECTED" and not live:
        # Recorded as connected but not actually polling — the bridge is offline.
        effective = "DISCONNECTED"

    return {
        "status": effective,
        "qr_data": row.qr_data,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "last_poll_at": row.last_poll_at.isoformat() if row.last_poll_at else None,
        "minutes_since_poll": round(minutes_since, 1) if minutes_since is not None else None,
        "live": live,
    }


@router.post("/disconnect")
async def bridge_disconnect(
    db: AsyncSession = Depends(get_db),
    _: None = Depends(_auth),
):
    """Bridge notifies disconnect."""
    from datetime import datetime
    from app.models.wa_connection import WaConnection
    row = await db.get(WaConnection, 1)
    if row:
        row.status = "DISCONNECTED"
        row.qr_data = None
        row.updated_at = datetime.utcnow()
        await db.commit()
    return {"ok": True}


@router.post("/dashboard/retry")
async def wa_retry_failed(db: AsyncSession = Depends(get_db), _user=Depends(require_role(*_WA_SENDER_ROLES))):
    """Re-queue failed messages for immediate retry (called from dashboard).

    Just-in-time validation: messages for closed/paused jobs or rejected/hired
    candidates are CANCELLED instead of retried — never send stale outreach.
    """
    from app.services.wa_queue_validator import validate_queue_item

    res = await db.execute(
        select(WAQueue).where(WAQueue.status == WAQueueStatus.FAILED)
    )
    failed = res.scalars().all()
    retried = 0
    cancelled = 0
    for msg in failed:
        is_valid, cancel_reason = await validate_queue_item(
            db, job_id=msg.job_id, candidate_id=msg.candidate_id,
        )
        if is_valid:
            msg.status = WAQueueStatus.PENDING
            msg.error = None
            retried += 1
        else:
            msg.status = WAQueueStatus.CANCELLED
            msg.cancel_reason = cancel_reason
            cancelled += 1
            logger.info(
                "WA retry CANCELLED for item %d: %s", msg.id, cancel_reason,
            )
    await db.commit()
    return {"retried": retried, "cancelled": cancelled}


@router.post("/dashboard/relink")
async def wa_relink(db: AsyncSession = Depends(get_db), _user=Depends(require_role(*_WA_SENDER_ROLES))):
    """Dashboard asks to switch WhatsApp number: log out the current device and
    show a fresh QR. Leaves a one-shot RELINK command for the bridge to pick up."""
    from datetime import datetime
    from app.models.wa_connection import WaConnection
    row = await db.get(WaConnection, 1)
    if not row:
        row = WaConnection(id=1, status="DISCONNECTED")
        db.add(row)
    row.pending_command = "RELINK"
    row.status = "RELINKING"
    row.qr_data = None
    row.updated_at = datetime.utcnow()
    await db.commit()
    return {"ok": True}


@router.post("/dashboard/pair-phone")
async def wa_pair_phone(payload: dict, db: AsyncSession = Depends(get_db), _user=Depends(require_role(*_WA_SENDER_ROLES))):
    """Dashboard submits a phone number for pairing code login (alternative to QR)."""
    from app.models.wa_connection import WaConnection
    phone = (payload.get("phone") or "").strip().replace("+", "").replace(" ", "").replace("-", "")
    if len(phone) < 10:
        raise HTTPException(status_code=422, detail="Enter a valid phone number with country code (e.g. 919876543210)")
    if len(phone) == 10:
        phone = "91" + phone
    row = await db.get(WaConnection, 1)
    if not row:
        row = WaConnection(id=1, status="DISCONNECTED")
        db.add(row)
    row.pair_phone = phone
    row.pair_code = None
    row.pending_command = "PAIR"
    row.updated_at = datetime.utcnow()
    await db.commit()
    return {"ok": True, "phone": phone}


@router.get("/dashboard/pair-status")
async def wa_pair_status(db: AsyncSession = Depends(get_db)):
    """Dashboard polls this to get the pairing code once the bridge generates it."""
    from app.models.wa_connection import WaConnection
    row = await db.get(WaConnection, 1)
    if not row:
        return {"code": None, "phone": None}
    return {"code": row.pair_code, "phone": row.pair_phone}


@router.post("/pair-code")
async def bridge_post_pair_code(
    payload: dict,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(_auth),
):
    """Bridge posts the pairing code it got from requestPairingCode()."""
    from app.models.wa_connection import WaConnection
    code = payload.get("code")
    error = payload.get("error")
    row = await db.get(WaConnection, 1)
    if not row:
        row = WaConnection(id=1, status="DISCONNECTED")
        db.add(row)
    if code:
        row.pair_code = code
        row.status = "PAIR_CODE_READY"
    elif error:
        row.pair_code = None
        row.pair_phone = None
    row.updated_at = datetime.utcnow()
    await db.commit()
    return {"ok": True}


async def _resolve_candidate_and_convs(db: AsyncSession, phone: str):
    """Phone → (candidate, latest job_id, ALL of the candidate's conversations).

    Ownership actions apply to EVERY conversation with the person: the
    dashboard collapses threads per phone, so a recruiter taking over "the
    chat" must silence the AI on all of that candidate's threads, not just
    the newest one.
    """
    from app.models.conversation import Conversation
    mobile = normalize_indian_mobile(phone)
    if not mobile:
        return None, None, []
    candidate = (await db.execute(
        select(Candidate).where(
            or_(
                Candidate.phone.contains(mobile),
                Candidate.whatsapp.contains(mobile),
            )
        )
    )).scalars().first()
    if not candidate:
        return None, None, []
    entry = (await db.execute(
        select(ShortlistEntry).where(ShortlistEntry.candidate_id == candidate.id)
        .order_by(ShortlistEntry.id.desc())
    )).scalars().first()
    convs = (await db.execute(
        select(Conversation).where(Conversation.candidate_id == candidate.id)
    )).scalars().all()
    return candidate, (entry.job_id if entry else None), convs


@router.post("/dashboard/send")
async def wa_manual_send(payload: dict, db: AsyncSession = Depends(get_db), _user=Depends(require_role(*_WA_SENDER_ROLES))):
    """Queue a manual WhatsApp message from the dashboard.

    Business rule 1 (WA_CONVERSATION_INTELLIGENCE_PLAN.md §F.1): a manual
    message IS a takeover. Ownership moves to HUMAN_OWNED, auto-reply goes
    off, and every queued-but-unsent AI message for this person is cancelled —
    all in the same transaction as the send.
    """
    phone = (payload.get("phone") or "").strip()
    message = (payload.get("message") or "").strip()
    if not phone or not message:
        raise HTTPException(status_code=422, detail="phone and message required")
    from app.services.whatsapp_openclaw import send_whatsapp
    from app.services.conversation_policy import take_over
    from app.models.conversation import Conversation

    candidate, job_id, convs = await _resolve_candidate_and_convs(db, phone)
    candidate_id = candidate.id if candidate else None

    # The thread this message lands in (create it if the recruiter is starting
    # one) — so the queue row carries a conversation_id even for first contact.
    conv = None
    if candidate and job_id:
        conv = next((c for c in convs if c.job_id == job_id), None)
        if not conv:
            conv = Conversation(candidate_id=candidate.id, job_id=job_id,
                                history=[], status="ACTIVE")
            db.add(conv)
            await db.flush()
            convs = list(convs) + [conv]

    result = await send_whatsapp(
        phone, message, db=db, job_id=job_id, candidate_id=candidate_id,
        origin="HUMAN", conversation_id=(conv.id if conv else None),
    )
    if not result:
        raise HTTPException(status_code=502, detail="Failed to queue message")

    # ── Automatic takeover: every conversation with this person ─────────────
    actor = getattr(_user, "username", None) or "recruiter"
    await take_over(db, convs, actor=actor, reason="manual_send")

    # Append the outbound turn to the thread the message belongs to.
    if conv is not None:
        try:
            now = datetime.utcnow()
            thread = list(conv.history or [])
            thread.append({"dir": "out", "text": message[:600], "ts": now.isoformat()})
            conv.history = thread[-500:]
            conv.updated_at = now
        except Exception as exc:
            logger.warning("Could not update Conversation history on manual send: %s", exc)
    await db.commit()
    return {"queued": True, "id": result}


@router.post("/dashboard/opened")
async def wa_thread_opened(payload: dict, db: AsyncSession = Depends(get_db), _user=Depends(require_role(*_WA_SENDER_ROLES))):
    """Rule 2: recruiter opened a thread → temporary AI hold, no ownership change."""
    from app.services.conversation_policy import HOLD_OPEN_SECONDS, set_open_hold
    _, _, convs = await _resolve_candidate_and_convs(db, (payload.get("phone") or "").strip())
    for c in convs:
        set_open_hold(c)
    await db.commit()
    return {"held": len(convs), "seconds": HOLD_OPEN_SECONDS}


@router.post("/dashboard/typing")
async def wa_typing_heartbeat(payload: dict, db: AsyncSession = Depends(get_db), _user=Depends(require_role(*_WA_SENDER_ROLES))):
    """Rule 3: recruiter is typing → hard AI block, refreshed every heartbeat."""
    from app.services.conversation_policy import TYPING_HOLD_SECONDS, set_typing_hold
    _, _, convs = await _resolve_candidate_and_convs(db, (payload.get("phone") or "").strip())
    for c in convs:
        set_typing_hold(c)
    await db.commit()
    return {"held": len(convs), "seconds": TYPING_HOLD_SECONDS}


@router.post("/dashboard/takeover")
async def wa_takeover(payload: dict, db: AsyncSession = Depends(get_db), _user=Depends(require_role(*_WA_SENDER_ROLES))):
    """Explicit 'Take over' button — same effect as sending a manual message."""
    from app.services.conversation_policy import take_over
    from app.models.conversation import Conversation
    phone = (payload.get("phone") or "").strip()
    candidate, job_id, convs = await _resolve_candidate_and_convs(db, phone)
    if not convs and candidate and job_id:
        # No thread yet (fresh outreach, candidate hasn't replied) — a recruiter
        # may still pre-claim the chat so the AI never answers the first reply.
        conv = Conversation(candidate_id=candidate.id, job_id=job_id,
                            history=[], status="ACTIVE")
        db.add(conv)
        await db.flush()
        convs = [conv]
    if not convs:
        raise HTTPException(status_code=404, detail="No conversation found for this number")
    actor = getattr(_user, "username", None) or "recruiter"
    changed = await take_over(db, convs, actor=actor,
                              reason=payload.get("reason") or "ui_takeover")
    await db.commit()
    return {"taken_over": changed, "owner": actor}


@router.post("/dashboard/handback")
async def wa_handback(payload: dict, db: AsyncSession = Depends(get_db), _user=Depends(require_role(*_WA_SENDER_ROLES))):
    """'Hand back to AI' button — recruiter explicitly returns the thread."""
    from app.services.conversation_policy import AI_OWNED, IllegalTransition, transition
    phone = (payload.get("phone") or "").strip()
    _, _, convs = await _resolve_candidate_and_convs(db, phone)
    if not convs:
        raise HTTPException(status_code=404, detail="No conversation found for this number")
    actor = getattr(_user, "username", None) or "recruiter"
    changed, blocked = 0, []
    for c in convs:
        try:
            if await transition(db, c, AI_OWNED, actor_type="RECRUITER",
                                actor_id=actor, reason="ui_handback"):
                changed += 1
            c.ai_hold_until = None
            c.typing_hold_until = None
        except IllegalTransition as exc:
            blocked.append(str(exc))
    await db.commit()
    return {"handed_back": changed, "blocked": blocked}
