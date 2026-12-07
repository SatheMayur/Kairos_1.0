"""Inbound WhatsApp webhook — receives messages from OpenClaw / WAHA.

WAHA calls POST /webhook/whatsapp for every incoming message.
We detect candidate intent and auto-advance the pipeline:

  "YES / interested"  → INTERESTED → propose interview slots via WhatsApp
  "NO / not interested" → NOT_INTERESTED (silent — no auto-rejection sent)
  anything else       → acknowledge and ask them to reply YES or NO
"""
import hashlib
import hmac
import json
import re

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.config import get_settings
from app.database import AsyncSessionLocal
from app.models.candidate import Candidate
from app.models.interview import Interview, InterviewRound, InterviewStatus
from app.models.job import Job
from app.models.outreach import OutreachChannel, OutreachLog, OutreachStatus, OutreachType
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.models.conversation import Conversation
from app.services.conversation_agent import (
    _extract_fields,
    converse,
    details_request_message,
    next_screening_field,
    ordered_missing_screening_fields,
    required_detail_fields,
)
from app.services.scheduling import generate_slots, propose_interview_slots
from app.services.whatsapp_openclaw import is_negative, is_positive, send_whatsapp, _extract_phone
from app.utils.interview_format import schedule_block, ist_to_utc
from app.utils.logging import get_logger
from app.utils.phone import to_local_10

router = APIRouter(prefix="/webhook", tags=["webhook"])
logger = get_logger(__name__)
settings = get_settings()
MIN_WHATSAPP_SHORTLIST_SCORE = 40
MIN_CANDIDATE_AGE = 18
MAX_CANDIDATE_AGE = 45


def parse_experience(val: str | float | None) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    m = re.search(r"(\d+(?:\.\d+)?)", str(val))
    if m:
        return float(m.group(1))
    return None

def parse_monthly_salary(val: str | float | None) -> float | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).lower()
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    if not m:
        return None
    num = float(m.group(1))
    # NOTE: bare "l" must be a whole token — 'monthly'/'salary' contain the letter l
    # and used to inflate 45000/month into lakhs.
    if "lpa" in s or "lakh" in s or re.search(r"\d\s*l\b", s) or num < 100:
        return (num * 100000.0) / 12.0
    if "k" in s or "thousand" in s or (100 <= num <= 200):
        return num * 1000.0
    return num

def parse_notice_period(val: str | int | None) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, int):
        return val
    s = str(val).lower()
    if "immediate" in s or "no notice" in s or "join now" in s:
        return 0
    m = re.search(r"(\d+)", s)
    if not m:
        return None
    num = int(m.group(1))
    if "month" in s:
        return num * 30
    if "week" in s:
        return num * 7
    return num

_NEGATIVE_RE = re.compile(
    r"not\s+interested|no\s+interest|don'?t\s+want|not\s+looking|"
    r"nahi\s+(?:karna|chahiye|karni)|already\s+(?:placed|joined|selected)|"
    r"stop\s+messaging|leave\s+me|galat\s+number|wrong\s+number"
)


def _has_word(text: str, words: tuple) -> bool:
    """Whole-word matching. Substring checks marked 'NOT interested' as interested
    (contains 'interested') and 'look' as positive (contains 'ok')."""
    return bool(re.search(r"\b(?:" + "|".join(re.escape(w) for w in words) + r")\b", text))


def _history_text(history: list | None) -> str:
    parts: list[str] = []
    for item in history or []:
        text = str((item or {}).get("text") or "").strip()
        if text:
            parts.append(text)
    return " ".join(parts).lower()


def _has_resume_signal(body_text: str, history: list | None) -> bool:
    resume_words = (
        "resume", "cv", "pdf", "docx", "attachment", "attached",
        "share my cv", "sending resume", "sent resume", "uploaded resume",
    )
    # Only what the candidate wrote counts — our own "please send your resume"
    # used to satisfy this check.
    theirs = [h for h in (history or []) if (h or {}).get("dir") != "out"]
    blob = f"{body_text or ''} {_history_text(theirs)}"
    return _has_word(blob.lower(), resume_words)


_SLOT_FILLER = {
    "slot", "option", "number", "no", "time", "please", "pls", "plz", "ok", "okay",
    "fine", "is", "works", "for", "me", "i", "will", "ll", "choose", "select", "take",
    "prefer", "want", "the", "one", "sir", "madam", "mam", "thanks", "thank", "you",
    "haan", "ha", "ji", "yes", "confirm", "book", "st", "nd", "rd",
}


def _slot_choice(body_text: str | None) -> int | None:
    """Zero-based slot index when the message is clearly a slot pick, else None.

    The reply must be the digit 1-3 with at most a few filler words ("option 2",
    "2nd one"). A digit inside any other sentence ("I have 2 years experience")
    is not a slot pick — it used to confirm an interview.
    """
    tokens = re.findall(r"[a-z]+|\d+", (body_text or "").lower())
    digits = [t for t in tokens if t.isdigit()]
    if len(digits) != 1 or digits[0] not in ("1", "2", "3"):
        return None
    if any(t not in _SLOT_FILLER for t in tokens if not t.isdigit()):
        return None
    return int(digits[0]) - 1


def _can_schedule(collected: dict | None, body_text: str, history: list | None) -> tuple[bool, list[str]]:
    has_resume = _has_resume_signal(body_text, history)
    missing = ordered_missing_screening_fields(collected, has_resume)
    if missing:
        return False, missing
    return True, []


def update_recruitment_status(entry, body_text: str, intent: str, collected: dict, interview_confirmed: bool = False):
    """
    Enforce proper recruitment statuses based on candidate interactions.
    """
    t = body_text.lower()
    
    # Track metadata
    entry._change_actor = "CANDIDATE"
    snippet = body_text[:65] + ("..." if len(body_text) > 65 else "")
    reason_prefix = f"Candidate message classified as {intent}: {snippet}"
    
    # 1. Interview Confirmed
    if interview_confirmed:
        entry._change_reason = f"Candidate confirmed slot: {snippet}"
        entry.status = ShortlistStatus.INTERVIEW_CONFIRMED
        return
        
    # 2. Query Pending (if they ask salary, location, timing, company details)
    query_words = ("salary", "ctc", "package", "pay", "location", "address", "where", "timing", "time", "hours", "company", "firm", "office")
    if "?" in body_text or _has_word(t, query_words) or intent in ("SALARY_QUERY", "SCHEDULE_QUERY", "MORE_INFO"):
        entry._change_reason = reason_prefix
        entry.status = ShortlistStatus.QUERY_PENDING
        return
        
    # 3. Details Received (if all required details are present)
    missing_fields = required_detail_fields(collected)
    if not missing_fields:
        entry._change_reason = f"Candidate details complete. {reason_prefix}"
        entry.status = ShortlistStatus.DETAILS_RECEIVED
        return
        
    # 4. Resume Received (if they sent/are sending resume)
    resume_words = ("resume", "cv", "pdf", "docx", "profile", "bio", "attachment", "attached", "sending", "shared", "share my cv")
    if _has_word(t, resume_words) or intent == "RESUME_RECEIVED":
        entry._change_reason = reason_prefix
        entry.status = ShortlistStatus.RESUME_RECEIVED
        return
        
    # 5. Interested / Resume Requested — never on a negative message
    if not _NEGATIVE_RE.search(t) and (
            intent == "INTERESTED" or _has_word(t, ("yes", "interested", "haan", "sure", "ok", "okay", "yep", "join", "apply"))):
        if missing_fields:
            entry._change_reason = f"Interested but missing info (asking resume/details). {reason_prefix}"
            entry.status = ShortlistStatus.RESUME_REQUESTED
        else:
            entry._change_reason = f"Interested with all details. {reason_prefix}"
            entry.status = ShortlistStatus.INTERESTED
        return



def _rejection_message(candidate_name: str, job_title: str) -> str:
    name = (candidate_name or "").strip() or "Candidate"
    return (
        f"Hello {name},\n\n"
        "Thank you for applying.\n\n"
        "Unfortunately, your profile has not been shortlisted as per our current "
        "requirements, and we will not be able to proceed further at this stage.\n\n"
        "We wish you all the very best for your future endeavors.\n\n"
        "Thank you."
    )


def _age_value(collected: dict | None) -> int | None:
    try:
        age = (collected or {}).get("age")
        return int(age) if age not in (None, "") else None
    except Exception:
        return None


def _age_allowed(age: int | None) -> bool:
    return age is None or MIN_CANDIDATE_AGE <= age <= MAX_CANDIDATE_AGE


def _norm_outbound(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).casefold()


def _last_outbound_text(history: list | None) -> str:
    for turn in reversed(history or []):
        if (turn or {}).get("dir") == "out":
            return str((turn or {}).get("text") or "")
    return ""


# ── WhatsApp health + test endpoints ─────────────────────────────────────────

@router.get("/whatsapp/status")
async def whatsapp_status():
    """Check WAHA session connectivity. Called by System Health page."""
    if not settings.openclaw_api_url:
        return {"configured": False, "status": "not_configured",
                "message": "Set OPENCLAW_API_URL in Vercel env vars"}
    import httpx
    base = settings.openclaw_api_url.rstrip("/")
    headers = {}
    if settings.openclaw_api_key:
        headers["X-Api-Key"] = settings.openclaw_api_key
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.get(f"{base}/api/sessions/{settings.openclaw_session}", headers=headers)
            if r.status_code == 200:
                data = r.json()
                wstatus = data.get("status", data.get("engine", {}).get("state", "unknown"))
                return {"configured": True, "status": wstatus,
                        "session": settings.openclaw_session,
                        "message": f"Session '{settings.openclaw_session}': {wstatus}"}
            return {"configured": True, "status": "error",
                    "message": f"WAHA returned HTTP {r.status_code}"}
    except Exception as exc:
        return {"configured": True, "status": "unreachable",
                "message": f"Cannot reach {base}: {exc}"}


