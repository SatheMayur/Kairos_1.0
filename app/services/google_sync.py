"""Optional Google (Gmail + Calendar) sync via a service account.

INERT unless a service-account JSON + the mailbox to read are stored in
app_settings (keys: google_sa_json, google_sa_subject). When present, the
20-minute sync pulls recent *applicant* emails + upcoming calendar events into
the memory tree, so the Morning Briefing shows live Gmail/Calendar with no agent
in the loop.

Reading a user's Gmail/Calendar with a service account needs Google Workspace
domain-wide delegation for the read-only scopes (a one-time Workspace-admin step).
Without it, the token refresh fails and we skip silently — the briefing falls
back to the manual snapshot. This module NEVER raises into the caller.
"""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.app_settings import get_setting
from app.services import agent_memory
from app.services.agent_memory import _is_applicant_email
from app.services.interview_calendar import is_face_to_face_calendar_event
from app.utils.logging import get_logger

logger = get_logger(__name__)

_GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
_CAL_SCOPE = "https://www.googleapis.com/auth/calendar.readonly"
_GMAIL_API = "https://gmail.googleapis.com/gmail/v1"
_CAL_API = "https://www.googleapis.com/calendar/v3"

_APPLICANT_QUERY = (
    "in:inbox newer_than:14d (from:naukri.com OR from:workindia.in OR from:apna.co "
    "OR from:indeed.com OR subject:(application OR applicant OR candidate OR resume "
    'OR "interview confirmation"))'
)


async def is_configured(db: AsyncSession) -> bool:
    try:
        return bool(await get_setting(db, "google_sa_json") and await get_setting(db, "google_sa_subject"))
    except Exception:
        return False


def _token(sa_json: str, subject: str, scopes: list[str]) -> str | None:
    """Service-account bearer token, impersonating `subject` (needs DWD)."""
    try:
        import google.auth.transport.requests  # type: ignore
        from google.oauth2 import service_account  # type: ignore
        info = json.loads(sa_json)
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=scopes, subject=subject
        )
        creds.refresh(google.auth.transport.requests.Request())
        return creds.token
    except Exception as exc:
        logger.warning("google_sync: token error (DWD configured?): %s", exc)
        return None


async def sync_google(db: AsyncSession) -> dict:
    """Pull applicant emails + upcoming events into memory. Never raises."""
    try:
        sa_json = await get_setting(db, "google_sa_json")
        subject = await get_setting(db, "google_sa_subject")
    except Exception:
        return {"configured": False}
    if not sa_json or not subject:
        return {"configured": False}

    import httpx
    token = _token(sa_json, subject, [_GMAIL_SCOPE, _CAL_SCOPE])
    if not token:
        return {"configured": True, "error": "auth_failed"}
    headers = {"Authorization": f"Bearer {token}"}
    out = {"configured": True}

    # ── Gmail: applicant emails only ─────────────────────────────────────────
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            lr = await client.get(f"{_GMAIL_API}/users/me/messages",
                                  params={"q": _APPLICANT_QUERY, "maxResults": 20}, headers=headers)
            lr.raise_for_status()
            items = []
            for m in lr.json().get("messages", [])[:20]:
                mr = await client.get(
                    f"{_GMAIL_API}/users/me/messages/{m['id']}",
                    params={"format": "metadata", "metadataHeaders": ["From", "Subject", "Date"]},
                    headers=headers,
                )
                if mr.status_code != 200:
                    continue
                msg = mr.json()
                hdr = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}
                item = {"from": hdr.get("From", ""), "subject": hdr.get("Subject", ""),
                        "date": hdr.get("Date", ""), "unread": "UNREAD" in msg.get("labelIds", [])}
                if _is_applicant_email(item):
                    items.append(item)
            await agent_memory.set_memory(db, "external", "gmail",
                                          {"fetched_at": datetime.utcnow().isoformat(), "items": items})
            out["gmail"] = len(items)
    except Exception as exc:
        logger.warning("google_sync gmail: %s", exc)

    # ── Calendar: upcoming events ────────────────────────────────────────────
    try:
        now = datetime.utcnow().isoformat() + "Z"
        async with httpx.AsyncClient(timeout=20) as client:
            cr = await client.get(f"{_CAL_API}/calendars/primary/events",
                                  params={"timeMin": now, "maxResults": 15,
                                          "singleEvents": "true", "orderBy": "startTime"},
                                  headers=headers)
            cr.raise_for_status()
            evs = []
            for e in cr.json().get("items", []):
                start = (e.get("start") or {}).get("dateTime") or (e.get("start") or {}).get("date")
                item = {"title": e.get("summary", ""), "start": start, "location": e.get("location", "")}
                if is_face_to_face_calendar_event(item):
                    evs.append(item)
            await agent_memory.set_memory(db, "external", "calendar",
                                          {"fetched_at": datetime.utcnow().isoformat(), "items": evs})
            out["calendar"] = len(evs)
    except Exception as exc:
        logger.warning("google_sync calendar: %s", exc)

    try:
        await db.commit()
    except Exception:
        pass
    logger.info("google_sync done: %s", out)
    return out


