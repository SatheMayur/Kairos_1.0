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
    required_detail_fields,
)
from app.services.scheduling import generate_slots, propose_interview_slots
from app.services.whatsapp_openclaw import is_negative, is_positive, send_whatsapp, _extract_phone
from app.utils.interview_format import schedule_block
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
    if "lpa" in s or "lakh" in s or "l" in s or num < 100:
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
    if "?" in body_text or any(w in t for w in query_words) or intent in ("SALARY_QUERY", "SCHEDULE_QUERY", "MORE_INFO"):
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
    if any(w in t for w in resume_words) or intent == "RESUME_RECEIVED":
        entry._change_reason = reason_prefix
        entry.status = ShortlistStatus.RESUME_RECEIVED
        return
        
    # 5. Interested / Resume Requested
    if intent == "INTERESTED" or any(w in t for w in ("yes", "interested", "haan", "sure", "ok", "yep", "join", "apply")):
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
        "Thank you for your time.\n\n"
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

        target_job = jobs[0] if jobs else None
        if target_job:
            db.add(ShortlistEntry(
                job_id=target_job.id,
                candidate_id=cand.id,
                score=0,
                status=ShortlistStatus.PENDING,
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
                collected={},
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

Return ONLY JSON: {{"is_jobseeker": true|false, "name": "<their name or empty>", "role": "<the one open role from the list that best matches their interest, or empty>", "reply": "<reply or empty>"}}"""

    r = await llm_json(prompt, max_tokens=400)
    if not r or not r.get("is_jobseeker") or not r.get("reply"):
        await _trace(db, "NO_CANDIDATE", f"phone {phone_10}: not a job inquiry — left for human review")
        return

    from app.models.candidate import Candidate, CandidateSource
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.models.conversation import Conversation

    # Route the lead to the role they actually want (not just the first open job).
    target_job = jobs[0]
    want = (r.get("role") or body_text or "").lower()
    if want:
        best = None
        for j in jobs:
            t = (j.title or "").lower()
            if t and (t in want or want in t or (set(t.split()) & set(want.split()))):
                best = j
                break
        if best:
            target_job = best

    from app.utils.names import clean_name, is_placeholder_name
    ai_name = (r.get("name") or "").strip()
    if ai_name and not is_placeholder_name(ai_name):
        name = (" ".join(w.capitalize() for w in clean_name(ai_name).split()) or ai_name)[:120]
    else:
        name = (clean_name(push_name) or "WhatsApp Lead")[:120]
    cand = Candidate(name=name, phone=phone_10, whatsapp=phone_10, source=CandidateSource.MANUAL)
    db.add(cand)
    await db.flush()

    # Put the new lead into the pipeline so the recruiter sees them — attached to
    # the role they're actually interested in (matched above), not just the first.
    if jobs:
        db.add(ShortlistEntry(job_id=target_job.id, candidate_id=cand.id, score=0,
                              status=ShortlistStatus.PENDING))
        db.add(Conversation(
            candidate_id=cand.id, job_id=target_job.id, collected={}, status="ACTIVE",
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
        try:
            from app.utils.names import clean_name, is_placeholder_name, extract_name_from_text
            stated = extract_name_from_text(body_text)
            current_name = clean_name(candidate.name)
            current_words = current_name.split()
            if stated and (
                is_placeholder_name(candidate.name, candidate.phone or candidate.whatsapp)
                or len(current_words) <= 1
                or current_name.lower() in stated.lower()
            ):
                candidate.name = stated[:120]
                await db.commit()
                await _trace(db, "NAME_CAPTURED", f"candidate {candidate.id} -> '{stated}'")
        except Exception:
            pass

        # Prefer an active entry, but fall back to the most recent entry of ANY
        # status so a genuine reply is never silently dropped on a technicality.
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
        entry = sl_res.scalars().first()
        if not entry:
            any_res = await db.execute(
                select(ShortlistEntry)
                .where(ShortlistEntry.candidate_id == candidate.id)
                .order_by(ShortlistEntry.created_at.desc())
            )
            entry = any_res.scalars().first()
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

        collected_now = dict(conv.collected or {})
        collected_now.update(_extract_fields(body_text))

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
            await send_whatsapp(reply_to, _rejection_message(candidate.name, job.title), db=db)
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
            await send_whatsapp(reply_to, _rejection_message(candidate.name, job.title), db=db)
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
        if re.search(r"\b[123]\b", body_text.strip()) and not is_positive(body_text):
            missing_for_schedule = required_detail_fields(collected_now)
            if missing_for_schedule:
                conv.collected = collected_now
                conv.status = "ACTIVE"
                await send_whatsapp(reply_to, details_request_message(), db=db)
                await _trace(db, "DETAILS_REQUIRED", f"candidate {candidate.id} tried slot before details")
                await db.commit()
                return

            slot_match = re.search(r"\b([123])\b", body_text)
            slot_choice = int(slot_match.group(1)) - 1 if slot_match else 0
            interview_res = await db.execute(
                select(Interview).where(
                    and_(
                        Interview.candidate_id == candidate.id,
                        Interview.job_id == entry.job_id,
                        Interview.status == InterviewStatus.PROPOSED,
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
                        try:
                            interview.scheduled_at = datetime.fromisoformat(raw_slot)
                        except ValueError:
                            clean = raw_slot.replace(" IST", "")
                            interview.scheduled_at = datetime.strptime(clean, "%A, %d %B %Y %I:%M %p")
                        interview.status = InterviewStatus.CONFIRMED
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
                            db=db,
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

        classification = await converse(
            candidate=candidate,
            job=job,
            history=conv.history or [],
            collected=conv.collected or {},
            new_text=body_text,
            salary_info=salary_info,
        )

        intent = classification.get("intent", "GENERAL")
        action = classification.get("action", "answer")
        auto_response = classification.get("reply", "")
        needs_human = classification.get("needs_human", False)
        new_collected = classification.get("collected", conv.collected or {})
        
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
            if designation and designation.strip():
                candidate.current_role = designation[:120]
                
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
            await send_whatsapp(reply_to, _rejection_message(candidate.name, job.title), db=db)
            await _trace(db, "REJECTED", f"candidate {candidate.id} age {age_after} outside {MIN_CANDIDATE_AGE}-{MAX_CANDIDATE_AGE}")
            await db.commit()
            return

        if str((new_collected or {}).get("location_comfort", "")).strip().lower() in ("no", "not comfortable"):
            entry.status = ShortlistStatus.REJECTED
            conv.collected = new_collected
            conv.status = "CLOSED"
            conv.last_intent = "LOCATION_REJECTED"
            await send_whatsapp(reply_to, _rejection_message(candidate.name, job.title), db=db)
            await _trace(db, "REJECTED", f"candidate {candidate.id} not comfortable with location")
            await db.commit()
            return

        missing_after = required_detail_fields(new_collected)
        if action == "schedule" and missing_after:
            action = "ask_info"
            auto_response = details_request_message()

        # If we still only have a WhatsApp handle for this person, gently ask their
        # name once (during normal chat, not when sending slots / closing) and
        # remember we asked so we don't repeat it. Their reply is captured above.
        try:
            from app.utils.names import is_placeholder_name
            if (action not in ("close", "schedule") and auto_response
                    and is_placeholder_name(candidate.name, candidate.phone or candidate.whatsapp)
                    and not (new_collected or {}).get("_asked_name")):
                auto_response = auto_response.rstrip() + "\n\nAlso, may I have your full name for our records?"
                if isinstance(new_collected, dict):
                    new_collected["_asked_name"] = True
        except Exception:
            pass

        # ── Act on the recruiter agent's decision ───────────────────────────
        # The agent screens first (asks CTC / notice / location) and only chooses
        # "schedule" once it has enough — so we never jump straight to slots.
        if action == "close":
            entry.status = ShortlistStatus.NOT_INTERESTED
            await send_whatsapp(reply_to, auto_response, db=db)

        elif action == "schedule":
            entry.status = ShortlistStatus.INTERVIEW_PENDING
            await db.flush()
            existing = await db.execute(
                select(Interview).where(
                    and_(
                        Interview.candidate_id == candidate.id,
                        Interview.job_id == entry.job_id,
                        Interview.status.in_([InterviewStatus.PROPOSED, InterviewStatus.CONFIRMED]),
                    )
                )
            )
            if existing.scalars().first():
                await send_whatsapp(
                    reply_to,
                    f"{auto_response}\n\nI've already shared a few interview slots — "
                    f"please reply with *1*, *2*, or *3* to confirm your preferred time.",
                    db=db,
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
                await send_whatsapp(
                    reply_to,
                    f"{auto_response}\n\n{avail_line}Here are 3 slots for your face-to-face "
                    f"*{job.title}* interview:\n\n{slot_lines}\n\n"
                    f"Reply with *1*, *2*, or *3* to confirm your preferred slot.\n\n"
                    + schedule_block(designation=job.title),
                    db=db,
                )
                try:
                    await propose_interview_slots(
                        candidate=candidate, job=job,
                        channel=OutreachChannel.WHATSAPP, db=db, slots=slots,
                    )
                except Exception as exc:
                    logger.warning("Could not create interview record: %s", exc)

        else:  # ask_info / answer — screen or answer, but do NOT schedule yet
            already_escalated = (conv.status == "NEEDS_HUMAN")
            if needs_human and already_escalated:
                # Already handed to a human on a previous turn — stay silent so we
                # don't keep repeating the same message. Let Kirti take over.
                auto_response = ""
            else:
                if not needs_human and intent in ("INTERESTED", "SCHEDULE_QUERY", "SALARY_QUERY", "MORE_INFO"):
                    entry.status = ShortlistStatus.INTERESTED
                await send_whatsapp(reply_to, auto_response, db=db)

        # ── Persist conversation memory ──────────────────────────────────────
        from datetime import datetime as _dt
        now_iso = _dt.utcnow().isoformat()
        outbound_summary = (
            "(sent interview slot options)" if action == "schedule" else (auto_response or "")
        )
        thread = list(conv.history or [])
        thread.append({"dir": "in", "text": body_text[:600], "ts": now_iso})
        if outbound_summary:
            thread.append({"dir": "out", "text": outbound_summary[:600], "ts": now_iso})
        conv.history = thread[-20:]   # keep the last 20 turns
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
    background_tasks.add_task(_handle_inbound, from_jid, body_text, session)

    return {"status": "queued"}
