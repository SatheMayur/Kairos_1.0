"""THE one scheduling service — proposes slots, confirms, books, reminds.

Workflow:
  1. propose_interview_slots()  → creates Interview(PROPOSED) + sends slot email
  2. confirm_interview_slot()   → called from confirmation URL, sets CONFIRMED
  3. send_interview_reminders() → called by background job 24h before interview
"""
import json
import secrets
from datetime import datetime, timedelta
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.models.interview import (
    CandidateConfirmationStatus,
    Interview,
    InterviewStatus,
    InterviewRound,
)
from app.models.candidate import Candidate
from app.models.job import Job
from app.models.outreach import OutreachChannel, OutreachType
from app.config import get_settings
from app.services.outreach import send_outreach
from app.utils.interview_format import ist_to_utc, utc_to_ist
from app.utils.logging import get_logger
from app.services.interview_status import mark_interview_confirmed

logger = get_logger(__name__)

# Default slot generation: business hours Mon–Fri
_SLOT_HOUR_START = 10
_SLOT_HOUR_END = 17
_SLOT_DURATION_MINUTES = 30


SLOT_FORMAT = "%A, %d %B %Y %I:%M %p IST"


class SlotUnavailable(Exception):
    """The chosen slot has passed or another candidate already confirmed it."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason  # "past" | "taken"


def parse_slot(text: str | None) -> Optional[datetime]:
    """A stored slot string -> naive UTC, or None when it cannot be read."""
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        pass
    try:
        return ist_to_utc(datetime.strptime(raw.replace(" IST", ""), "%A, %d %B %Y %I:%M %p"))
    except ValueError:
        return None


def generate_slots(
    days_ahead: int = 3,
    num_slots: int = 3,
    duration_minutes: int = _SLOT_DURATION_MINUTES,
    taken: Optional[set] = None,
    now: Optional[datetime] = None,
) -> list[datetime]:
    """Generate `num_slots` interview slots (IST wall-clock) starting from tomorrow.

    `taken` holds IST times that are already booked and must not be offered again.
    `now` is the current UTC time (injectable for tests).
    """
    taken = taken or set()
    slots: list[datetime] = []
    cursor = utc_to_ist(now or datetime.utcnow()).replace(
        hour=_SLOT_HOUR_START, minute=0, second=0, microsecond=0)
    cursor += timedelta(days=1)  # start tomorrow
    while len(slots) < num_slots:
        if cursor.weekday() < 5 and _SLOT_HOUR_START <= cursor.hour < _SLOT_HOUR_END:
            if cursor not in taken:
                slots.append(cursor)
            cursor += timedelta(minutes=duration_minutes * 2)
        else:
            cursor += timedelta(hours=1)
            if cursor.hour >= _SLOT_HOUR_END:
                cursor = cursor.replace(hour=_SLOT_HOUR_START, minute=0) + timedelta(days=1)
    return slots[:num_slots]


async def taken_slots(db: AsyncSession) -> set:
    """IST times of upcoming interviews that are already confirmed."""
    rows = await db.execute(
        select(Interview.scheduled_at).where(
            Interview.status == InterviewStatus.CONFIRMED,
            Interview.scheduled_at.is_not(None),
            Interview.scheduled_at > datetime.utcnow(),
        )
    )
    return {utc_to_ist(dt) for (dt,) in rows.all()}


async def ensure_slot_available(db: AsyncSession, interview: Interview, scheduled_at: datetime) -> None:
    """Raise SlotUnavailable when the time has passed or someone else holds it."""
    if scheduled_at <= datetime.utcnow():
        raise SlotUnavailable("past")
    clash = await db.execute(
        select(Interview.id).where(
            Interview.id != interview.id,
            Interview.status == InterviewStatus.CONFIRMED,
            Interview.scheduled_at == scheduled_at,
        )
    )
    if clash.first():
        raise SlotUnavailable("taken")


async def refresh_slots(db: AsyncSession, interview: Interview) -> list[str]:
    """Replace an interview's proposed slots with fresh, free, future ones."""
    slot_strs = [s.strftime(SLOT_FORMAT) for s in generate_slots(taken=await taken_slots(db))]
    interview.proposed_slots = json.dumps(slot_strs)
    return slot_strs


