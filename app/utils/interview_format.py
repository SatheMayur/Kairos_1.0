"""Single source of truth for the candidate-facing interview schedule block.

Kirti supplied the exact "Face-to-Face Interview Schedule" format she wants every
candidate to receive. We render it from here so email, WhatsApp, proposals,
confirmations and reminders all stay identical and on-brand.
"""
from datetime import datetime
from typing import Optional

from app.config import get_settings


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
        lines += [
            f"📅 Date: {scheduled_at.strftime('%d %B %Y')}",
            f"🗓️ Day: {scheduled_at.strftime('%A')}",
            f"🕐 Time: {scheduled_at.strftime('%I:%M %p IST')}",
        ]
    lines += [
        f"👤 Concern Person: {s.hr_contact_name}",
        "",
        "📍 Address:",
        s.office_address,
        f"🗺️ Map: {s.office_maps_url}",
        "",
        "📄 Kindly carry a hardcopy of your resume with you.",
        "",
        "ALL THE BEST 🙌",
    ]
    return "\n".join(lines)