# ── Secret iCal feed (no DWD / admin console needed) ──────────────────────────
# Google Calendar → Settings → "Secret address in iCal format". Read-only URL
# with a private token; the calendar itself stays private. Stored setting key:
# gcal_ics_url. Feeds the SAME memory branch sync_google's calendar half uses,
# so the briefing and every downstream consumer work unchanged.

def _unfold_ics(text: str) -> list[str]:
    """RFC 5545 line unfolding: a line starting with space/tab continues the previous."""
    out: list[str] = []
    for raw in text.splitlines():
        if raw[:1] in (" ", "\t") and out:
            out[-1] += raw[1:]
        else:
            out.append(raw)
    return out


def _ics_unescape(s: str) -> str:
    return (s or "").replace("\\n", " ").replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")


def _parse_ics_dt(prop: str, value: str) -> datetime | None:
    """Best-effort DTSTART parse -> naive UTC. Handles UTC (Z), TZID=Asia/Kolkata
    (the calendar's zone) and all-day VALUE=DATE forms."""
    from datetime import timedelta as _td
    value = value.strip()
    try:
        if value.endswith("Z"):
            return datetime.strptime(value, "%Y%m%dT%H%M%SZ")
        if "T" in value:
            dt = datetime.strptime(value, "%Y%m%dT%H%M%S")
            # naive/TZID timestamps: this calendar runs on IST -> shift to UTC
            if "TZID=Asia/Kolkata" in prop or "TZID" not in prop:
                return dt - _td(hours=5, minutes=30)
            return dt
        return datetime.strptime(value, "%Y%m%d")   # all-day
    except Exception:
        return None


def _parse_ics_upcoming(text: str, days: int = 14, limit: int = 15) -> list[dict]:
    now = datetime.utcnow()
    from datetime import timedelta as _td
    horizon = now + _td(days=days)
    events: list[dict] = []
    cur: dict | None = None
    for line in _unfold_ics(text):
        if line.startswith("BEGIN:VEVENT"):
            cur = {}
        elif line.startswith("END:VEVENT"):
            if cur and cur.get("_dt") and now - _td(hours=3) <= cur["_dt"] <= horizon:
                item = {"title": cur.get("title", ""), "start": cur["_dt"].isoformat() + "Z",
                        "location": cur.get("location", "")}
                if is_face_to_face_calendar_event(item):
                    item["_sort"] = cur["_dt"]
                    events.append(item)
            cur = None
        elif cur is not None:
            if line.startswith("SUMMARY"):
                cur["title"] = _ics_unescape(line.split(":", 1)[-1])
            elif line.startswith("LOCATION"):
                cur["location"] = _ics_unescape(line.split(":", 1)[-1])
            elif line.startswith("DTSTART"):
                prop, _, val = line.partition(":")
                cur["_dt"] = _parse_ics_dt(prop, val)
    events.sort(key=lambda e: e["_sort"])
    for e in events:
        e.pop("_sort", None)
    return events[:limit]


async def sync_gcal_ics(db: AsyncSession) -> dict:
    """Pull upcoming face-to-face events from the secret iCal URL. Never raises."""
    try:
        url = await get_setting(db, "gcal_ics_url")
    except Exception:
        return {"configured": False}
    if not url:
        return {"configured": False}
    import httpx
    try:
        async with httpx.AsyncClient(timeout=25, follow_redirects=True) as client:
            r = await client.get(url)
            r.raise_for_status()
            text = r.text
    except Exception as exc:
        logger.warning("gcal_ics fetch failed: %s", exc)
        return {"configured": True, "error": str(exc)[:150]}
    if "BEGIN:VCALENDAR" not in text[:200]:
        return {"configured": True, "error": "not_an_ics_feed"}
    evs = _parse_ics_upcoming(text)
    await agent_memory.set_memory(db, "external", "calendar",
                                  {"fetched_at": datetime.utcnow().isoformat(),
                                   "items": evs, "source": "ics"})
    try:
        await db.commit()
    except Exception:
        pass
    logger.info("gcal_ics sync done: %d events", len(evs))
    return {"configured": True, "calendar": len(evs)}