async def propose_interview_slots(
    *,
    candidate: Candidate,
    job: Job,
    round: InterviewRound = InterviewRound.FACE_TO_FACE,
    interviewer_name: Optional[str] = None,
    interviewer_email: Optional[str] = None,
    channel: OutreachChannel = OutreachChannel.EMAIL,
    db: AsyncSession,
    slots: Optional[list[datetime]] = None,
) -> Interview:
    """Create an Interview record and send slot-proposal message to candidate."""
    if slots is None:
        slots = generate_slots(taken=await taken_slots(db))

    token = secrets.token_urlsafe(32)
    slot_strs = [s.strftime("%A, %d %B %Y %I:%M %p IST") for s in slots]

    interview = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        round=round,
        status=InterviewStatus.PROPOSED,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        duration_minutes=_SLOT_DURATION_MINUTES,
        interviewer_name=interviewer_name,
        interviewer_email=interviewer_email,
        confirmation_token=token,
        proposed_slots=json.dumps(slot_strs),
        proposed_at=datetime.utcnow(),
        confirmation_attempt_count=1,
        last_confirmation_request_at=datetime.utcnow(),
    )
    db.add(interview)
    await db.flush()

    await send_outreach(
        candidate=candidate,
        job=job,
        channel=channel,
        outreach_type=OutreachType.SLOT_PROPOSAL,
        db=db,
        slots=slot_strs,
        confirmation_token=token,
    )

    logger.info(
        "Interview proposed: interview_id=%d candidate=%d job=%d",
        interview.id, candidate.id, job.id,
    )
    return interview


async def confirm_interview_slot(
    *,
    token: str,
    selected_slot_index: int,
    db: AsyncSession,
) -> Optional[Interview]:
    """Mark interview as confirmed based on candidate's slot choice.

    Called from the public confirmation endpoint.
    """
    result = await db.execute(
        select(Interview).where(Interview.confirmation_token == token)
    )
    interview = result.scalar_one_or_none()
    if not interview:
        logger.warning("Invalid confirmation token: %s", token)
        return None

    if interview.status not in (
        InterviewStatus.PROPOSED,
        InterviewStatus.AWAITING_CONFIRMATION,
        InterviewStatus.RESCHEDULED,
        InterviewStatus.RESCHEDULE_REQUESTED,
    ):
        logger.info("Interview %d already %s", interview.id, interview.status)
        return interview

    slots = json.loads(interview.proposed_slots or "[]")
    if selected_slot_index >= len(slots):
        logger.warning("Invalid slot index %d for interview %d", selected_slot_index, interview.id)
        return None

    chosen = slots[selected_slot_index]
    # Parse the IST slot string back to a datetime and store it as UTC-naive (the
    # UI's tIST and the calendar 'Z' both read scheduled_at as UTC). Without this
    # the candidate was told 10:00 AM IST but the calendar showed 3:30 PM.
    scheduled_at = parse_slot(chosen) or (datetime.utcnow() + timedelta(days=2))
    await ensure_slot_available(db, interview, scheduled_at)

    mark_interview_confirmed(
        interview,
        scheduled_at=scheduled_at,
        source="LINK",
        confirmation_message_id=token,
        response_text=f"Candidate selected slot #{selected_slot_index + 1}: {chosen}",
    )
    # In-person interview: record the office address (no Meet link).
    interview.location = get_settings().office_address

    logger.info("Interview %d confirmed for %s", interview.id, chosen)
    return interview


async def send_interview_reminders(db: AsyncSession) -> int:
    """Send reminders for confirmed interviews scheduled within the next 24 hours.

    Returns count of reminders sent.  Called by background scheduler.
    """
    now = datetime.utcnow()
    window_end = now + timedelta(hours=24)

    result = await db.execute(
        select(Interview).where(
            Interview.status == InterviewStatus.CONFIRMED,
            Interview.candidate_confirmation_status == CandidateConfirmationStatus.CONFIRMED.value,
            Interview.reminder_sent.is_(False),
            Interview.scheduled_at >= now,
            Interview.scheduled_at <= window_end,
        )
    )
    interviews = result.scalars().all()
    sent = 0

    for interview in interviews:
        candidate_result = await db.execute(
            select(Candidate).where(Candidate.id == interview.candidate_id)
        )
        candidate = candidate_result.scalar_one_or_none()
        job_result = await db.execute(select(Job).where(Job.id == interview.job_id))
        job = job_result.scalar_one_or_none()

        if not candidate or not job:
            continue

        venue = interview.location or get_settings().office_address
        await send_outreach(
            candidate=candidate,
            job=job,
            channel=OutreachChannel.EMAIL,
            outreach_type=OutreachType.REMINDER,
            db=db,
            scheduled_at=interview.scheduled_at,
            location=venue,
        )
        # Also queue a WhatsApp reminder when candidate has phone
        wa_phone = candidate.whatsapp or candidate.phone
        if wa_phone:
            try:
                from app.models.wa_queue import WAQueue
                from app.utils.interview_format import schedule_block
                wa_msg = (
                    f"Hi {candidate.name.split()[0]}, a quick reminder — your interview is tomorrow:\n\n"
                    + schedule_block(designation=job.title, scheduled_at=interview.scheduled_at)
                    + "\n\nPlease arrive 10 minutes early. 👍"
                )
                db.add(WAQueue(
                    phone=wa_phone,
                    message=wa_msg,
                    job_id=job.id,
                    candidate_id=candidate.id
                ))
            except Exception:
                pass
        interview.reminder_sent = True
        sent += 1

    logger.info("Sent %d interview reminders", sent)
    return sent
