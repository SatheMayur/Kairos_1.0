"""Calendar-facing interview filters.

Screening calls are operational interview records, but the calendar should track
actual face-to-face interviews only.
"""
from __future__ import annotations

from app.models.interview import Interview, InterviewRound, InterviewStatus

FACE_TO_FACE_ROUNDS = {
    InterviewRound.FACE_TO_FACE,
    InterviewRound.HR,
    InterviewRound.FINAL,
}


def is_face_to_face_interview(interview: Interview) -> bool:
    return bool(
        interview.status == InterviewStatus.CONFIRMED
        and interview.scheduled_at
        and interview.round in FACE_TO_FACE_ROUNDS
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
