"""Post-interview automation — close the loop after scheduled interviews.

Three jobs:
  1. CONFIRMED interviews past grace period → ask recruiter to log the outcome
  2. PROPOSED slots with no confirmation → re-nudge every 48h, up to
     MAX_CONFIRMATION_ATTEMPTS total (the initial proposal counts as attempt 1)
  3. Slots that exhausted all attempts + one more silent 48h window → EXPIRED,
     so cron_schedule() stops treating the candidate as still in play
"""
import json
from datetime import datetime, timedelta

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.candidate import Candidate
from app.models.interview import CandidateConfirmationStatus, Interview, InterviewStatus
from app.models.job import Job
from app.models.outreach import OutreachChannel, OutreachType
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.services.interview_status import mark_interview_expired, should_expire_interview
from app.services.outreach import queue_email_direct, send_outreach
from app.utils.interview_format import utc_to_ist
from app.utils.logging import get_logger

logger = get_logger(__name__)
settings = get_settings()

OUTCOME_GRACE_HOURS = 2          # ask for outcome this many hours after interview ends
NO_CONFIRM_HOURS = 48            # gap between confirmation nudges (and after the last one, before expiry)
MAX_CONFIRMATION_ATTEMPTS = 3    # the initial proposal is attempt 1; at most 2 nudges follow

RECRUITER_EMAIL = settings.digest_recipient_email or settings.email_from_address


