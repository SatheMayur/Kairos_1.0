"""Follow-up cadence — auto-chase CONTACTED candidates who haven't replied.

Per candidate-job sequence (max 3 total attempts, each anchored to the
previous attempt's actual successful send time — never candidate age):
  Attempt 1 : initial contact                 (HR action / approved automation)
  Attempt 2 : first follow-up, 24h after #1   (this module)
  Attempt 3 : final follow-up, 24h after #2   (this module)
  24h after attempt 3 with silence → status NO_RESPONSE ("Outreach exhausted").
  There is never an attempt 4.

Every automated send carries an idempotency key
(cand:{id}:job:{id}:seq:1:attempt:{n}:{channel}) — a double-run scheduler,
worker retry, restart, or racing worker cannot duplicate a message. FAILED
sends release their key, so a genuine failure can be retried without ever
exceeding the successful-attempt cap.

REJECT_DRAFT_ONLY rule is not affected — this module never sends rejections.
"""
from datetime import datetime, timedelta

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.candidate import Candidate
from app.models.job import Job, JobStatus
from app.models.outreach import OutreachChannel, OutreachLog, OutreachStatus, OutreachType
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.services.outreach import send_outreach
from app.utils.logging import get_logger

logger = get_logger(__name__)

# Hours between successful attempts. The scheduler runs hourly, so sends land
# at/after the threshold — never before it.
FOLLOWUP_GAP_HOURS = 24
MAX_ATTEMPTS = 3
# Burst guard: at most this many follow-up attempts per run. A first activation
# with a large silent backlog (165 pairs on 2026-07-15) drains gently over a few
# hourly runs instead of blasting everyone at once.
MAX_PER_RUN = 25


def _render_followup_wa(candidate: Candidate, job: Job, attempt: int) -> str:
    first = candidate.name.split()[0]
    company = job.company or "K. Girdharlal International"
    if attempt == 1:
        return (
            f"Hi {first}, I messaged a few days ago about the *{job.title}* role at "
            f"{company}. Still interested? Reply *YES* and I'll share full details + "
            f"schedule a quick call. 🙏"
        )
    return (
        f"Hi {first}, final follow-up on the *{job.title}* opportunity at {company}. "
        f"Reply *YES* to proceed or *NO* to pass — no hard feelings either way! 🌟"
    )


def _render_followup(candidate: Candidate, job: Job, attempt: int) -> tuple[str, str]:
    subject = f"Following up — {job.title} at {job.company or 'K. Girdharlal International'}"
    if attempt == 1:
        body = f"""Hi {candidate.name},

I reached out a few days ago about the {job.title} role at \
{job.company or 'K. Girdharlal International'} and wanted to follow up in case \
my earlier message got buried.

This is a great opportunity for someone with your background. If you are \
interested, simply reply YES and I will send you the full JD and schedule a \
quick call.

If this role is not the right fit right now, no worries — I will keep you in \
mind for future openings.

Best regards,
HR Team | {job.company or 'K. Girdharlal International'}"""
    else:
        body = f"""Hi {candidate.name},

This is my final follow-up regarding the {job.title} role at \
{job.company or 'K. Girdharlal International'}.

If you are open to exploring this opportunity, please reply YES and I will \
share the full details. Otherwise, I completely understand and wish you all the \
best in your career.

Warm regards,
HR Team | {job.company or 'K. Girdharlal International'}"""
    return subject, body


def _idem_key(candidate_id: int, job_id: int, attempt: int, channel: str) -> str:
    # candidate + job + sequence + attempt (+ channel: one attempt = email AND
    # WhatsApp together, each needing its own unique slot).
    return f"cand:{candidate_id}:job:{job_id}:seq:1:attempt:{attempt}:{channel}"


async def _sequence_state(db: AsyncSession, candidate_id: int, job_id: int) -> dict:
    """Attempt history for one candidate-job sequence, from SENT rows only."""
    logs = (await db.execute(
        select(OutreachLog).where(
            and_(
                OutreachLog.candidate_id == candidate_id,
                OutreachLog.job_id == job_id,
                OutreachLog.outreach_type.in_(
                    [OutreachType.INITIAL_CONTACT, OutreachType.FOLLOW_UP]),
                OutreachLog.status == OutreachStatus.SENT,
                OutreachLog.sent_at.isnot(None),
            )
        ).order_by(OutreachLog.sent_at.asc())
    )).scalars().all()

    attempts: set[int] = set()
    last_sent_at = None
    for log in logs:
        last_sent_at = log.sent_at
        if log.attempt_number:
            attempts.add(log.attempt_number)
        elif log.outreach_type == OutreachType.INITIAL_CONTACT:
            attempts.add(1)   # legacy rows: initial contact = attempt 1
    # Legacy FOLLOW_UP rows without attempt_number: each distinct send DAY is
    # one attempt (an attempt sends email+WA within the same run).
    legacy_days = {log.sent_at.date() for log in logs
                   if log.outreach_type == OutreachType.FOLLOW_UP and not log.attempt_number}
    attempts_done = max(len(attempts), (1 if any(
        l.outreach_type == OutreachType.INITIAL_CONTACT for l in logs) else 0) + len(legacy_days))
    return {"attempts_done": min(attempts_done, MAX_ATTEMPTS), "last_sent_at": last_sent_at}


