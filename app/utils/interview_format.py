"""Single source of truth for the candidate-facing interview schedule block.

Kirti supplied the exact "Face-to-Face Interview Schedule" format she wants every
candidate to receive. We render it from here so email, WhatsApp, proposals,
confirmations and reminders all stay identical and on-brand.
"""
from datetime import datetime, timedelta
from typing import Optional

from app.config import get_settings

# Interview times are stored UTC-naive (what the UI's tIST helper and the calendar
# event's trailing 'Z' both already assume) and shown to people in IST. These two
# helpers are the single boundary for that conversion — store via ist_to_utc(),
# display via utc_to_ist(). Fixed +5:30 offset (India has no DST).
IST_OFFSET = timedelta(hours=5, minutes=30)


def ist_to_utc(dt: datetime) -> datetime:
    """A naive IST wall-clock time -> naive UTC, for storage."""
    return dt - IST_OFFSET


def utc_to_ist(dt: datetime) -> datetime:
    """A naive UTC time (as stored) -> naive IST, for display."""
    return dt + IST_OFFSET


def schedule_block(
    *,
    designation: str,
    scheduled_at: Optional[datetime] = None,
) -> str:
    """Return the full Face-to-Face Interview Schedule text.

    If `scheduled_at` is given (a confirmed interview), Date/Day/Time are filled in.
    If it is None (a proposal where the candidate still has to pick), those lines
    are omitted — the caller lists the available slots instead.
    """
    s = get_settings()
    lines = [
        "🗓️ *Face-to-Face Interview Schedule*",
        "",
        f"🏢 Company: {s.company_legal_name}",
        f"🌐 Website: {s.company_website}",
        f"💼 Designation: {designation}",
    ]
    if scheduled_at is not None:
        ist = utc_to_ist(scheduled_at)
        lines += [
            f"📅 Date: {ist.strftime('%d %B %Y')}",
            f"🗓️ Day: {ist.strftime('%A')}",
            f"🕐 Time: {ist.strftime('%I:%M %p IST')}",
        ]
    lines += [
        f"👤 Concern Person: {s.hr_contact_name}",
        "",
        "📍 Address:",
        s.office_address,
        f"🗺️ Map: {s.office_maps_url}",
        "",
        "📄 Kindly carry a hard copy of your updated resume.",
        "If you have any query, feel free to contact us.",
        "",
        "ALL THE BEST 🙌",
    ]
    return "\n".join(lines)