@router.post("/whatsapp/test")
async def whatsapp_test_send(payload: dict, db: AsyncSession = Depends(get_db)):
    """Send a test WhatsApp message via bridge queue or direct WAHA. Body: {phone, message}"""
    phone = payload.get("phone", "").strip()
    message = payload.get("message", "Test message from K. Girdharlal HR System ✅")
    if not phone:
        raise HTTPException(status_code=422, detail="phone is required")
    msg_id = await send_whatsapp(phone, message, db=db)
    if msg_id:
        via = "bridge-queue" if msg_id.startswith("queued:") else "direct-waha"
        return {"sent": True, "msg_id": msg_id, "to": phone, "via": via}
    raise HTTPException(status_code=502, detail="WhatsApp send failed — bridge not connected and OPENCLAW_API_URL not set")


def _verify_signature(body: bytes, sig_header: str) -> bool:
    """Verify HMAC-SHA256 signature from WAHA if secret is configured."""
    if not settings.openclaw_webhook_secret:
        return settings.app_env != "production"
    expected = hmac.new(
        settings.openclaw_webhook_secret.encode(),
        body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(f"sha256={expected}", sig_header or "")


def _clean_phone(chat_id: str) -> str:
    """Extract the phone digits from ANY WhatsApp JID, e.g.
    '919876543210@c.us' / '...@s.whatsapp.net' / '...@lid' → '9876543210'."""
    return to_local_10(chat_id)


async def _trace(db, status: str, detail: str):
    """Record an inbound-handling step so it's visible even with LOG_LEVEL=WARNING.

    Written to watchdog_log (check_name='wa_inbound') and committed immediately,
    so early-return paths still leave a trail. Readable at GET /wa/inbound-trace.
    """
    try:
        from app.models.watchdog import WatchdogLog
        db.add(WatchdogLog(check_name="wa_inbound", status=status, detail=(detail or "")[:480]))
        await db.commit()
    except Exception as exc:
        logger.warning("inbound trace failed: %s", exc)


def _append_turn(conv, in_text: str, out_text: str | None) -> None:
    """Append one candidate+reply exchange to the thread, capped to the last 20 turns."""
    from datetime import datetime as _dt
    now_iso = _dt.utcnow().isoformat()
    thread = list(conv.history or [])
    thread.append({"dir": "in", "text": (in_text or "")[:600], "ts": now_iso})
    if out_text:
        thread.append({"dir": "out", "text": out_text[:600], "ts": now_iso})
    conv.history = thread[-500:]
    conv.updated_at = _dt.utcnow()


async def _front_desk(db, phone_10: str, body_text: str, push_name: str | None,
                      raw_jid: str | None = None):
    """HR front desk for people not yet in the system. Like a real employee, it
    answers anyone who messages — but only ENGAGES (and creates a lead) when the AI
    judges it's a genuine job inquiry, so it never auto-replies to spam, vendors,
    or personal contacts. Without an AI provider it stays silent (just flags)."""
    from app.services.llm import llm_provider, llm_json
    from app.models.job import Job, JobStatus

    jobs = (await db.execute(select(Job).where(Job.status == JobStatus.ACTIVE))).scalars().all()
    roles = ", ".join(j.title for j in jobs) or "our open roles"

    if llm_provider() == "none":
        inquiry_words = (
            "job", "vacancy", "apply", "applied", "interested", "interview",
            "resume", "cv", "opening", "hiring", "role", "career", "candidate",
        )
        text_l = (body_text or "").lower()
        if not any(w in text_l for w in inquiry_words):
            await _trace(db, "NO_CANDIDATE", f"phone {phone_10} not matched (not a clear job inquiry)")
            return

        from app.models.candidate import Candidate, CandidateSource
        from app.models.shortlist import ShortlistEntry, ShortlistStatus
        from app.models.conversation import Conversation
        from app.utils.names import clean_name, is_placeholder_name

        name = (clean_name(push_name) or "WhatsApp Lead")[:120]
        cand = Candidate(name=name, phone=phone_10, whatsapp=phone_10, source=CandidateSource.MANUAL)
        db.add(cand)
        await db.flush()

        # Role clear from their words → that job; otherwise the Unassigned
        # bucket (never an arbitrary default job).
        from app.services.unassigned import get_or_create_unassigned_job, match_role_from_text
        target_job = None
        if jobs:
            target_job = match_role_from_text(body_text, jobs) or await get_or_create_unassigned_job(db)
        if target_job:
            db.add(ShortlistEntry(
                job_id=target_job.id,
                candidate_id=cand.id,
                score=0,
                status=ShortlistStatus.PENDING,
                relationship_type="APPLIED",
            ))

        reply = (
            "Thank you for reaching K. Girdharlal International HR. "
            f"We have noted your interest for {roles}. "
            "Please share your full name, current role, total experience, current location, "
            "age, current CTC, expected CTC, and notice period. Our HR team will review and respond."
        )
        if target_job:
            db.add(Conversation(
                candidate_id=cand.id,
                job_id=target_job.id,
                # Name came from the WhatsApp display name — unverified, never greet by it.
                collected={"name_source": "push_name"},
                status="ACTIVE",
                last_intent="GENERAL",
                history=[
                    {"dir": "in", "text": body_text[:300]},
                    {"dir": "out", "text": reply[:300]},
                ],
            ))

        reply_to = raw_jid if (raw_jid and "@" in raw_jid) else phone_10
        await send_whatsapp(reply_to, reply, db=db)
        await _trace(db, "LEAD_CREATED", f"new lead #{cand.id} ({name}) from {phone_10} via fallback")
        await db.commit()
        return

    prompt = f"""You are the HR front desk for K. Girdharlal International, a diamond manufacturer in Surat.
Someone NOT in our system messaged the company WhatsApp. Open roles: {roles}.
Their WhatsApp name: {push_name or 'unknown'}
Their message: "{body_text}"

Decide if this is a genuine job-seeker / recruitment inquiry — NOT spam, a forward, a vendor,
or personal chatter. If yes, write a warm, short WhatsApp reply: greet them, and if they mention
a role we ARE hiring for ({roles}), confirm it enthusiastically and ask for their name, age, current
role and total experience. If they want a role we don't have, say so kindly and point them to our
open roles. Match their interest to ONE of our exact open roles when possible.

IMPORTANT — greeting: the WhatsApp name above is only the phone's display name and is often NOT
the job-seeker's real name (shared/family phones, nicknames, business names). Greet them by name
ONLY if they stated their own name inside their message; otherwise greet warmly WITHOUT any name
(e.g. "Hello! Thanks for reaching out…"). NEVER greet using the WhatsApp display name.

Return ONLY JSON: {{"is_jobseeker": true|false, "name": "<the name they stated in their message, or empty — never the WhatsApp display name>", "role": "<the one open role from the list that best matches their interest, or empty>", "reply": "<reply or empty>"}}"""

    r = await llm_json(prompt, max_tokens=400)
    if not r or not r.get("is_jobseeker") or not r.get("reply"):
        await _trace(db, "NO_CANDIDATE", f"phone {phone_10}: not a job inquiry — left for human review")
        return

    from app.models.candidate import Candidate, CandidateSource
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.models.conversation import Conversation

    # Route the lead to the role they actually want. When their message makes
    # no role clear (a bare "Hello"), they go to the Unassigned bucket — never
    # arbitrarily to whichever job happens to be first — and the agent asks.
    from app.services.unassigned import get_or_create_unassigned_job
    best = None
    want = (r.get("role") or body_text or "").lower()
    if want:
        for j in jobs:
            t = (j.title or "").lower()
            if t and (t in want or want in t or (set(t.split()) & set(want.split()))):
                best = j
                break
    target_job = best or await get_or_create_unassigned_job(db)

    from app.utils.names import clean_name, is_placeholder_name
    ai_name = (r.get("name") or "").strip()
    if ai_name and not is_placeholder_name(ai_name):
        name = (" ".join(w.capitalize() for w in clean_name(ai_name).split()) or ai_name)[:120]
        name_source = "stated"          # the person told us their name themselves
    else:
        name = (clean_name(push_name) or "WhatsApp Lead")[:120]
        name_source = "push_name"       # unverified WhatsApp display name — never greet by it
    cand = Candidate(name=name, phone=phone_10, whatsapp=phone_10, source=CandidateSource.MANUAL)
    db.add(cand)
    await db.flush()

    # Put the new lead into the pipeline so the recruiter sees them — attached to
    # the role they're actually interested in (matched above), not just the first.
    if jobs:
        db.add(ShortlistEntry(job_id=target_job.id, candidate_id=cand.id, score=0,
                              status=ShortlistStatus.PENDING,
                              relationship_type="APPLIED"))
        db.add(Conversation(
            candidate_id=cand.id, job_id=target_job.id,
            collected={"name_source": name_source}, status="ACTIVE",
            last_intent="GENERAL",
            history=[{"dir": "in", "text": body_text[:300]},
                     {"dir": "out", "text": r["reply"][:300]}],
        ))

    reply_to = raw_jid if (raw_jid and "@" in raw_jid) else phone_10
    await send_whatsapp(reply_to, r["reply"], db=db)
    await _trace(db, "LEAD_CREATED", f"new lead #{cand.id} ({name}) from {phone_10}")
    await db.commit()


async def _handle_inbound(from_jid: str, body_text: str, session: str,
                          raw_jid: str | None = None, push_name: str | None = None,
                          message_id: str | None = None):
    """Process one inbound message; on failure, release it so a retry can succeed.

    The idempotency row is committed before processing, so without this a crash
    part-way through marked the message "already handled" forever and the
    candidate's reply was silently lost.
    """
    try:
        await _handle_inbound_once(from_jid, body_text, session, raw_jid=raw_jid,
                                   push_name=push_name, message_id=message_id)
    except Exception:
        if message_id:
            try:
                from sqlalchemy import delete
                from app.models.wa_inbound import WaInbound
                async with AsyncSessionLocal() as db:
                    await db.rollback()
                    await db.execute(delete(WaInbound).where(
                        WaInbound.message_id == str(message_id)[:160]))
                    await db.commit()
            except Exception as cleanup_exc:
                logger.error("Could not release inbound message %s for retry: %s",
                             message_id, cleanup_exc)
        raise


async def _handle_inbound_once(from_jid: str, body_text: str, session: str,
                               raw_jid: str | None = None, push_name: str | None = None,
                               message_id: str | None = None):
    """Core logic — runs in background after 200 is returned to WAHA.

    Uses Claude AI to classify the reply intent, then auto-responds accordingly.
    Falls back to keyword matching when AI is unavailable.
    """
    phone_10 = _clean_phone(from_jid)
    logger.info("Inbound WhatsApp from %s (%s): %r", from_jid, phone_10, body_text[:80])

    async with AsyncSessionLocal() as db:
        # Idempotency: WhatsApp can re-deliver the same message (reconnects, dup
        # upserts). Record its id once; a repeat is skipped so we never auto-reply
        # to the same message twice.
        if message_id:
            from app.models.wa_inbound import WaInbound
            db.add(WaInbound(message_id=str(message_id)[:160], phone=phone_10))
            try:
                await db.commit()
            except Exception:
                await db.rollback()
                await _trace(db, "DUPLICATE", f"msg {message_id} already handled — skipped")
                return

        raw_note = ""
        if raw_jid and raw_jid != from_jid:
            raw_note = f" (raw {raw_jid})"
        await _trace(db, "RECEIVED", f"from {phone_10}{raw_note}: {body_text[:110]}")

        # Guard: broadcasts / status / malformed senders have no real number.
        # Without this, an empty phone makes the LIKE query match a random candidate.
        if len(phone_10) < 8 or from_jid.endswith("@broadcast") or "broadcast" in (from_jid or "").lower():
            await _trace(db, "IGNORED", f"non-personal sender ({(from_jid or '')[:40]})")
            return

        # Find candidate by phone (match last 10 digits)
        result = await db.execute(
            select(Candidate).where(
                or_(
                    Candidate.phone.like(f"%{phone_10}"),
                    Candidate.whatsapp.like(f"%{phone_10}"),
                )
            )
        )
        candidate = result.scalars().first()
        if not candidate:
            # Unknown sender → HR front desk: greet & capture genuine job-seekers.
            await _front_desk(db, phone_10, body_text, push_name, raw_jid)
            return

        # If the candidate states a better name, capture it. This upgrades
        # WhatsApp placeholders and short nicknames like "Ashu" -> "Ashish Gupta".
        from app.utils.names import clean_name, is_placeholder_name, extract_name_from_text
        stated_name_now = False
        try:
            stated = extract_name_from_text(body_text)
            current_name = clean_name(candidate.name)
            current_words = current_name.split()
            if stated and (
                is_placeholder_name(candidate.name, candidate.phone or candidate.whatsapp)
                or len(current_words) <= 1
                or current_name.lower() in stated.lower()
            ):
                candidate.name = stated[:120]
                stated_name_now = True
                await db.commit()
                await _trace(db, "NAME_CAPTURED", f"candidate {candidate.id} -> '{stated}'")
        except Exception:
            pass

        # Prefer an active entry, but fall back to the most recent entry of ANY
        # status so a genuine reply is never silently dropped on a technicality.
        #
        # Among candidates, prefer a REAL (non-bucket) job over the "General
        # Inquiry (Unassigned)" sentinel, even if the bucket entry is newer.
        # Without this, a candidate already engaged on a real job — possibly
        # with an open interview — who gets a second, thinner Unassigned entry
        # (duplicate lead, re-source, stray "Hello") has that newer entry win
        # on recency alone, silently routing them into the roleless bucket
        # flow, which has no interview/history awareness at all.
        from app.services.unassigned import UNASSIGNED_JOB_TITLE
        _bucket_job_id = (await db.execute(
            select(Job.id).where(Job.title == UNASSIGNED_JOB_TITLE)
        )).scalar_one_or_none()

        def _prefer_real_job(entries: list) -> "ShortlistEntry | None":
            if not entries:
                return None
            return next((e for e in entries if e.job_id != _bucket_job_id), entries[0])

        sl_res = await db.execute(
            select(ShortlistEntry)
            .where(
                and_(
                    ShortlistEntry.candidate_id == candidate.id,
                    ShortlistEntry.status.in_([
                        ShortlistStatus.CONTACTED,
                        ShortlistStatus.INTERESTED,
                        ShortlistStatus.SHORTLISTED,
                        ShortlistStatus.INTERVIEW_SCHEDULED,
                        ShortlistStatus.PENDING,
                    ]),
                )
            )
            .order_by(ShortlistEntry.created_at.desc())
        )
        entry = _prefer_real_job(sl_res.scalars().all())
        if not entry:
            any_res = await db.execute(
                select(ShortlistEntry)
                .where(ShortlistEntry.candidate_id == candidate.id)
                .order_by(ShortlistEntry.created_at.desc())
            )
            entry = _prefer_real_job(any_res.scalars().all())
        if not entry:
            await _trace(db, "NO_ENTRY",
                          f"candidate {candidate.id} ({candidate.name}) has no shortlist entry")
            return

        if entry.status in (ShortlistStatus.OFFER_SENT, "OFFER_SENT", "OFFER_MADE"):
            await _trace(db, "OFFER_MADE_NO_AUTO",
                         f"candidate {candidate.id} ({candidate.name}) has status Offer Made; skipping auto reply")
            return

        job_res = await db.execute(select(Job).where(Job.id == entry.job_id))
        job = job_res.scalar_one_or_none()
        if not job:
            return

        phone_wa = candidate.whatsapp or candidate.phone or ""
        # Reply to the EXACT conversation the candidate messaged from. For WhatsApp
        # privacy IDs (<id>@lid) the stored digits aren't a routable number, so a
        # reply built from them never arrives — sending to the original JID does.
        reply_to = raw_jid if (raw_jid and "@" in raw_jid) else phone_wa
        name_parts = (candidate.name or "").split()
        first_name = name_parts[0] if name_parts else "there"
        company = job.company or "K. Girdharlal International"

        # ── Ownership check (conversation-intelligence layer, checkpoint 1) ──
        # If a recruiter owns ANY thread with this person — or has one open /
        # is typing — the AI does not generate, reply, confirm slots, or move
        # statuses. The inbound turn is still recorded so the recruiter sees
        # it in the chat; a ledger event says why the AI stayed silent.
        from app.services.conversation_policy import (
            CLOSED as _CONV_CLOSED, auto_reply_on, effective_mode,
            human_involved, record_event as _record_conv_event,
        )
        _all_convs = (await db.execute(
            select(Conversation).where(Conversation.candidate_id == candidate.id)
        )).scalars().all()
        _block_reason = None
        for _c in _all_convs:
            _held, _why = human_involved(_c)
            if _held:
                _block_reason = _why
                break
            # Auto-reply switched off on a live thread silences EVERY automatic
            # message (canned replies and rejections too, not only AI-written
            # ones). A closed thread always has it off, so that does not count.
            if not auto_reply_on(_c) and effective_mode(_c) != _CONV_CLOSED:
                _block_reason = "auto_reply_disabled"
                break
        if _block_reason is not None:
            from datetime import datetime as _dt
            _tgt = next((c for c in _all_convs if c.job_id == entry.job_id), _all_convs[0])
            _thread = list(_tgt.history or [])
            _thread.append({"dir": "in", "text": body_text[:600], "ts": _dt.utcnow().isoformat()})
            _tgt.history = _thread[-500:]
            _tgt.updated_at = _dt.utcnow()
            await _record_conv_event(
                db, _tgt.id, "AI_REPLY_SUPPRESSED", actor_type="SYSTEM",
                reason=_block_reason, payload={"inbound": body_text[:200]},
            )
            await _trace(db, "AI_SUPPRESSED",
                         f"candidate {candidate.id} ({candidate.name}): {_block_reason} — human owns this chat")
            await db.commit()
            return

        # ── Unassigned bucket: pin down which role they actually want ────────
        # Leads whose first message made no role clear sit in the bucket job.
        # Once their reply picks a role (menu number, title words, or an AI
        # read of free text) their pipeline entry AND thread move to that job;
        # until then the agent keeps asking instead of guessing.
        from app.services.unassigned import (
            is_unassigned_job, match_role_from_text, roles_menu_message,
        )
        if is_unassigned_job(job):
            from datetime import datetime as _dt
            from app.models.job import JobStatus
            active_jobs = (await db.execute(
                select(Job).where(Job.status == JobStatus.ACTIVE).order_by(Job.id)
            )).scalars().all()

            picked = match_role_from_text(body_text, active_jobs)
            if picked is None and active_jobs:
                from app.services.llm import llm_provider, llm_json
                if llm_provider() != "none":
                    menu = ", ".join(f"{i + 1}) {j.title}" for i, j in enumerate(active_jobs))
                    r = await llm_json(
                        f"A job-seeker was asked which of our open roles they want: {menu}. "
                        f'Their reply: "{body_text}". Return ONLY JSON: '
                        f'{{"choice": <1-based number of the role they clearly mean, or 0 if unclear>}}',
                        max_tokens=60,
                    )
                    try:
                        ch = int((r or {}).get("choice") or 0)
                        if 1 <= ch <= len(active_jobs):
                            picked = active_jobs[ch - 1]
                    except Exception:
                        pass

            # Their thread memory currently lives under the bucket job. A merged
            # candidate can have SEVERAL bucket threads — take them all, oldest
            # first, so nothing is left behind when they pick a role.
            conv_res = await db.execute(
                select(Conversation).where(and_(
                    Conversation.candidate_id == candidate.id,
                    Conversation.job_id == job.id,
                )).order_by(Conversation.updated_at.asc())
            )
            bucket_convs = conv_res.scalars().all()
            bucket_conv = bucket_convs[-1] if bucket_convs else None
            now_iso = _dt.utcnow().isoformat()

            if picked is not None:
                entry._change_actor = "CANDIDATE"
                entry._change_reason = (
                    f"Role identified from WhatsApp reply: {picked.title} ('{body_text[:40]}')"
                )
                entry.job_id = picked.id
                existing = (await db.execute(
                    select(Conversation).where(and_(
                        Conversation.candidate_id == candidate.id,
                        Conversation.job_id == picked.id,
                    ))
                )).scalars().first()
                # Stitch every thread into ONE conversation on the real job:
                # any earlier thread on that job first, then the bucket threads
                # in chronological order; newest collected values win.
                if existing or bucket_convs:
                    keep = existing or bucket_convs[0]
                    if keep in bucket_convs:
                        keep.job_id = picked.id
                    hist = list(keep.history or [])
                    coll = dict(keep.collected or {})
                    from app.services.conversation_policy import merge_conversation_refs
                    for bc in bucket_convs:
                        if bc is keep:
                            continue
                        hist.extend(bc.history or [])
                        for k, v in (bc.collected or {}).items():
                            if v not in (None, ""):
                                coll[k] = v
                        # Ledger events / queue rows FK into this thread — move
                        # them to the kept thread or the delete violates FKs.
                        await merge_conversation_refs(db, bc.id, keep.id)
                        await db.delete(bc)
                    keep.history = hist
                    keep.collected = coll
                    bucket_conv = keep
                else:
                    bucket_conv = Conversation(candidate_id=candidate.id, job_id=picked.id,
                                               collected={}, history=[], status="ACTIVE")
                    db.add(bucket_conv)
                confirm = (
                    f"Great! You're being considered for the *{picked.title}* role. 😊\n\n"
                    + details_request_message()
                )
                coll = dict(bucket_conv.collected or {})
                coll["_asked"] = True  # screening questions just went out — don't repeat them
                bucket_conv.collected = coll
                bucket_conv.history = (bucket_conv.history or []) + [
                    {"dir": "in", "text": body_text[:300], "ts": now_iso},
                    {"dir": "out", "text": confirm[:300], "ts": now_iso},
                ]
                await db.flush()   # bucket_conv may be new — need its id on the queue row
                await send_whatsapp(reply_to, confirm, db=db,
                                    conversation_id=bucket_conv.id)
                await _trace(db, "ROLE_ASSIGNED",
                             f"candidate {candidate.id} -> job {picked.id} ({picked.title})")
                await db.commit()
                return

            # A first-time lead who hasn't picked a role yet may still
            # reasonably ask where the office is. Answering that isn't "an
            # unclear role reply" — resending the identical role menu for it
            # (the old behaviour) is exactly the "open-jobs spam for unrelated
            # queries" pattern this bucket flow must not produce.
            _text_l = (body_text or "").lower()
            if picked is None and any(
                w in _text_l for w in
                ("address", "where is", "location", "how to reach", "how do i reach",
                 "directions", "office located", "map")
            ):
                from app.config import get_settings as _get_settings
                _addr_s = _get_settings()
                # Nudge forward without re-listing the whole numbered menu again
                # — that would just be a smaller version of the same repeat.
                menu_reminder = (
                    "\n\nOnce you let me know which role you're interested in, "
                    "I can share the full details!" if active_jobs else ""
                )
                ask = (f"Sure! 📍 Our office is:\n\n{_addr_s.office_address}\n\n"
                       f"🗺️ Map: {_addr_s.office_maps_url}{menu_reminder}")
                if not bucket_conv:
                    bucket_conv = Conversation(candidate_id=candidate.id, job_id=job.id,
                                               collected={}, history=[], status="ACTIVE")
                    db.add(bucket_conv)
                bucket_conv.history = (bucket_conv.history or []) + [
                    {"dir": "in", "text": body_text[:300], "ts": now_iso},
                    {"dir": "out", "text": ask[:300], "ts": now_iso},
                ]
                await db.flush()
                await send_whatsapp(reply_to, ask, db=db, conversation_id=bucket_conv.id)
                await _trace(db, "BUCKET_LOCATION_ANSWERED",
                             f"candidate {candidate.id} asked for office location while unassigned")
                await db.commit()
                return

            if not active_jobs:
                await _trace(db, "NO_ACTIVE_JOBS",
                             f"candidate {candidate.id} waiting in Unassigned; no open roles to offer")
                return

            if not bucket_conv:
                bucket_conv = Conversation(candidate_id=candidate.id, job_id=job.id,
                                           collected={}, history=[], status="ACTIVE")
                db.add(bucket_conv)

            # Anti-repeat / escalation: a real candidate replied to this exact
            # menu 10+ times over several days — greetings, their own name,
            # full screening details, a confused question, an interview
            # confirmation — and got the identical numbered list every single
            # time because none of it named a role. Resending forever is not
            # acceptable; after a couple of unclear replies, stop and hand the
            # thread to a human instead of repeating.
            bucket_coll = dict(bucket_conv.collected or {})
            bucket_asks = int(bucket_coll.get("_bucket_asks", 0))
            if bucket_asks >= 2:
                ask = ("No problem — let me connect you with our HR team who can help "
                       "you directly from here. 🙏")
                await _trace(db, "BUCKET_ESCALATED",
                             f"candidate {candidate.id} unclear after {bucket_asks} attempts — handed to HR")
                bucket_conv.history = (bucket_conv.history or []) + [
                    {"dir": "in", "text": body_text[:300], "ts": now_iso},
                    {"dir": "out", "text": ask[:300], "ts": now_iso},
                ]
                bucket_conv.needs_human = True
                await db.flush()
                await send_whatsapp(reply_to, ask, db=db, conversation_id=bucket_conv.id)
                from app.services.conversation_policy import (
                    SHARED_ASSIST as _bucket_shared, transition as _bucket_transition,
                )
                try:
                    await _bucket_transition(db, bucket_conv, _bucket_shared, actor_type="AI",
                                             reason="bucket_unclear_after_repeated_attempts")
                except Exception as exc:
                    logger.warning("SHARED_ASSIST transition failed for bucket conv %d: %s",
                                   bucket_conv.id, exc)
                await db.commit()
                return

            ask = roles_menu_message(active_jobs)
            bucket_coll["_bucket_asks"] = bucket_asks + 1
            bucket_conv.collected = bucket_coll
            bucket_conv.history = (bucket_conv.history or []) + [
                {"dir": "in", "text": body_text[:300], "ts": now_iso},
                {"dir": "out", "text": ask[:300], "ts": now_iso},
            ]
            await db.flush()   # bucket_conv may be new — need its id on the queue row
            await send_whatsapp(reply_to, ask, db=db,
                                conversation_id=bucket_conv.id)
            await _trace(db, "ROLE_ASKED", f"candidate {candidate.id} asked to pick a role")
            await db.commit()
            return

        if getattr(job.status, "value", job.status) != "ACTIVE":
            await _trace(db, "INACTIVE_JOB", f"job {job.id} is {job.status}; no WhatsApp automation")
            return

        # Load (or start) the running conversation thread for this candidate+job
        # before any scheduling shortcut, so document-required details and age
        # restrictions can block premature interview confirmation.
        conv_res = await db.execute(
            select(Conversation).where(
                and_(
                    Conversation.candidate_id == candidate.id,
                    Conversation.job_id == entry.job_id,
                )
            )
        )
        conv = conv_res.scalars().first()
        if not conv:
            conv = Conversation(candidate_id=candidate.id, job_id=entry.job_id,
                                collected={}, history=[], status="ACTIVE")
            db.add(conv)
        await db.flush()   # conv.id goes on every queued reply row

        # ── Sender-identity check (Track A, additive) ────────────────────────
        # Confirmed live incident: a WhatsApp Business auto-reply from a
        # sanitary-pad company ("Nirmaya Care", via whatauto.ai) was logged and
        # processed as candidate Rahul Srivastava's own reply. This runs before
        # ANY recruitment logic — stage updates, reply counting, AI generation —
        # so a business account, automated bot, or wrong-number message can
        # never be treated as a genuine candidate response. Every check is
        # logged regardless of outcome; nothing here deletes or unlinks a
        # candidate/conversation, and no existing field's meaning changes.
        from app.models.sender_identity import IdentityReview, SenderIdentityCheck
        from app.services.sender_identity import classify_sender

        _sender_check = classify_sender(body_text=body_text)
        db.add(SenderIdentityCheck(
            candidate_id=candidate.id, conversation_id=conv.id,
            incoming_message_id=str(message_id) if message_id else None,
            normalized_phone=phone_10, sender_type=_sender_check["sender_type"],
            identity_match_status=_sender_check["identity_match_status"],
            confidence=_sender_check["confidence"], signals=_sender_check["signals"],
            automation_allowed=_sender_check["automation_allowed"],
            reason=_sender_check["reason"],
        ))
        if not _sender_check["automation_allowed"]:
            _business_name = None
            for _sig in _sender_check["signals"]:
                if _sig.startswith("business_greeting:"):
                    _business_name = _sig.split(":", 1)[1]
                    break
            _existing_review = (await db.execute(
                select(IdentityReview).where(
                    IdentityReview.conversation_id == conv.id,
                    IdentityReview.review_status == "OPEN",
                )
            )).scalars().first()
            if not _existing_review:
                db.add(IdentityReview(
                    candidate_id=candidate.id, conversation_id=conv.id,
                    mismatch_reason=_sender_check["sender_type"],
                    detected_business_name=_business_name,
                    confidence=_sender_check["confidence"],
                    evidence=_sender_check["signals"],
                ))
            # Preserve the message (visible in the chat), but do not run any
            # recruitment logic, count a reply, or generate an AI response.
            from datetime import datetime as _dt
            thread = list(conv.history or [])
            thread.append({"dir": "in", "text": body_text[:600], "ts": _dt.utcnow().isoformat()})
            conv.history = thread[-500:]
            conv.updated_at = _dt.utcnow()
            await _trace(db, "IDENTITY_MISMATCH",
                         f"candidate {candidate.id}: sender_type={_sender_check['sender_type']} "
                         f"({_sender_check['reason']})")
            await db.commit()
            return

        # Ownership context for every automated reply this turn. The version
        # snapshot is taken BEFORE the model composes: if a recruiter takes
        # over while the LLM call is in flight, the version moves and the
        # reply dies at the pre-send gate instead of talking over the human.
        from app.services.conversation_policy import (
            CLOSED as _MODE_CLOSED, SHARED_ASSIST as _MODE_SHARED,
            AI_OWNED as _MODE_AI, effective_mode as _effective_mode,
            transition as _conv_transition,
        )
        # A benignly-closed thread reopens when the candidate writes again
        # (plan §C: CLOSED → AI_OWNED on a new safe message). Risk-flagged
        # closes stay closed until Phase 2's classifier decides the routing.
        if _effective_mode(conv) == _MODE_CLOSED:
            try:
                await _conv_transition(db, conv, _MODE_AI, actor_type="SYSTEM",
                                       reason="reopen_on_candidate_message")
            except Exception as exc:
                logger.warning("Reopen failed for conv %d: %s", conv.id, exc)
        _conv_version = conv.version or 0

        collected_now = dict(conv.collected or {})
        collected_now.update(_extract_fields(body_text))

        # Name trust: a record created from a WhatsApp push name (front desk lead)
        # carries name_source="push_name" — that display name may belong to someone
        # else entirely (e.g. a family member's phone), so replies never greet by it
        # until the person states their own name in the chat.
        if stated_name_now or collected_now.get("full_name"):
            collected_now["name_source"] = "stated"
        name_trusted = (
            collected_now.get("name_source") != "push_name"
            and not is_placeholder_name(candidate.name, candidate.phone or candidate.whatsapp)
        )
        safe_name = (candidate.name or "").strip() if name_trusted else ""
        # If they typed out a different contact number than the one they're
        # messaging from, leave a trail — it's a strong duplicate-record signal.
        stated_phone = collected_now.get("stated_phone")
        if stated_phone and stated_phone != phone_10[-10:]:
            await _trace(db, "STATED_PHONE",
                         f"candidate {candidate.id} messaged from {phone_10} but stated {stated_phone}")

        # score 0 means "not scored yet" (fresh sourced/imported candidates all
        # start at 0) — rejecting them on their first "Hello" closed perfectly
        # good conversations while the agent was still greeting them. Only an
        # ACTUAL low score (scored > 0 but below threshold) rejects.
        if (entry.score and entry.score < MIN_WHATSAPP_SHORTLIST_SCORE
                and entry.status not in (ShortlistStatus.INTERVIEW_SCHEDULED, ShortlistStatus.HIRED)):
            entry._change_actor = "SYSTEM"
            entry._change_reason = f"Automated rejection: score ({entry.score:.1f}) below threshold ({MIN_WHATSAPP_SHORTLIST_SCORE})"
            entry.status = ShortlistStatus.REJECTED
            conv.status = "CLOSED"
            conv.last_intent = "REJECTED"
            await send_whatsapp(reply_to, _rejection_message(safe_name, job.title), db=db,
                                conversation_id=conv.id)
            try:
                await _conv_transition(db, conv, _MODE_CLOSED, actor_type="SYSTEM",
                                       reason="score_below_threshold")
            except Exception as exc:
                logger.warning("Ownership close failed for conv %d: %s", conv.id, exc)
            await _trace(db, "REJECTED", f"candidate {candidate.id} score {entry.score} below {MIN_WHATSAPP_SHORTLIST_SCORE}")
            await db.commit()
            return

        age = _age_value(collected_now)
        if age is not None and not _age_allowed(age):
            entry._change_actor = "SYSTEM"
            entry._change_reason = f"Automated rejection: age ({age}) outside allowed range ({MIN_CANDIDATE_AGE}-{MAX_CANDIDATE_AGE})"
            entry.status = ShortlistStatus.REJECTED
            conv.collected = collected_now
            conv.status = "CLOSED"
            conv.last_intent = "AGE_REJECTED"
            await send_whatsapp(reply_to, _rejection_message(safe_name, job.title), db=db,
                                conversation_id=conv.id)
            try:
                await _conv_transition(db, conv, _MODE_CLOSED, actor_type="SYSTEM",
                                       reason="age_outside_range")
            except Exception as exc:
                logger.warning("Ownership close failed for conv %d: %s", conv.id, exc)
            await _trace(db, "REJECTED", f"candidate {candidate.id} age {age} outside {MIN_CANDIDATE_AGE}-{MAX_CANDIDATE_AGE}")
            await db.commit()
            return

        # Mark outreach log as REPLIED
        log_res = await db.execute(
            select(OutreachLog).where(
                and_(
                    OutreachLog.candidate_id == candidate.id,
                    OutreachLog.job_id == entry.job_id,
                    OutreachLog.status == OutreachStatus.SENT,
                )
            ).order_by(OutreachLog.sent_at.desc())
        )
        last_log = log_res.scalars().first()
        if last_log:
            last_log.status = OutreachStatus.REPLIED
            last_log.reply_text = body_text[:500]

        phone_wa = candidate.whatsapp or candidate.phone or ""
        # Reply to the EXACT conversation the candidate messaged from. For WhatsApp
        # privacy IDs (<id>@lid) the stored digits aren't a routable number, so a
        # reply built from them never arrives — sending to the original JID does.
        reply_to = raw_jid if (raw_jid and "@" in raw_jid) else phone_wa
        name_parts = (candidate.name or "").split()
        first_name = name_parts[0] if name_parts else "there"
        company = job.company or "K. Girdharlal International"

        # ── Slot number check first (fastest path, no AI needed) ────────────
        slot_choice = _slot_choice(body_text)
        if slot_choice is not None and not is_positive(body_text):
            can_schedule, missing_for_schedule = _can_schedule(collected_now, body_text, conv.history)
            if not can_schedule:
                conv.collected = collected_now
                conv.status = "ACTIVE"
                prompt = details_request_message(next_screening_field(collected_now, _has_resume_signal(body_text, conv.history)))
                await send_whatsapp(reply_to, prompt, db=db,
                                    conversation_id=conv.id)
                await _trace(db, "DETAILS_REQUIRED", f"candidate {candidate.id} tried slot before details")
                await db.commit()
                return

            interview_res = await db.execute(
                select(Interview).where(
                    and_(
                        Interview.candidate_id == candidate.id,
                        Interview.job_id == entry.job_id,
                        Interview.status.in_([
                            InterviewStatus.PROPOSED,
                            InterviewStatus.AWAITING_CONFIRMATION,
                            InterviewStatus.RESCHEDULED,
                            InterviewStatus.RESCHEDULE_REQUESTED,
                        ]),
                    )
                ).order_by(Interview.created_at.desc())
            )
            interview = interview_res.scalars().first()
            if interview:
                try:
                    slots_raw = json.loads(interview.proposed_slots or "[]")
                    if slot_choice < len(slots_raw):
                        from datetime import datetime
                        raw_slot = slots_raw[slot_choice]
                        # A slot that has passed, or that another candidate has
                        # already confirmed, must not be booked: offer new times.
                        from app.services.scheduling import (
                            SlotUnavailable, ensure_slot_available, parse_slot, refresh_slots,
                        )
                        chosen_dt = parse_slot(raw_slot)
                        if chosen_dt is not None:
                            try:
                                await ensure_slot_available(db, interview, chosen_dt)
                            except SlotUnavailable:
                                fresh = await refresh_slots(db, interview)
                                options = "\n".join(f"{i + 1}. {s}" for i, s in enumerate(fresh))
                                await send_whatsapp(
                                    reply_to,
                                    "Sorry, that time is no longer available. "
                                    "Please choose one of these new timings:\n\n"
                                    f"{options}\n\nReply *1*, *2*, or *3* to book.",
                                    db=db, conversation_id=conv.id,
                                )
                                await _trace(db, "SLOT_UNAVAILABLE",
                                             f"candidate {candidate.id} picked an unavailable slot; new slots sent")
                                await db.commit()
                                return
                        try:
                            interview.scheduled_at = datetime.fromisoformat(raw_slot)
                        except ValueError:
                            clean = raw_slot.replace(" IST", "")
                            # IST slot string -> store UTC-naive (matches the UI /
                            # calendar which read scheduled_at as UTC).
                            interview.scheduled_at = ist_to_utc(datetime.strptime(clean, "%A, %d %B %Y %I:%M %p"))
                        from app.services.interview_status import mark_interview_confirmed
                        mark_interview_confirmed(
                            interview,
                            scheduled_at=interview.scheduled_at,
                            source="WHATSAPP",
                            response_text=body_text,
                        )
                        if interview.round == InterviewRound.SCREENING:
                            interview.round = InterviewRound.FACE_TO_FACE
                        interview.location = get_settings().office_address
                        entry._change_actor = "CANDIDATE"
                        entry._change_reason = f"Candidate confirmed proposed slot #{slot_choice + 1} ({raw_slot}) via WhatsApp select text: '{body_text[:40]}'"
                        entry.status = ShortlistStatus.INTERVIEW_CONFIRMED
                        slot_dt = interview.scheduled_at
                        await send_whatsapp(
                            reply_to,
                            "✅ Confirmed! Here are your interview details:\n\n"
                            + schedule_block(designation=job.title, scheduled_at=slot_dt)
                            + "\n\nPlease arrive 10 minutes early. See you then! 👋",
                            db=db, conversation_id=conv.id,
                        )
                        logger.info("Interview %d CONFIRMED — candidate %d slot %d", interview.id, candidate.id, slot_choice + 1)
                        # Auto-add to Google Calendar (face-to-face only; never raises)
                        from app.services.calendar_invite import send_face_to_face_calendar_invite
                        await send_face_to_face_calendar_invite(interview, candidate, job, db=db)
                except Exception as exc:
                    logger.error("Slot confirmation error: %s", exc)
                await db.commit()
                return
            # No active proposal — fall through to AI classification

        # ── Interview-response classification (deterministic, before the AI
        # agent) ─────────────────────────────────────────────────────────────
        # A candidate may already have an open interview. Free-text confirm /
        # decline / reschedule / cancel replies (English or Hinglish) must be
        # recognized here — previously only a bare "1"/"2"/"3" digit (above)
        # could confirm a slot, so any natural-language reply fell straight
        # through to converse() below, which had no interview data at all.
        from app.models.interview import InterviewStatus as _IStatus
        from app.services.interview_status import (
            OPEN_INTERVIEW_STATUSES, apply_manual_interview_status,
            decide_interview_action, mark_interview_confirmed,
            mark_interview_reschedule_requested,
        )
        candidate_visible_statuses = [s for s in OPEN_INTERVIEW_STATUSES if s != _IStatus.DRAFT]
        interview_ctx_res = await db.execute(
            select(Interview).where(
                and_(
                    Interview.candidate_id == candidate.id,
                    Interview.job_id == entry.job_id,
                    Interview.status.in_(candidate_visible_statuses),
                )
            ).order_by(Interview.created_at.desc())
        )
        open_interview = interview_ctx_res.scalars().first()

        if open_interview is not None:
            # "The confirmation link isn't working" — answer this deterministically,
            # never via the LLM. A live incident showed the AI confidently telling a
            # candidate "we haven't shared any slot link" when we absolutely had —
            # actively undermining trust instead of just being unhelpful. The link
            # itself may be broken (it was, until today) or just confusing; either
            # way the candidate can always confirm right here by replying 1/2/3.
            _link_issue_re = re.compile(
                r"link.{0,25}(not\s*working|nahi\s*chal|nahi\s*khul|error|broken|"
                r"expired|invalid|work\s*nahi|open\s*nahi)|"
                r"(not\s*working|nahi\s*chal|error|expired|invalid).{0,25}link",
                re.I,
            )
            if _link_issue_re.search(body_text or ""):
                try:
                    slots_raw = json.loads(open_interview.proposed_slots or "[]")
                except Exception:
                    slots_raw = []
                if slots_raw:
                    slot_lines = "\n".join(f"  {i+1}. {s}" for i, s in enumerate(slots_raw[:3]))
                    reply = (
                        "No worries — you don't need that link at all! Just reply with "
                        "*1*, *2*, or *3* right here on WhatsApp to confirm your preferred "
                        f"time:\n\n{slot_lines}"
                    )
                else:
                    reply = ("Sorry about that! Let me sort out a fresh confirmation link "
                             "for you and follow up shortly.")
                conv.last_intent = "SCHEDULE_QUERY"
                _append_turn(conv, body_text, reply)
                await send_whatsapp(reply_to, reply, db=db, conversation_id=conv.id)
                await _trace(db, "LINK_ISSUE_HANDLED",
                             f"candidate {candidate.id} reported a broken/confusing link; "
                             f"offered the WhatsApp digit-reply option instead")
                await db.commit()
                return

            decision = decide_interview_action(
                interview=open_interview,
                candidate_response_text=body_text,
                candidate_message_id=message_id,
            )
            action_kind = decision["action"]
            interview_first = (candidate.name or "").split()[0] if candidate.name else "there"

            if action_kind == "MARK_CONFIRMED":
                mark_interview_confirmed(
                    open_interview, scheduled_at=open_interview.scheduled_at,
                    source="WHATSAPP", confirmation_message_id=message_id,
                    response_text=body_text,
                )
                if open_interview.round == InterviewRound.SCREENING:
                    open_interview.round = InterviewRound.FACE_TO_FACE
                open_interview.location = open_interview.location or get_settings().office_address
                entry._change_actor = "CANDIDATE"
                entry._change_reason = f"Candidate confirmed interview via WhatsApp: '{body_text[:60]}'"
                entry.status = ShortlistStatus.INTERVIEW_CONFIRMED
                conv.last_intent = "INTERVIEW_ATTENDANCE_CONFIRMATION"
                reply = ("✅ Confirmed! Here are your interview details:\n\n"
                         + schedule_block(designation=job.title, scheduled_at=open_interview.scheduled_at)
                         + "\n\nPlease arrive 10 minutes early. See you then! 👋")
                _append_turn(conv, body_text, reply)
                await send_whatsapp(reply_to, reply, db=db, conversation_id=conv.id)
                from app.services.calendar_invite import send_face_to_face_calendar_invite
                await send_face_to_face_calendar_invite(open_interview, candidate, job, db=db)
                await _trace(db, "INTERVIEW_CONFIRMED_FREETEXT",
                             f"candidate {candidate.id} confirmed via free text: '{body_text[:60]}'")
                await db.commit()
                return

            if action_kind == "MARK_DECLINED":
                apply_manual_interview_status(
                    open_interview, InterviewStatus.DECLINED, actor="CANDIDATE",
                    reason=f"Candidate declined via WhatsApp: '{body_text[:60]}'",
                )
                entry._change_actor = "CANDIDATE"
                entry._change_reason = decision["reason"]
                entry.status = ShortlistStatus.NOT_INTERESTED
                conv.last_intent = "NOT_INTERESTED"
                reply = (f"No problem at all, {interview_first} — thank you for letting me know. "
                         f"I'll keep your profile on file and reach out if a better-suited role comes up. "
                         f"Wishing you all the best! 🙏")
                _append_turn(conv, body_text, reply)
                await send_whatsapp(reply_to, reply, db=db, conversation_id=conv.id)
                try:
                    await _conv_transition(db, conv, _MODE_CLOSED, actor_type="AI",
                                           reason="candidate_declined_interview")
                except Exception as exc:
                    logger.warning("Ownership close failed for conv %d: %s", conv.id, exc)
                await _trace(db, "INTERVIEW_DECLINED",
                             f"candidate {candidate.id} declined interview via free text")
                await db.commit()
                return

            if action_kind in ("MARK_CANCELLED", "MARK_RESCHEDULE_REQUESTED"):
                if action_kind == "MARK_CANCELLED":
                    apply_manual_interview_status(
                        open_interview, InterviewStatus.CANCELLED, actor="CANDIDATE",
                        reason=f"Candidate cancelled via WhatsApp: '{body_text[:60]}'",
                    )
                else:
                    mark_interview_reschedule_requested(
                        open_interview, response_text=body_text, source_message_id=message_id,
                    )
                entry._change_actor = "CANDIDATE"
                entry._change_reason = decision["reason"]
                reply = decision.get("suggested_reply") or (
                    f"No problem, {interview_first} — could you share a time that works better? "
                    f"I'll connect you with our HR team to confirm a new slot."
                )
                conv.last_intent = "RESCHEDULE"
                conv.needs_human = True
                _append_turn(conv, body_text, reply)
                await send_whatsapp(reply_to, reply, db=db, conversation_id=conv.id)
                try:
                    await _conv_transition(db, conv, _MODE_SHARED, actor_type="AI",
                                           reason=f"interview_{action_kind.lower()}")
                except Exception as exc:
                    logger.warning("SHARED_ASSIST transition failed for conv %d: %s", conv.id, exc)
                await _trace(db, "INTERVIEW_" + action_kind,
                             f"candidate {candidate.id}: '{body_text[:60]}'")
                await db.commit()
                return
            # SEND_CLARIFICATION / NEEDS_VERIFICATION / NO_ACTION /
            # MARK_AWAITING_CONFIRMATION / SUGGEST_TO_RECRUITER: not confident
            # enough to auto-act. Fall through to converse() below, which now
            # receives this interview's real facts (see interview_* kwargs)
            # instead of having no idea one exists.

        # ── Conversation Agent (multi-turn, with memory) ─────────────────────
        salary_info = "No bar for the right candidate"
        if job.salary_min and job.salary_max:
            salary_info = f"₹{int(job.salary_min):,}–₹{int(job.salary_max):,}/month"
        elif job.salary_min:
            salary_info = f"₹{int(job.salary_min):,}+/month"

        # Load (or start) the running conversation thread for this candidate+job
        conv_res = await db.execute(
            select(Conversation).where(
                and_(
                    Conversation.candidate_id == candidate.id,
                    Conversation.job_id == entry.job_id,
                )
            )
        )
        conv = conv_res.scalars().first()
        if not conv:
            conv = Conversation(candidate_id=candidate.id, job_id=entry.job_id,
                                collected={}, history=[], status="ACTIVE")
            db.add(conv)

        # Job-context signals for the agent (anti-assumption):
        #  • job_confirmed — did we actually engage this candidate FOR this job?
        #    An ADVANCED status (CONTACTED/INTERESTED/RESUME_*/INTERVIEW_*/…) means
        #    yes; a freshly-sourced PENDING/SHORTLISTED lead does not. When not
        #    confirmed the agent must not assert the role from system state alone.
        #  • other_active_jobs — real open roles the agent may offer as options,
        #    so it never invents a role and can clarify with the true menu.
        from app.models.shortlist import ADVANCED_STATUSES
        from app.models.job import JobStatus as _JS
        from app.services.unassigned import is_unassigned_job as _is_unassigned
        job_confirmed = entry.status in ADVANCED_STATUSES
        _oa = (await db.execute(
            select(Job).where(Job.status == _JS.ACTIVE).order_by(Job.id)
        )).scalars().all()
        other_active_jobs = [j.title for j in _oa if j.id != job.id and not _is_unassigned(j)]

        # Interview facts for the agent (anti-blindness): `open_interview` was
        # resolved above by the deterministic interview-response check, which
        # only reaches this point when it did NOT auto-act — converse() must
        # still be able to see and talk about the interview accurately.
        interview_proposed_slots = None
        if open_interview is not None and not open_interview.scheduled_at and open_interview.proposed_slots:
            try:
                interview_proposed_slots = json.loads(open_interview.proposed_slots)
            except Exception:
                interview_proposed_slots = None

        classification = await converse(
            candidate=candidate,
            job=job,
            history=conv.history or [],
            collected=collected_now,
            new_text=body_text,
            salary_info=salary_info,
            name_trusted=name_trusted,
            job_confirmed=job_confirmed,
            other_active_jobs=other_active_jobs,
            interview_status=(
                getattr(open_interview.status, "value", open_interview.status)
                if open_interview else None
            ),
            interview_scheduled_at=(open_interview.scheduled_at if open_interview else None),
            interview_location=(open_interview.location if open_interview else None),
            interview_proposed_slots=interview_proposed_slots,
        )

        intent = classification.get("intent", "GENERAL")
        action = classification.get("action", "answer")
        auto_response = classification.get("reply", "")
        needs_human = classification.get("needs_human", False)
        new_collected = classification.get("collected", conv.collected or {})
        # Deterministic backstop: if the AI's own reply promises to "check with
        # HR" or "get back to you", track it — but only force escalation on the
        # SECOND such stall for this conversation, not the first. The first is
        # usually just the normal end of screening ("HR will review and get
        # back to you") — escalating every one of those would flood the queue
        # with routine cases. A live incident showed the real failure reveals
        # itself when the SAME kind of stall fires again: that means nobody
        # actually followed up the first time, and the model's own
        # needs_human flag alone isn't reliable enough to catch it.
        if not needs_human and re.search(
            r"check(?:ing)?\s+with\s+(?:the\s+)?(?:hr|hiring)|"
            r"get\s+back\s+to\s+you|"
            r"let\s+you\s+know\s+as\s+soon\s+as|"
            r"i'?ll\s+need\s+to\s+check|"
            r"still\s+waiting\s+for\s+(?:confirmation|an?\s+update)",
            auto_response or "", re.I,
        ):
            prior_stalls = int((conv.collected or {}).get("_stall_count", 0))
            if isinstance(new_collected, dict):
                new_collected["_stall_count"] = prior_stalls + 1
            if prior_stalls >= 1:
                needs_human = True

        # Persist the agent's suggested next action (internal metadata, not a
        # visible chip) so HR sees it in the inbox/profile. No schema change.
        _next_action = (classification.get("next_action") or "").strip()
        if isinstance(new_collected, dict) and _next_action:
            new_collected["_next_action"] = _next_action

        # Save last intent in conversation
        conv.last_intent = intent
        
        # Update recruitment status in ShortlistEntry
        update_recruitment_status(entry, body_text, intent, new_collected)
        
        # Update Candidate profile fields from collected facts
        try:
            from app.utils.names import clean_name, is_placeholder_name
            full_name = new_collected.get("full_name")
            if full_name and not is_placeholder_name(full_name, candidate.phone or candidate.whatsapp):
                if clean_name(candidate.name).lower() != clean_name(full_name).lower():
                    candidate.name = full_name[:120]
            
            designation = new_collected.get("designation")
            # Never overwrite an HR-confirmed designation from chat extraction.
            if designation and designation.strip() and candidate.designation_source != "MANUAL":
                candidate.current_role = designation[:120]
                candidate.designation_source = "WHATSAPP"
                
            current_company = new_collected.get("current_company")
            if current_company and current_company.strip():
                candidate.current_employer = current_company[:120]
                
            location = new_collected.get("location")
            if location and location.strip():
                candidate.location = location[:120]
                
            exp_val = parse_experience(new_collected.get("total_experience"))
            if exp_val is not None:
                candidate.experience_years = exp_val
                
            cur_sal = parse_monthly_salary(new_collected.get("current_ctc"))
            if cur_sal is not None:
                candidate.current_salary = cur_sal
                
            exp_sal = parse_monthly_salary(new_collected.get("expected_ctc"))
            if exp_sal is not None:
                candidate.expected_salary = exp_sal
                
            np_days = parse_notice_period(new_collected.get("notice_period"))
            if np_days is not None:
                candidate.notice_period_days = np_days
        except Exception as e:
            logger.error("Error updating candidate profile from collected data: %s", e)

        logger.info("Reply for candidate %d: intent=%s action=%s", candidate.id, intent, action)
        await _trace(db, "HANDLED",
                     f"candidate {candidate.id} ({candidate.name}) intent={intent} action={action}")

        age_after = _age_value(new_collected)
        if age_after is not None and not _age_allowed(age_after):
            entry.status = ShortlistStatus.REJECTED
            conv.collected = new_collected
            conv.status = "CLOSED"
            conv.last_intent = "AGE_REJECTED"
            await send_whatsapp(reply_to, _rejection_message(safe_name, job.title), db=db,
                                conversation_id=conv.id)
            try:
                await _conv_transition(db, conv, _MODE_CLOSED, actor_type="SYSTEM",
                                       reason="age_outside_range")
            except Exception as exc:
                logger.warning("Ownership close failed for conv %d: %s", conv.id, exc)
            await _trace(db, "REJECTED", f"candidate {candidate.id} age {age_after} outside {MIN_CANDIDATE_AGE}-{MAX_CANDIDATE_AGE}")
            await db.commit()
            return

        if str((new_collected or {}).get("location_comfort", "")).strip().lower() in ("no", "not comfortable"):
            entry.status = ShortlistStatus.REJECTED
            conv.collected = new_collected
            conv.status = "CLOSED"
            conv.last_intent = "LOCATION_REJECTED"
            await send_whatsapp(reply_to, _rejection_message(safe_name, job.title), db=db,
                                conversation_id=conv.id)
            try:
                await _conv_transition(db, conv, _MODE_CLOSED, actor_type="SYSTEM",
                                       reason="location_not_comfortable")
            except Exception as exc:
                logger.warning("Ownership close failed for conv %d: %s", conv.id, exc)
            await _trace(db, "REJECTED", f"candidate {candidate.id} not comfortable with location")
            await db.commit()
            return

        missing_after = required_detail_fields(new_collected)
        if action == "schedule" and (missing_after or not _has_resume_signal(body_text, conv.history)):
            action = "ask_info"
            auto_response = details_request_message(
                next_screening_field(new_collected, _has_resume_signal(body_text, conv.history))
            )

        # If we still only have a WhatsApp handle for this person, gently ask their
        # name once (during normal chat, not when sending slots / closing) and
        # remember we asked so we don't repeat it. Their reply is captured above.
        try:
            from app.utils.names import is_placeholder_name
            if (action not in ("close", "schedule") and auto_response
                    and (not name_trusted
                         or is_placeholder_name(candidate.name, candidate.phone or candidate.whatsapp))
                    and not (new_collected or {}).get("full_name")
                    and not (new_collected or {}).get("_asked_name")):
                auto_response = auto_response.rstrip() + "\n\nAlso, may I have your full name for our records?"
                if isinstance(new_collected, dict):
                    new_collected["_asked_name"] = True
        except Exception:
            pass

        # ── Act on the recruiter agent's decision ───────────────────────────
        # The agent screens first (asks CTC / notice / location) and only chooses
        # "schedule" once it has enough — so we never jump straight to slots.
        _reply_sent = None   # queue id/msg id when the outbound truly went out
        _last_out = _norm_outbound(_last_outbound_text(conv.history))
        _outbound_marker = "(sent interview slot options)" if action == "schedule" else (auto_response or "")
        if _outbound_marker and _norm_outbound(_outbound_marker) == _last_out:
            await _trace(db, "REPLY_SUPPRESSED",
                         f"candidate {candidate.id} duplicate outbound suppressed for action={action}")
            await db.commit()
            return

        if action == "close":
            entry.status = ShortlistStatus.NOT_INTERESTED
            # The goodbye accompanies the CLOSE transition itself, so it goes
            # out as a SYSTEM (workflow) message — the AI never speaks again
            # after leaving AI_OWNED, and an AI-origin row queued here would be
            # killed by its own transition at the gate.
            _reply_sent = await send_whatsapp(reply_to, auto_response, db=db,
                                              conversation_id=conv.id)
            try:
                await _conv_transition(db, conv, _MODE_CLOSED, actor_type="AI",
                                       reason="candidate_not_interested")
            except Exception as exc:
                logger.warning("Ownership close failed for conv %d: %s", conv.id, exc)

        elif action == "schedule":
            entry.status = ShortlistStatus.INTERVIEW_PENDING
            await db.flush()
            existing = await db.execute(
                select(Interview).where(
                    and_(
                        Interview.candidate_id == candidate.id,
                        Interview.job_id == entry.job_id,
                        Interview.status.in_([
                            InterviewStatus.PROPOSED,
                            InterviewStatus.AWAITING_CONFIRMATION,
                            InterviewStatus.CONFIRMED,
                            InterviewStatus.RESCHEDULED,
                            InterviewStatus.RESCHEDULE_REQUESTED,
                            InterviewStatus.RESCHEDULED_CONFIRMED,
                        ]),
                    )
                )
            )
            if existing.scalars().first():
                _reply_sent = await send_whatsapp(
                    reply_to,
                    f"{auto_response}\n\nI've already shared a few interview slots — "
                    f"please reply with *1*, *2*, or *3* to confirm your preferred time.",
                    db=db, origin="AI", conversation_id=conv.id,
                    conversation_version=_conv_version,
                )
            else:
                slots = generate_slots(days_ahead=3, num_slots=3)
                slot_lines = "\n".join(
                    f"  {i+1}. {s.strftime('%A %d %b, %I:%M %p IST')}"
                    for i, s in enumerate(slots)
                )
                # Superpower: if the candidate already told us when they're free,
                # acknowledge it instead of ignoring it and dumping generic slots.
                avail = (new_collected or {}).get("availability")
                avail_line = (f"You mentioned you're available *{avail}* — noted! "
                              f"If that still works, reply *YES*; or pick another time below.\n\n"
                              if avail else "")
                # WhatsApp reply document, Step 4: candidates should be told
                # they're shortlisted and asked if they're available for a
                # face-to-face interview before slots appear. We keep the
                # faster system-proposes-3-slots mechanic (rather than the
                # document's separate "share your preferred date, HR confirms"
                # round-trip) but fold the shortlisted framing into this same
                # first message rather than skipping it entirely.
                shortlisted_line = (
                    f"Your profile has been shortlisted for the *{job.title}* role! 🎉 "
                    f"Are you available for a face-to-face interview?\n\n"
                )
                _reply_sent = await send_whatsapp(
                    reply_to,
                    f"{auto_response}\n\n{shortlisted_line}{avail_line}Here are 3 slots for your "
                    f"face-to-face *{job.title}* interview:\n\n{slot_lines}\n\n"
                    f"Reply with *1*, *2*, or *3* to confirm your preferred slot.\n\n"
                    + schedule_block(designation=job.title),
                    db=db, origin="AI", conversation_id=conv.id,
                    conversation_version=_conv_version,
                )
                if _reply_sent:
                    try:
                        await propose_interview_slots(
                            candidate=candidate, job=job,
                            channel=OutreachChannel.WHATSAPP, db=db, slots=slots,
                        )
                    except Exception as exc:
                        logger.warning("Could not create interview record: %s", exc)
                else:
                    # Slots never reached the candidate (gate/validation blocked
                    # the send). Creating the PROPOSED interview anyway would
                    # strand them: cron_schedule skips anyone with an open
                    # proposal, so nobody would ever re-offer slots. Roll the
                    # status back so the next safe turn retries.
                    entry.status = ShortlistStatus.INTERESTED
                    await _trace(db, "SLOTS_BLOCKED",
                                 f"candidate {candidate.id} slot message blocked — status reverted to INTERESTED")

        else:  # ask_info / answer — screen or answer, but do NOT schedule yet
            already_escalated = (conv.status == "NEEDS_HUMAN")
            if needs_human and already_escalated:
                # Already handed to a human on a previous turn — stay silent so we
                # don't keep repeating the same message. Let Kirti take over.
                auto_response = ""
            else:
                # Only a genuinely positive intent marks INTERESTED. A salary/
                # schedule/info QUESTION is not interest — update_recruitment_status
                # already set QUERY_PENDING for those; don't overwrite it.
                if not needs_human and intent == "INTERESTED":
                    entry.status = ShortlistStatus.INTERESTED
                if needs_human:
                    # Handoff turn: the acknowledgement ("connecting you to our
                    # HR team") ships as a SYSTEM message because the SHARED_ASSIST
                    # transition below would kill an AI-origin row at the gate —
                    # this line IS the transition's outward face.
                    _reply_sent = await send_whatsapp(reply_to, auto_response, db=db,
                                                      conversation_id=conv.id)
                    try:
                        await _conv_transition(db, conv, _MODE_SHARED, actor_type="AI",
                                               reason=f"ai_requested_human ({intent})")
                    except Exception as exc:
                        logger.warning("SHARED_ASSIST transition failed for conv %d: %s",
                                       conv.id, exc)
                else:
                    _reply_sent = await send_whatsapp(reply_to, auto_response, db=db,
                                                      origin="AI", conversation_id=conv.id,
                                                      conversation_version=_conv_version)

        # ── Persist conversation memory ──────────────────────────────────────
        from datetime import datetime as _dt
        now_iso = _dt.utcnow().isoformat()
        # Only record an outbound turn that actually went out — a gate/validation
        # blocked send must not leave a phantom bubble in the recruiter's view.
        outbound_summary = ""
        if _reply_sent:
            outbound_summary = (
                "(sent interview slot options)" if action == "schedule" else (auto_response or "")
            )
        thread = list(conv.history or [])
        thread.append({"dir": "in", "text": body_text[:600], "ts": now_iso})
        if outbound_summary:
            thread.append({"dir": "out", "text": outbound_summary[:600], "ts": now_iso})
        conv.history = thread[-500:]   # keep a longer thread tail for chat history
        conv.collected = new_collected
        conv.last_intent = intent
        conv.needs_human = bool(needs_human)
        if action == "close":
            conv.status = "NOT_INTERESTED"
        elif action == "schedule":
            conv.status = "SCHEDULING"
        elif needs_human:
            conv.status = "NEEDS_HUMAN"
        else:
            conv.status = "ACTIVE"

        await db.commit()

        # ── Self-learning: persist what we learned about this candidate so it
        # carries across conversations (best-effort; never blocks the reply). ──
        try:
            from app.services.agent_memory import record_candidate_learning
            await record_candidate_learning(
                db, conv.candidate_id,
                collected=new_collected, intent=intent, last_message=body_text,
            )
            await db.commit()
        except Exception:
            pass


# ── Official Meta Cloud API webhook ───────────────────────────────────────────
# Meta calls GET once to verify, then POSTs message + status events.
# Configure in the Meta app: Webhooks → WhatsApp → callback URL
#   https://<public-url>/api/v1/webhook/meta   verify token = WA_CLOUD_VERIFY_TOKEN

@router.get("/meta")
async def meta_webhook_verify(request: Request):
    params = request.query_params
    if (params.get("hub.mode") == "subscribe"
            and params.get("hub.verify_token") == settings.wa_cloud_verify_token):
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse(params.get("hub.challenge", ""))
    raise HTTPException(status_code=403, detail="Verify token mismatch")


@router.post("/meta")
async def meta_webhook(request: Request, background_tasks: BackgroundTasks):
    """Meta Cloud API events: inbound candidate messages -> the same
    conversation pipeline the bridge uses; delivery/read statuses -> the same
    wa_queue receipt fields the tick UI reads. One pipeline, two transports."""
    try:
        payload = await request.json()
    except Exception:
        return {"status": "ignored"}

    from app.database import AsyncSessionLocal
    from datetime import datetime as _dt

    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})

            # delivery / read receipts -> wa_queue (feeds the chat ticks)
            for st in value.get("statuses", []):
                msg_id = str(st.get("id") or "")[:160]
                kind = st.get("status")
                if not msg_id or kind not in ("delivered", "read", "sent", "failed"):
                    continue
                try:
                    async with AsyncSessionLocal() as db:
                        from app.models.wa_queue import WAQueue
                        row = (await db.execute(
                            select(WAQueue).where(WAQueue.wa_msg_id == msg_id)
                        )).scalars().first()
                        if row:
                            if kind in ("delivered", "read") and row.delivered_at is None:
                                row.delivered_at = _dt.utcnow()
                            if kind == "read" and row.read_at is None:
                                row.read_at = _dt.utcnow()
                            if kind == "failed":
                                row.error = str((st.get("errors") or [{}])[0].get("title", "failed"))[:200]
                            await db.commit()
                except Exception as exc:
                    logger.warning("meta webhook status update failed: %s", exc)

            # inbound candidate messages -> existing conversation agent pipeline
            contacts = {c.get("wa_id"): (c.get("profile") or {}).get("name")
                        for c in value.get("contacts", [])}
            for msg in value.get("messages", []):
                if msg.get("type") != "text":
                    continue
                wa_id = msg.get("from", "")
                text = (msg.get("text") or {}).get("body", "").strip()
                if not wa_id or not text:
                    continue
                background_tasks.add_task(
                    _handle_inbound, f"{wa_id}@c.us", text, "cloud-api",
                    raw_jid=f"{wa_id}@c.us",
                    push_name=contacts.get(wa_id),
                    message_id=msg.get("id"),
                )
    return {"status": "processed"}