async def send_followups(db: AsyncSession) -> dict:
    """Send 24h-cadence follow-ups for silent CONTACTED candidates.

    Returns a summary: {followup1_sent, followup2_sent, exhausted}.
    """
    now = datetime.utcnow()
    followup1_sent = followup2_sent = exhausted = 0
    blocked: dict[str, int] = {}

    result = await db.execute(
        select(ShortlistEntry).where(ShortlistEntry.status == ShortlistStatus.CONTACTED)
    )
    entries = result.scalars().all()

    capped = False
    for entry in entries:
        if (followup1_sent + followup2_sent) >= MAX_PER_RUN:
            capped = True
            logger.info("Follow-up run cap (%d) reached — remaining pairs wait "
                        "for the next hourly run", MAX_PER_RUN)
            break
        state = await _sequence_state(db, entry.candidate_id, entry.job_id)
        attempts_done, last_sent_at = state["attempts_done"], state["last_sent_at"]

        # No successful attempt yet → nothing to follow up on.
        if attempts_done == 0 or last_sent_at is None:
            continue

        # Never before 24h after the previous SUCCESSFUL attempt.
        if (now - last_sent_at) < timedelta(hours=FOLLOWUP_GAP_HOURS):
            continue

        # Candidate replied (any channel) → the cadence is over, permanently.
        replied = await db.execute(
            select(OutreachLog).where(
                and_(
                    OutreachLog.candidate_id == entry.candidate_id,
                    OutreachLog.job_id == entry.job_id,
                    OutreachLog.status == OutreachStatus.REPLIED,
                )
            )
        )
        if replied.scalars().first():
            continue

        # Exhausted: 3 successful attempts + 24h of silence → close the sequence.
        if attempts_done >= MAX_ATTEMPTS:
            entry._change_actor = "SYSTEM"
            entry._change_reason = "Outreach exhausted — 3 attempts, no reply"
            entry.status = ShortlistStatus.NO_RESPONSE
            exhausted += 1
            logger.info(
                "Outreach exhausted: candidate=%d job=%d (3 attempts, silent)",
                entry.candidate_id, entry.job_id,
            )
            continue

        candidate = (await db.execute(
            select(Candidate).where(Candidate.id == entry.candidate_id)
        )).scalar_one_or_none()
        job = (await db.execute(select(Job).where(Job.id == entry.job_id))).scalar_one_or_none()
        if not candidate or not job:
            continue
        # Paused/closed jobs never follow up (the WA queue validator would
        # cancel these anyway — this saves the attempt from being burned).
        if job.status != JobStatus.ACTIVE:
            continue
        # Same backend eligibility guard as initial outreach: legacy entries
        # with no relationship provenance or a failed/unconfirmed rule gate are
        # never auto-chased — they wait for HR review.
        from app.services.outreach_guard import auto_outreach_block_reason, record_block
        reason = auto_outreach_block_reason(entry, candidate, job)
        if reason:
            record_block(entry, reason, context="followup_cadence")
            blocked[reason] = blocked.get(reason, 0) + 1
            continue

        # Ownership guard (plan §F.1.5): a human-owned / assisted / escalated
        # conversation pauses ALL automated chasing for that person. Follow-ups
        # only run where the AI still owns every thread with the candidate.
        from app.services.conversation_policy import candidate_human_held, effective_mode
        held = await candidate_human_held(db, entry.candidate_id)
        if held is not None:
            blocked["human_owned"] = blocked.get("human_owned", 0) + 1
            logger.info("Follow-up skipped: candidate=%d job=%d — conversation %d is %s",
                        entry.candidate_id, entry.job_id, held.id, effective_mode(held))
            continue

        this_attempt = attempts_done + 1            # 2 or 3
        fu_number = this_attempt - 1                # 1st or 2nd follow-up
        has_phone = bool(candidate.whatsapp or candidate.phone)

        subject, email_body = _render_followup(candidate, job, attempt=fu_number)
        email_log = await send_outreach(
            candidate=candidate, job=job,
            channel=OutreachChannel.EMAIL,
            outreach_type=OutreachType.FOLLOW_UP,
            db=db, subject=subject, body=email_body,
            attempt_number=this_attempt,
            idempotency_key=_idem_key(candidate.id, job.id, this_attempt, "EMAIL"),
        )
        wa_log = None
        if has_phone:
            wa_log = await send_outreach(
                candidate=candidate, job=job,
                channel=OutreachChannel.WHATSAPP,
                outreach_type=OutreachType.FOLLOW_UP,
                db=db, body=_render_followup_wa(candidate, job, attempt=fu_number),
                attempt_number=this_attempt,
                idempotency_key=_idem_key(candidate.id, job.id, this_attempt, "WHATSAPP"),
            )

        # Only count the attempt if at least one channel truly went out.
        sent_ok = any(l is not None and l.status == OutreachStatus.SENT
                      for l in (email_log, wa_log))
        if sent_ok:
            if fu_number == 1:
                followup1_sent += 1
            else:
                followup2_sent += 1
            logger.info(
                "Follow-up #%d sent: candidate=%d job=%d (attempt %d/3) wa=%s",
                fu_number, candidate.id, job.id, this_attempt, has_phone,
            )

    return {
        "followup1_sent": followup1_sent,
        "followup2_sent": followup2_sent,
        "exhausted": exhausted,
        "capped": capped,
        "blocked": blocked,
        # Back-compat for existing cron consumers that read "dropped".
        "dropped": exhausted,
    }