async def process_completed_interviews(db: AsyncSession) -> dict:
    """Auto-advance overdue interviews and nudge candidates with unconfirmed slots.

    Returns {outcome_requests_sent, slot_nudges_sent, interviews_expired}.
    """
    now = datetime.utcnow()
    outcome_requests_sent = slot_nudges_sent = interviews_expired = 0
    nudges_blocked_human_owned = 0

    # ── 1. Ask recruiter for outcomes on overdue confirmed interviews ──────────
    res = await db.execute(
        select(Interview).where(
            Interview.status.in_([
                InterviewStatus.CONFIRMED,
                InterviewStatus.RESCHEDULED_CONFIRMED,
            ]),
            Interview.candidate_confirmation_status == CandidateConfirmationStatus.CONFIRMED.value,
            Interview.outcome.is_(None),
        )
    )
    for interview in res.scalars().all():
        if not interview.scheduled_at:
            continue
        end_time = interview.scheduled_at + timedelta(minutes=interview.duration_minutes)
        if now < end_time + timedelta(hours=OUTCOME_GRACE_HOURS):
            continue
        if interview.outcome_requested_at:
            continue

        # Roll shortlist entry back to PENDING so recruiter sees it
        sl_res = await db.execute(
            select(ShortlistEntry).where(
                and_(
                    ShortlistEntry.candidate_id == interview.candidate_id,
                    ShortlistEntry.job_id == interview.job_id,
                )
            )
        )
        entry = sl_res.scalar_one_or_none()
        # Keep the candidate at INTERVIEW_SCHEDULED. Time passing is not evidence
        # that the interview happened; the pending outcome is tracked off the
        # Interview record and resolved only when the recruiter logs attendance.

        # Fetch names for the notification
        c_res = await db.execute(
            select(Candidate).where(Candidate.id == interview.candidate_id)
        )
        candidate = c_res.scalar_one_or_none()
        j_res = await db.execute(select(Job).where(Job.id == interview.job_id))
        job = j_res.scalar_one_or_none()

        if candidate and job:
            dashboard = f"{settings.interview_confirmation_base_url_resolved}/ui/interviews"
            scheduled_str = utc_to_ist(interview.scheduled_at).strftime("%d %b %Y, %I:%M %p IST")
            await queue_email_direct(
                to=RECRUITER_EMAIL,
                subject=f"[Log outcome] {candidate.name} — {job.title} interview done",
                body=f"""Hi HR Team,

The {interview.round.value} interview for {candidate.name} ({job.title}) was \
scheduled at {scheduled_str} and should now be complete.

Please log the outcome in the dashboard:
{dashboard}

Candidate: {candidate.name}
Email    : {candidate.email or '—'}
Role     : {job.title}
Round    : {interview.round.value}
Notes    : {interview.notes or 'None recorded'}

Options: Shortlist for next round / Hire / Reject (draft only — never auto-sent)

— AI HR System (automated)
""",
                candidate_name=candidate.name,
                role=job.title,
                priority="HIGH",
            )
            interview.outcome_requested_at = now
            outcome_requests_sent += 1
            logger.info(
                "Interview %d needs outcome — recruiter notified (candidate=%d %s)",
                interview.id, candidate.id, candidate.name,
            )

    # ── 2. Re-nudge unconfirmed slots every 48h, up to MAX_CONFIRMATION_ATTEMPTS.
    #      3. Expire slots that exhausted all attempts + one more silent 48h. ──
    res2 = await db.execute(
        select(Interview).where(
            Interview.status.in_([
                InterviewStatus.PROPOSED,
                InterviewStatus.AWAITING_CONFIRMATION,
            ]),
            Interview.candidate_confirmation_status == CandidateConfirmationStatus.PENDING.value,
        )
    )
    for interview in res2.scalars().all():
        attempts_done = interview.confirmation_attempt_count or 0
        if attempts_done >= MAX_CONFIRMATION_ATTEMPTS:
            if should_expire_interview(
                interview, now=now, proposal_expiry=timedelta(hours=NO_CONFIRM_HOURS),
                maximum_confirmation_attempts=MAX_CONFIRMATION_ATTEMPTS,
            ):
                mark_interview_expired(interview)
                interviews_expired += 1
                logger.info(
                    "Interview %d expired — %d attempts, no confirmation",
                    interview.id, attempts_done,
                )
            continue

        last_request = interview.last_confirmation_request_at or interview.created_at
        if (now - last_request) < timedelta(hours=NO_CONFIRM_HOURS):
            continue

        c_res = await db.execute(
            select(Candidate).where(Candidate.id == interview.candidate_id)
        )
        candidate = c_res.scalar_one_or_none()
        j_res = await db.execute(select(Job).where(Job.id == interview.job_id))
        job = j_res.scalar_one_or_none()
        if not candidate or not job:
            continue

        # Ownership guard (plan §F.1.5): a human-owned / assisted / escalated
        # conversation pauses this nudge too — same rule followup.py already
        # applies. Without it, a recruiter (or the candidate's own reply) can
        # be talked over by a cron that only looks at elapsed time.
        from app.services.conversation_policy import candidate_human_held, effective_mode
        held = await candidate_human_held(db, interview.candidate_id)
        if held is not None:
            nudges_blocked_human_owned += 1
            logger.info("Slot nudge skipped: interview=%d candidate=%d — conversation %d is %s",
                        interview.id, interview.candidate_id, held.id, effective_mode(held))
            continue

        try:
            slots = json.loads(interview.proposed_slots or "[]")
        except Exception:
            slots = []
        # Never re-offer a time that has already passed: swap in fresh slots.
        from app.services.scheduling import parse_slot, refresh_slots
        if any((parse_slot(s) or now + timedelta(days=1)) <= now for s in slots):
            slots = await refresh_slots(db, interview)
        slot_lines ="\n".join(f"  • {s}" for s in slots) or "  (see previous email)"
        public_base = settings.public_app_base_url
        if public_base:
            confirm_line = f"Confirm your slot here:\n{public_base}/api/v1/interviews/confirm/{interview.confirmation_token}\n\n"
        else:
            confirm_line = "Reply with 1, 2, or 3 to confirm your slot.\n\n"

        await send_outreach(
            candidate=candidate, job=job,
            channel=OutreachChannel.EMAIL,
            outreach_type=OutreachType.REMINDER,
            db=db,
            subject=f"Quick reminder — please confirm your interview slot | {job.title}",
            body=f"""Hi {candidate.name},

I sent you some interview slot options 48 hours ago for the {job.title} role \
and wanted to make sure you received them.

Available slots:
{slot_lines}

{confirm_line}If none of these times work, simply reply and we will find a better slot.

Best regards,
HR Team | {job.company or 'K. Girdharlal International'}""",
        )
        interview.confirmation_attempt_count = (interview.confirmation_attempt_count or 0) + 1
        interview.last_confirmation_request_at = now
        slot_nudges_sent += 1
        logger.info(
            "Slot nudge sent — interview %d candidate=%d %s",
            interview.id, candidate.id, candidate.name,
        )
        # Also nudge via WhatsApp
        wa_phone = candidate.whatsapp or candidate.phone
        if wa_phone and slots:
            try:
                from app.models.wa_queue import WAQueue
                slot_lines_wa = "\n".join(f"{i+1}. {s}" for i, s in enumerate(slots[:3]))
                wa_nudge = (
                    f"Hi {candidate.name.split()[0]}, I sent you *{job.title}* interview "
                    f"slots 2 days ago — please confirm!\n\n"
                    f"{slot_lines_wa}\n\nReply *1*, *2*, or *3* to book. 🙏"
                )
                db.add(WAQueue(
                    phone=wa_phone,
                    message=wa_nudge,
                    job_id=job.id,
                    candidate_id=candidate.id
                ))
            except Exception:
                pass

    return {
        "auto_completed": 0,
        "outcome_requests_sent": outcome_requests_sent,
        "slot_nudges_sent": slot_nudges_sent,
        "interviews_expired": interviews_expired,
        "nudges_blocked_human_owned": nudges_blocked_human_owned,
    }