@router.post("/whatsapp")
async def whatsapp_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: str = Header(default=""),
):
    """Receives inbound WhatsApp messages forwarded by OpenClaw / WAHA.

    Returns 200 immediately; processing happens in a background task.
    """
    body = await request.body()

    if not _verify_signature(body, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        payload = json.loads(body)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    event = payload.get("event", "")
    if event not in ("message", "message.any"):
        return {"status": "ignored", "event": event}

    msg_payload = payload.get("payload", {})
    from_jid: str = msg_payload.get("from", "")
    body_text: str = msg_payload.get("body", "").strip()
    from_me: bool = msg_payload.get("fromMe", False)

    # Ignore our own outbound messages echoed back
    if from_me or not from_jid or not body_text:
        return {"status": "ignored"}

    # Skip group messages (group JIDs end with @g.us)
    if from_jid.endswith("@g.us"):
        return {"status": "ignored", "reason": "group message"}

    session = payload.get("session", settings.openclaw_session)
    # Pass message_id/raw_jid/push_name through — without them this path skipped
    # the message-id idempotency guard (WAHA redeliveries triggered double
    # auto-replies) and lost @lid reply routing.
    background_tasks.add_task(
        _handle_inbound, from_jid, body_text, session,
        raw_jid=msg_payload.get("raw_jid") or from_jid,
        push_name=msg_payload.get("pushName") or msg_payload.get("push_name"),
        message_id=msg_payload.get("id"),
    )

    return {"status": "queued"}
