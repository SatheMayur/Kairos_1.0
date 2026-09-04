"""THE one outreach service — Email, WhatsApp, SMS, Call (placeholder).

All channels route through send_outreach().  Channel implementations are
self-contained; adding a new provider means adding a new _send_* function.
"""
import asyncio
import random
import re
from datetime import datetime
from typing import Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.outreach import OutreachLog, OutreachChannel, OutreachStatus, OutreachType
from app.models.candidate import Candidate
from app.models.job import Job
from app.config import get_settings
from app.utils.interview_format import schedule_block
from app.utils.logging import get_logger
from app.utils.retry import with_retry

logger = get_logger(__name__)
settings = get_settings()


def _clean_job_description(text: str | None) -> str:
    """Remove placeholder JD headings before embedding text in WhatsApp."""
    raw = (text or "").strip()
    if not raw:
        return ""
    lines = [ln.rstrip() for ln in raw.splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    while lines and re.fullmatch(r"(job description|jd|description)\s*:?", lines[0].strip(), re.I):
        lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
    return "\n".join(lines).strip()


def _contact_name() -> str:
    """Return a neutral recruiter label even if a stale override is loaded."""
    name = (settings.hr_contact_name or "").strip()
    if not name or "kirti" in name.lower():
        return "HR Team"
    return name


def _confirmation_base_url() -> str:
    return settings.public_app_base_url

# ── Message templates ──────────────────────────────────────────────────────────

def _render_initial_contact(candidate: Candidate, job: Job, channel: Optional[OutreachChannel] = None) -> tuple[str, str]:
    subject = f"Exciting Opportunity: {job.title} at {job.company or 'our company'}"
    
    is_sourced = getattr(candidate, "source", None) in (
        "NAUKRI", "LINKEDIN", "INDEED", "APNA", "WORKINDIA", "FOUNDIT"
    )
    source_val = getattr(candidate.source, "value", str(candidate.source)) if hasattr(candidate, "source") else ""
    source_label = {
        "NAUKRI": "Naukri.com",
        "LINKEDIN": "LinkedIn",
        "INDEED": "Indeed",
        "APNA": "Apna",
        "WORKINDIA": "WorkIndia",
        "FOUNDIT": "Foundit",
    }.get(source_val.upper(), "job portal")

    if channel == OutreachChannel.WHATSAPP:
        jd = _clean_job_description(job.raw_jd or job.description or "")
        if not jd:
            jd = (
                f"Opening: {job.title}\n"
                f"Location: {job.location or 'Ichchhapor, Surat'}\n"
                f"Experience: {job.experience_min or ''}-{job.experience_max or ''} years"
            )
        body = f"""Hello {candidate.name},

Greetings!

{_contact_name()} here from K. Girdharlal International Pvt. Ltd.

We are currently hiring for the position of {job.title}.

If you are looking for a better opportunity, kindly share your updated resume.

Thank you.
Please find the job description below:
{jd}"""
        return "", body

    jd = _clean_job_description(job.raw_jd or job.description or "")
    if not jd:
        jd = (
            f"Opening: {job.title}\n"
            f"Location: {job.location or 'Ichchhapor, Surat'}\n"
            f"Experience: {job.experience_min or ''}-{job.experience_max or ''} years"
        )

    if is_sourced:
        link_base = _confirmation_base_url()
        link_note = (
            f"\n\nConfirm/interview link: {link_base}/api/v1/interviews/confirm/{confirmation_token}"
            if False else ""
        )
        body = f"""Hi {candidate.name},

Greetings!

{_contact_name()} here from K. Girdharlal International Pvt. Ltd.

I came across your profile on {source_label} and was impressed by your background. We are currently hiring for the position of {job.title}.

If you are open to discussing this opportunity, please let us know your availability for a quick call or share your updated resume.

Thank you.
Please find the job description below:
{jd}
"""
    else:
        body = f"""Hi {candidate.name},

Greetings!

{_contact_name()} here from K. Girdharlal International Pvt. Ltd.

We are currently hiring for the position of {job.title}.

If you are looking for a better opportunity, kindly share your updated resume.

Thank you.
Please find the job description below:
{jd}
"""
    return subject, body


def _render_slot_proposal(candidate: Candidate, job: Job, slots: list[str], token: str) -> tuple[str, str]:
    slot_lines = "\n".join(f"  • {s}" for s in slots)
    public_base = settings.public_app_base_url
    subject = f"Interview Slots — {job.title}"
    if public_base:
        confirm_line = f"Confirm your preferred slot here:\n{public_base}/api/v1/interviews/confirm/{token}\n\n"
    else:
        confirm_line = "Reply with *1*, *2*, or *3* to confirm your preferred slot.\n\n"
    body = f"""Hi {candidate.name},

Great news! We'd love to invite you for a face-to-face interview for the {job.title} role.

Please pick a slot that works for you:
{slot_lines}

{confirm_line}Once you confirm, your interview details will be:

{schedule_block(designation=job.title)}
"""
    return subject, body


def _render_reminder(candidate: Candidate, job: Job, scheduled_at: datetime, location: Optional[str]) -> tuple[str, str]:
    subject = f"Interview Reminder — {job.title} tomorrow"
    body = f"""Hi {candidate.name},

This is a friendly reminder about your face-to-face interview tomorrow.

{schedule_block(designation=job.title, scheduled_at=scheduled_at)}

If you need to reschedule, just reply to this message.
"""
    return subject, body


# ── Channel implementations ────────────────────────────────────────────────────

@with_retry(max_attempts=3, wait_min=1.0, wait_max=8.0, exceptions=(Exception,))
async def _send_email(to: str, subject: str, body: str, candidate_name: str = "", role: str = "") -> str:
    """Send email: Google Sheets Email Queue (primary) → SMTP (fallback)."""
    # Test runs must never reach a real mailbox — .env carries live SMTP
    # credentials, so without this a pytest pass can send actual email.
    import os
    if os.getenv("PYTEST_CURRENT_TEST"):
        logger.warning("MOCK email (pytest) to %s | %s", to, subject[:60])
        return f"mock-email-{hash(to)}"

    # Primary: write to Sheets Email Queue (Apps Script sends within 5 min)
    if settings.use_sheets_email_queue:
        from app.services.email_queue_sheets import queue_email
        queued = await queue_email(
            to=to, subject=subject, body=body,
            candidate_name=candidate_name, role=role,
        )
        if queued:
            return f"queue-{hash(to + subject)}"

    # If no SMTP password configured, mock immediately (avoids hanging TCP connection)
    if not settings.smtp_password:
        logger.warning("MOCK email (dev) to %s | %s", to, subject[:60])
        return f"mock-email-{hash(to)}"

    # Fallback: direct SMTP
    try:
        import aiosmtplib
        from email.message import EmailMessage
        msg = EmailMessage()
        msg["From"] = f"{settings.email_from_name} <{settings.email_from_address}>"
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        await aiosmtplib.send(
            msg,
            hostname=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_user,
            password=settings.smtp_password,
            start_tls=True,
            timeout=10,
        )
        logger.info("Email sent (SMTP) to %s subject=%r", to, subject)
        return f"email-{hash(to + subject)}"
    except Exception as exc:
        if settings.app_env == "development":
            logger.warning("MOCK email to %s | %s | %s", to, subject, str(exc)[:80])
            return f"mock-email-{hash(to)}"
        raise


@with_retry(max_attempts=2, exceptions=(Exception,))
async def _send_whatsapp(to: str, body: str, db=None, *, job_id: int | None = None, candidate_id: int | None = None) -> str:
    """Send WhatsApp through the ONE unified sender (whatsapp_openclaw.send_whatsapp):
    DB queue (the Baileys bridge polls it) → direct WAHA. Passing the db session is
    what lets outreach actually queue to the bridge instead of silently mocking."""
    from app.services.whatsapp_openclaw import send_whatsapp as _wa_send
    msg_id = await _wa_send(to, body, db=db, job_id=job_id, candidate_id=candidate_id)
    if msg_id:
        return msg_id
    if settings.app_env == "development":
        logger.warning("MOCK WhatsApp to %s: %s", to, body[:60])
        return f"mock-wa-{hash(to)}"
    raise RuntimeError("WhatsApp not sent — bridge offline and WAHA not configured")


@with_retry(max_attempts=2, exceptions=(Exception,))
async def _send_sms(to: str, body: str) -> str:
    """Send via Twilio SMS."""
    if settings.app_env == "development" or not settings.twilio_account_sid:
        logger.warning("MOCK SMS to %s: %s", to, body[:60])
        return f"mock-sms-{hash(to)}"
    import httpx
    url = f"https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_account_sid}/Messages.json"
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            url,
            data={"From": settings.twilio_sms_from, "To": to, "Body": body},
            auth=(settings.twilio_account_sid, settings.twilio_auth_token),
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json().get("sid", "unknown")


async def _send_call(to: str, body: str) -> str:
    """Call workflow placeholder — logs intent, returns placeholder ID."""
    logger.info("CALL QUEUED for %s — script: %s", to, body[:80])
    return f"call-placeholder-{hash(to)}"


async def _send_platform_message(profile_url: str, body: str) -> str:
    """Log a message intended for a closed platform (CAD Crowd, LinkedIn, etc).

    No API access to these platforms, so the message is stored for the
    recruiter to send manually through the platform's interface.
    """
    logger.info("PLATFORM_MESSAGE logged for %s — send manually: %s", profile_url, body[:80])
    return f"platform-{hash(profile_url)}"


# ── Public API ─────────────────────────────────────────────────────────────────

async def send_outreach(
    *,
    candidate: Candidate,
    job: Job,
    channel: OutreachChannel,
    outreach_type: OutreachType,
    db: AsyncSession,
    subject: Optional[str] = None,
    body: Optional[str] = None,
    slots: Optional[list[str]] = None,
    confirmation_token: Optional[str] = None,
    scheduled_at: Optional[datetime] = None,
    location: Optional[str] = None,
    attempt_number: Optional[int] = None,
    idempotency_key: Optional[str] = None,
) -> OutreachLog:
    """Send a single outreach message on the given channel and log it.

    Callers pass body/subject directly or let the service render them
    from outreach_type.

    idempotency_key (automated cadence sends): if a log row already carries this
    key, that row is returned and NOTHING is sent — a scheduler double-run,
    worker retry, or restart can never message the candidate twice. The unique
    index on the column also catches two workers racing past the pre-check.
    """
    if idempotency_key:
        existing = (await db.execute(
            select(OutreachLog).where(OutreachLog.idempotency_key == idempotency_key)
        )).scalar_one_or_none()
        if existing is not None:
            logger.info("Outreach skipped — idempotency key already used: %s (log %d)",
                        idempotency_key, existing.id)
            return existing

    # The initial approach is attempt #1 of the cadence unless the caller says otherwise.
    if attempt_number is None and outreach_type == OutreachType.INITIAL_CONTACT:
        attempt_number = 1
    # Hard gate — every channel routes through here. Mock/demo records
    # (source_ref 'mock-…', reserved example.com addresses) must never be
    # contacted: their emails only bounce and their phone numbers are random
    # digits that may belong to real strangers.
    from app.services.data_quality import is_synthetic_candidate
    if is_synthetic_candidate(candidate):
        logger.warning(
            "Outreach BLOCKED for synthetic/mock candidate %d (%s, %s) — not a real contact",
            candidate.id, candidate.name, candidate.email or candidate.phone,
        )
        log = OutreachLog(
            candidate_id=candidate.id, job_id=job.id, channel=channel,
            outreach_type=outreach_type, status=OutreachStatus.FAILED,
            message="(not sent)",
            error_detail="BLOCKED: mock/demo candidate — no real contact details",
        )
        db.add(log)
        await db.flush()
        return log

    # Auto-render message if not provided
    if body is None:
        # Try AI-personalized message for initial contact
        if outreach_type == OutreachType.INITIAL_CONTACT:
            from app.services.ai_scoring import ai_generate_outreach
            try:
                ch_name = channel.value if hasattr(channel, 'value') else str(channel)
                ai_subject, ai_body = await ai_generate_outreach(candidate, job, channel=ch_name)
                if ai_subject and ai_body:
                    subject, body = ai_subject, ai_body
            except Exception as exc:
                logger.info(
                    "AI personalization failed for candidate %d (%s), using template: %s",
                    candidate.id, candidate.name, exc,
                )
        # Template fallback
        if body is None:
            if outreach_type == OutreachType.INITIAL_CONTACT:
                subject, body = _render_initial_contact(candidate, job, channel)
            elif outreach_type == OutreachType.SLOT_PROPOSAL and slots and confirmation_token:
                subject, body = _render_slot_proposal(candidate, job, slots, confirmation_token)
            elif outreach_type == OutreachType.REMINDER and scheduled_at:
                subject, body = _render_reminder(candidate, job, scheduled_at, location)
            else:
                body = body or "Please reply to confirm your interest."
                subject = subject or f"Regarding {job.title}"

    log = OutreachLog(
        candidate_id=candidate.id,
        job_id=job.id,
        channel=channel,
        outreach_type=outreach_type,
        subject=subject,
        message=body,
        status=OutreachStatus.PENDING,
        attempt_number=attempt_number,
        idempotency_key=idempotency_key,
    )
    db.add(log)
    await db.flush()

    try:
        effective_channel, recipient = _resolve_channel(candidate, channel)

        # Update log with the actual channel used (may differ from requested)
        log.channel = effective_channel

        if effective_channel == OutreachChannel.UNREACHABLE:
            from app.utils.phone import normalize_indian_mobile
            missing = []
            if not candidate.email:
                missing.append("no email")
            if not normalize_indian_mobile(candidate.whatsapp or candidate.phone or ""):
                missing.append(f"no valid phone (raw={candidate.phone or candidate.whatsapp!r})")
            if not candidate.source_ref:
                missing.append("no platform profile")
            reason_str = "; ".join(missing) or "unknown"
            log.status = OutreachStatus.FAILED
            log.error_detail = f"UNREACHABLE: {reason_str}"
            # A failed send never counts as an attempt — release the key so the
            # cadence may retry this attempt later.
            log.idempotency_key = None
            logger.warning(
                "Outreach UNREACHABLE: candidate=%d (%s) job=%d — %s",
                candidate.id, candidate.name, log.job_id, reason_str,
            )
            return log

        if effective_channel == OutreachChannel.PLATFORM_MESSAGE:
            msg_id = await _send_platform_message(recipient, body)
        elif effective_channel == OutreachChannel.EMAIL:
            msg_id = await _send_email(
                recipient, subject or "", body,
                candidate_name=candidate.name,
                role=candidate.current_role or "",
            )
        elif effective_channel == OutreachChannel.WHATSAPP:
            msg_id = await _send_whatsapp(recipient, body, db=db, job_id=job.id, candidate_id=candidate.id)
        elif effective_channel == OutreachChannel.SMS:
            msg_id = await _send_sms(recipient, body)
        else:
            msg_id = await _send_call(recipient, body)

        log.status = OutreachStatus.SENT
        log.sent_at = datetime.utcnow()
        log.provider_message_id = msg_id
        if outreach_type == OutreachType.INITIAL_CONTACT and effective_channel in (
            OutreachChannel.WHATSAPP, OutreachChannel.EMAIL, OutreachChannel.SMS
        ):
            try:
                from app.services.resume_capture import capture_candidate_resume_for_bank

                log._resume_capture = await capture_candidate_resume_for_bank(
                    db, candidate, reason="INITIAL_CONTACT"
                )
            except Exception as exc:
                logger.warning(
                    "Resume capture after outreach failed for candidate %d: %s",
                    candidate.id, exc,
                )
        logger.info(
            "Outreach sent: log_id=%d channel=%s candidate=%d",
            log.id, effective_channel, candidate.id,
        )

    except Exception as exc:
        log.status = OutreachStatus.FAILED
        log.error_detail = str(exc)[:500]
        # Failed sends don't count as attempts — free the slot for a retry.
        log.idempotency_key = None
        logger.error("Outreach failed: log_id=%d error=%s", log.id, exc)

    return log


def _resolve_channel(
    candidate: Candidate, requested: OutreachChannel
) -> tuple[OutreachChannel, str]:
    """Return (channel, recipient) choosing the best available contact method.

    Priority: requested channel → email → phone (WhatsApp/SMS) → platform profile → unreachable

    A phone is only usable for WhatsApp/SMS/Call when it normalizes to a valid
    Indian mobile — junk numbers ("NA", landlines, <10 digits) are treated as
    NO phone, so the candidate falls back to email/platform or is reported
    UNREACHABLE (surfaced in candidate data-quality checks) rather than messaged with garbage.
    """
    from app.utils.phone import normalize_indian_mobile

    raw_mobile = candidate.whatsapp or candidate.phone
    valid_mobile = normalize_indian_mobile(raw_mobile)

    # Try the explicitly requested channel first
    if requested == OutreachChannel.EMAIL and candidate.email:
        return OutreachChannel.EMAIL, candidate.email
    if requested == OutreachChannel.WHATSAPP and valid_mobile:
        return OutreachChannel.WHATSAPP, valid_mobile
    if requested in (OutreachChannel.SMS, OutreachChannel.CALL) and valid_mobile:
        return requested, valid_mobile
    if requested == OutreachChannel.PLATFORM_MESSAGE and candidate.source_ref:
        return OutreachChannel.PLATFORM_MESSAGE, candidate.source_ref

    # Auto-fallback chain
    if candidate.email:
        return OutreachChannel.EMAIL, candidate.email
    if valid_mobile:
        return OutreachChannel.WHATSAPP, valid_mobile
    if candidate.source_ref:
        return OutreachChannel.PLATFORM_MESSAGE, candidate.source_ref

    return OutreachChannel.UNREACHABLE, ""


async def send_bulk_outreach(
    *,
    candidates: list[Candidate],
    job: Job,
    channel: OutreachChannel,
    outreach_type: OutreachType,
    db: AsyncSession,
    delay_seconds: float = 0.0,        # ignored — use delay_min/delay_max instead
    max_per_minute: int = 600,
    delay_min: float | None = None,    # minimum pause between messages (seconds)
    delay_max: float | None = None,    # maximum pause — actual wait is random in [min, max]
) -> list[OutreachLog]:
    """Send outreach to many candidates with a human-like random delay between messages.

    Defaults to settings.outreach_delay_min / outreach_delay_max (3–12 s) so sends
    never look like an automated blast.  Pass delay_min=0 / delay_max=0 only for
    email queue paths where the queue itself paces delivery.
    """
    settings = get_settings()
    lo = delay_min if delay_min is not None else settings.outreach_delay_min
    hi = delay_max if delay_max is not None else settings.outreach_delay_max
    # Guard: hi must be >= lo
    hi = max(hi, lo)

    logs: list[OutreachLog] = []
    for i, candidate in enumerate(candidates):
        log = await send_outreach(
            candidate=candidate,
            job=job,
            channel=channel,
            outreach_type=outreach_type,
            db=db,
        )
        logs.append(log)
        if i < len(candidates) - 1 and hi > 0:
            wait = round(random.uniform(lo, hi), 2)
            logger.info(
                "Outreach delay: %.1fs before next message (%d/%d)",
                wait, i + 1, len(candidates),
            )
            await asyncio.sleep(wait)
    return logs


async def queue_email_direct(
    *,
    to: str,
    subject: str,
    body: str,
    candidate_name: str = "",
    role: str = "",
    priority: str = "NORMAL",
) -> bool:
    """Queue an email without a DB session — for use from cron handlers or admin scripts.

    Tries Sheets queue first (Apps Script picks up within 5 min), then falls
    back to direct SMTP if Sheets is unavailable or not configured.
    Returns True on success (either path), False only if both fail.
    """
    # Path 1: Sheets queue → Apps Script sends within 5 minutes
    if settings.use_sheets_email_queue:
        from app.services.email_queue_sheets import queue_email
        ok = await queue_email(
            to=to, subject=subject, body=body,
            candidate_name=candidate_name, role=role, priority=priority,
        )
        if ok:
            return True
        logger.warning("queue_email_direct: Sheets queue failed, trying SMTP fallback")

    # Path 2: Direct SMTP send
    if settings.smtp_password:
        try:
            await _send_email(to, subject, body, candidate_name=candidate_name, role=role)
            logger.info("queue_email_direct: sent via SMTP to %s", to)
            return True
        except Exception as exc:
            logger.error("queue_email_direct: SMTP failed: %s", exc)
            return False

    logger.error(
        "queue_email_direct: no delivery method configured. "
        "Set APPS_SCRIPT_WEB_APP_URL (preferred) or SMTP_PASSWORD in Vercel env vars."
    )
    return False
