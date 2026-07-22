"""Calendar-facing interview filters.

Screening calls are operational interview records, but the calendar should track
actual face-to-face interviews only.
"""
from __future__ import annotations

from datetime import datetime

from app.models.interview import CandidateConfirmationStatus, Interview, InterviewRound, InterviewStatus
from app.services.interview_status import (
    CONFIRMED_INTERVIEW_STATUSES,
    OPEN_INTERVIEW_STATUSES,
    confirmation_status,
)

FACE_TO_FACE_ROUNDS = {
    InterviewRound.FACE_TO_FACE,
    InterviewRound.HR,
    InterviewRound.FINAL,
}


def is_face_to_face_interview(interview: Interview) -> bool:
    return bool(
        interview.status in CONFIRMED_INTERVIEW_STATUSES
        and confirmation_status(interview) == CandidateConfirmationStatus.CONFIRMED.value
        and interview.scheduled_at
        and interview.round in FACE_TO_FACE_ROUNDS
        and getattr(interview, "cancelled_at", None) is None
        and getattr(interview, "completed_at", None) is None
    )


def is_face_to_face_calendar_event(event: dict) -> bool:
    title = (event.get("title") or event.get("summary") or "").lower()
    if "screening" in title:
        return False
    return "interview" in title and (
        "face-to-face" in title
        or "face to face" in title
        or "face-toface" in title
    )


# ── "Needs your attention" business rules — pure workflow state, no dates ──────

# An interview that still occupies the pipeline (recruiter/candidate mid-flow).
# Pipeline states where the recruiter has already decided — nothing to act on.
_CLOSED_PIPELINE = {
    "SELECTED", "REJECTED", "OFFER_SENT", "HIRED", "JOINED",
    "NOT_INTERESTED", "NOT_SUITABLE", "DROPPED",
}


def _status_value(status) -> str:
    return str(getattr(status, "value", status) or "").upper()


def interview_outcome_pending(interview, *, pipeline_status=None, job_status=None, now=None) -> bool:
    """TRUE only while the recruiter still owes an outcome for this interview.

    State-based, never date-based:
      - interview COMPLETED and outcome NOT submitted (legacy/backfilled rows)
      - OR confirmed interview whose scheduled time has passed and outcome is NULL
      - the candidate's pipeline hasn't already been decided elsewhere
        (selected/rejected/hired/joined/dropped → nothing left to act on)
      - the job is still active (closed/paused jobs need no action)
    """
    if getattr(interview, "outcome", None):
        return False
    if pipeline_status is not None and _status_value(pipeline_status) in _CLOSED_PIPELINE:
        return False
    if job_status is not None and _status_value(job_status) != "ACTIVE":
        return False
    if interview.status == InterviewStatus.COMPLETED:
        return True
    now = now or datetime.utcnow()
    return bool(
        interview.status in CONFIRMED_INTERVIEW_STATUSES
        and confirmation_status(interview) == CandidateConfirmationStatus.CONFIRMED.value
        and getattr(interview, "scheduled_at", None)
        and interview.scheduled_at < now
    )


def needs_interview_scheduling(entry_status, pair_interviews, job_status=None) -> bool:
    """TRUE while the recruiter still needs to get this candidate an interview:
    candidate said yes (INTERESTED), no open/scheduled interview exists for the
    pair yet, and the job is still active."""
    if _status_value(entry_status) != "INTERESTED":
        return False
    if job_status is not None and _status_value(job_status) != "ACTIVE":
        return False
    return not any(i.status in OPEN_INTERVIEW_STATUSES for i in (pair_interviews or []))
