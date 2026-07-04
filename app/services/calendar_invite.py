"""Auto-add confirmed FACE-TO-FACE interviews to Google Calendar.

No Google API credentials needed: an RFC-5545 ICS invite (METHOD:REQUEST) is
emailed to the recruiter over the already-configured SMTP, and Gmail adds it to
Google Calendar automatically. The UID is stable per interview, so re-sending
(reconfirm/reschedule) UPDATES the existing event instead of duplicating it.

Policy (Kirti): the calendar shows face-to-face interviews ONLY — screening
calls must never become calendar events. The guard here is
is_face_to_face_interview(), the same filter every calendar surface uses.
"""
from datetime import datetime, timedelta

from app.config import get_settings
from app.services.interview_calendar import is_face_to_face_interview
from app.utils.logging import get_logger

logger = get_logger(__name__)


def _ics_dt(dt: datetime) -> str:
    return dt.strftime("%Y%m%dT%H%M%SZ")


def _esc(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def build_interview_ics(interview, candidate, job, *, organizer_email: str) -> str:
    """RFC-5545 VCALENDAR for a confirmed face-to-face interview (UTC times)."""
    start = interview.scheduled_at
    end = start + timedelta(minutes=interview.duration_minutes or 30)
    round_label = (interview.round.value if interview.round else "FACE_TO_FACE").replace("_", " ").title()
    summary = f"Face-to-Face Interview — {candidate.name} | {job.title}"
    desc = "\n".join(filter(None, [
        f"Candidate: {candidate.name}",
        f"Role: {job.title}",
        f"Round: {round_label}",
        f"Phone: {candidate.phone or candidate.whatsapp or '-'}",
        f"Email: {candidate.email or '-'}",
        f"Interviewer: {interview.interviewer_name or 'Kirti Chand'}",
        "",
        "Created by Kairos (auto — interview confirmed).",
    ]))
    location = interview.location or get_settings().office_address
    return "\r\n".join([
        "BEGIN:VCALENDAR",
        "PRODID:-//Kairos//K. Girdharlal HR//EN",
        "VERSION:2.0",
        "METHOD:REQUEST",
        "BEGIN:VEVENT",
        f"UID:kairos-interview-{interview.id}@kgirdharlal.com",
        f"DTSTAMP:{_ics_dt(datetime.utcnow())}",
        f"DTSTART:{_ics_dt(start)}",
        f"DTEND:{_ics_dt(end)}",
        # epoch as SEQUENCE: every re-send outranks the previous version
        f"SEQUENCE:{int(datetime.utcnow().timestamp())}",
        f"SUMMARY:{_esc(summary)}",
        f"DESCRIPTION:{_esc(desc)}",
        f"LOCATION:{_esc(location)}",
        f"ORGANIZER;CN=Kairos HR:mailto:{organizer_email}",
        f"ATTENDEE;CN=Kirti Chand;PARTSTAT=ACCEPTED;RSVP=FALSE:mailto:{get_settings().digest_recipient_email or get_settings().email_from_address}",
        "STATUS:CONFIRMED",
        "BEGIN:VALARM",
        "TRIGGER:-PT30M",
        "ACTION:DISPLAY",
        f"DESCRIPTION:{_esc(summary)}",
        "END:VALARM",
        "END:VEVENT",
        "END:VCALENDAR",
    ])


async def _resolve_web_app_url(db=None) -> str:
    """Apps Script /exec URL — the UI-saved setting wins, .env is the fallback.
    (The System page saves it via set_setting so Kirti never edits files.)"""
    if db is not None:
        try:
            from app.services.app_settings import get_setting
            saved = await get_setting(db, "apps_script_web_app_url")
            if saved:
                return saved
        except Exception:
            pass
    return get_settings().apps_script_web_app_url


async def _post_event(url: str, payload: dict) -> tuple[bool, str]:
    """POST one event payload to the Apps Script web app. Returns (ok, detail)."""
    try:
        import httpx
        async with httpx.AsyncClient(follow_redirects=True, timeout=20) as client:
            r = await client.post(url, json=payload)
            body = r.text[:300]
            try:
                ok = r.status_code == 200 and r.json().get("ok") is True
            except Exception:
                ok = False
            return ok, body
    except Exception as exc:
        return False, str(exc)[:300]


async def send_test_calendar_event(db=None) -> dict:
    """Create/refresh a visible 'connected' test event on Kirti's calendar.
    Stable uid — re-testing updates the same event, never duplicates."""
    url = await _resolve_web_app_url(db)
    if not url:
        return {"ok": False, "error": "Apps Script URL is not saved yet."}
    start = (datetime.utcnow() + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
    settings = get_settings()
    ok, detail = await _post_event(url, {
        "secret": settings.apps_script_webhook_secret,
        "action": "interview_event",
        "uid": "kairos-connection-test",
        "summary": "✅ Kairos ↔ Google Calendar connected",
        "description": "Kairos calendar automation test event. Safe to delete — "
                       "confirmed face-to-face interviews will now appear here automatically.",
        "location": settings.office_address,
        "start_iso": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_iso": (start + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    return {"ok": ok, "detail": detail}


async def _create_via_apps_script(interview, candidate, job, db=None) -> bool:
    """PRIMARY path: POST the event to the KairosCalendar Apps Script web app
    (apps_script/KairosCalendar.gs), which runs as Kirti and writes straight to
    her Google Calendar. Reliable — Gmail ignores self-sent ICS invites, so the
    email path below is only a fallback."""
    settings = get_settings()
    url = await _resolve_web_app_url(db)
    if not url:
        return False
    start = interview.scheduled_at
    end = start + timedelta(minutes=interview.duration_minutes or 30)
    round_label = (interview.round.value if interview.round else "FACE_TO_FACE").replace("_", " ").title()
    payload = {
        "secret": settings.apps_script_webhook_secret,
        "action": "interview_event",
        "uid": f"kairos-interview-{interview.id}",
        "summary": f"Face-to-Face Interview — {candidate.name} | {job.title}",
        "description": "\n".join(filter(None, [
            f"Candidate: {candidate.name}",
            f"Role: {job.title}",
            f"Round: {round_label}",
            f"Phone: {candidate.phone or candidate.whatsapp or '-'}",
            f"Email: {candidate.email or '-'}",
            f"Interviewer: {interview.interviewer_name or 'Kirti Chand'}",
            "",
            "Created by Kairos (auto — interview confirmed).",
        ])),
        "location": interview.location or settings.office_address,
        "start_iso": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "end_iso": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    ok, detail = await _post_event(url, payload)
    if ok:
        logger.info("Calendar event created via Apps Script for interview %d", interview.id)
    else:
        logger.warning("Apps Script calendar failed for interview %d: %s", interview.id, detail)
    return ok


async def send_face_to_face_calendar_invite(interview, candidate, job, db=None) -> bool:
    """Put a CONFIRMED face-to-face interview on Google Calendar.

    Primary: Apps Script web app (direct calendar write, reschedule-safe).
    Fallback: ICS invite email over SMTP.
    Silently skips screening calls / unconfirmed / undated interviews and never
    raises — confirming an interview must not fail because of the calendar.
    """
    settings = get_settings()
    if not is_face_to_face_interview(interview):
        return False

    if await _create_via_apps_script(interview, candidate, job, db=db):
        return True

    if not settings.smtp_password:
        logger.warning("Calendar invite skipped for interview %d — no Apps Script URL and no SMTP", interview.id)
        return False

    organizer = settings.calendar_organizer_email
    to = settings.digest_recipient_email or settings.email_from_address
    ics = build_interview_ics(interview, candidate, job, organizer_email=organizer)

    try:
        import aiosmtplib
        from email.message import EmailMessage
        msg = EmailMessage()
        msg["From"] = f"{settings.email_from_name} <{organizer}>"
        msg["To"] = to
        msg["Subject"] = f"Face-to-Face Interview — {candidate.name} | {job.title}"
        msg.set_content(
            f"Face-to-face interview confirmed:\n\n"
            f"{candidate.name} — {job.title}\n"
            f"{interview.scheduled_at} UTC ({interview.duration_minutes or 30} min)\n\n"
            f"Yeh invite Gmail automatically Google Calendar mein add kar deta hai."
        )
        msg.add_alternative(ics, subtype="calendar", params={"method": "REQUEST", "charset": "UTF-8"})
        await aiosmtplib.send(
            msg,
            hostname=settings.smtp_host,
            port=settings.smtp_port,
            username=settings.smtp_user,
            password=settings.smtp_password,
            start_tls=True,
            timeout=15,
        )
        logger.info("Calendar invite sent for interview %d (%s / %s)", interview.id, candidate.name, job.title)
        return True
    except Exception as exc:
        logger.warning("Calendar invite failed for interview %d: %s", interview.id, exc)
        return False
