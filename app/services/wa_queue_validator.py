"""Just-in-time validation for WhatsApp queue items.

Called at poll time (GET /wa/poll) to verify that the job and candidate are
still in a valid state BEFORE handing a message to the Baileys bridge. This
ensures we NEVER send a WhatsApp message for a closed/paused job or a
rejected/hired candidate — regardless of the state at the time the message
was originally queued.

Legacy rows (job_id/candidate_id = NULL) always pass — they were queued before
this validation system was added and cannot be traced.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.job import Job, JobStatus
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.services.unassigned import is_unassigned_job
from app.utils.logging import get_logger

logger = get_logger(__name__)

# Pipeline statuses that mean the candidate should NOT receive further messages
# for this job. Either they've been rejected, or they've already been hired.
TERMINAL_STATUSES = frozenset({
    ShortlistStatus.REJECTED,
    ShortlistStatus.NOT_SUITABLE,
    ShortlistStatus.NOT_INTERESTED,
    ShortlistStatus.NO_RESPONSE,
    ShortlistStatus.DROPPED,
    ShortlistStatus.HIRED,
    ShortlistStatus.JOINED,
})


async def validate_queue_item(
    db: AsyncSession,
    *,
    job_id: int | None,
    candidate_id: int | None,
) -> tuple[bool, str | None]:
    """Validate whether a queued WhatsApp message should still be sent.

    Returns:
        (True, None)            — message is valid, proceed with sending.
        (False, cancel_reason)  — message should be CANCELLED with the given reason.

    Rules:
        • Legacy rows (no job_id/candidate_id): always valid.
        • Job must exist and be ACTIVE.
        • Candidate pipeline entry (ShortlistEntry) for this job must NOT
          be in a terminal state (REJECTED, HIRED, DROPPED, etc.).
    """
    # ── Legacy rows: no context to validate — let them through ─────────────
    if job_id is None and candidate_id is None:
        return True, None

    # ── Job validation ─────────────────────────────────────────────────────
    if job_id is not None:
        job = await db.get(Job, job_id)
        if job is None:
            reason = f"Job {job_id} no longer exists"
            logger.warning("WA queue validation FAILED: %s", reason)
            return False, reason

        # The "General Inquiry (Unassigned)" sentinel is deliberately kept
        # PAUSED forever so no job AUTOMATION runs on it (see unassigned.py) —
        # that is not the same thing as "this role closed, stop messaging
        # about it," which is what this check exists to enforce. Without this
        # exemption, a recruiter's own manual reply to a bucketed lead (who
        # has no real job yet) was blocked identically to automated outreach.
        if job.status != JobStatus.ACTIVE and not is_unassigned_job(job):
            reason = f"Job '{job.title}' (id={job_id}) is {job.status.value}"
            if job.deactivation_reason:
                reason += f" (reason: {job.deactivation_reason})"
            logger.warning("WA queue validation FAILED: %s", reason)
            return False, reason

    # ── Candidate pipeline validation ──────────────────────────────────────
    if candidate_id is not None and job_id is not None:
        entry = (await db.execute(
            select(ShortlistEntry).where(
                ShortlistEntry.candidate_id == candidate_id,
                ShortlistEntry.job_id == job_id,
            )
        )).scalar_one_or_none()

        if entry is not None and entry.status in TERMINAL_STATUSES:
            reason = (
                f"Candidate {candidate_id} is {entry.status.value} "
                f"for job {job_id}"
            )
            logger.warning("WA queue validation FAILED: %s", reason)
            return False, reason

    return True, None
