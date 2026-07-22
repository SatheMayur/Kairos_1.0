from datetime import datetime
from typing import Optional
from pydantic import BaseModel
from app.models.interview import (
    CandidateConfirmationStatus,
    InterviewRound,
    InterviewStatus,
)


class InterviewCreate(BaseModel):
    candidate_id: int
    job_id: int
    round: InterviewRound = InterviewRound.FACE_TO_FACE
    duration_minutes: int = 30
    interviewer_name: Optional[str] = None
    interviewer_email: Optional[str] = None
    proposed_slots: Optional[list[str]] = None  # ISO datetime strings


class InterviewUpdate(BaseModel):
    status: Optional[InterviewStatus] = None
    candidate_confirmation_status: Optional[CandidateConfirmationStatus] = None
    scheduled_at: Optional[datetime] = None
    meet_link: Optional[str] = None
    notes: Optional[str] = None
    reminder_sent: Optional[bool] = None


class InterviewRead(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    candidate_id: int
    job_id: int
    round: InterviewRound
    status: InterviewStatus
    candidate_confirmation_status: Optional[str] = None
    outcome: Optional[str] = None   # HIRED | NEXT_ROUND | REJECTED | NO_SHOW once logged
    scheduled_at: Optional[datetime]
    proposed_start_at: Optional[datetime] = None
    proposed_end_at: Optional[datetime] = None
    proposed_at: Optional[datetime] = None
    confirmed_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    declined_at: Optional[datetime] = None
    expired_at: Optional[datetime] = None
    no_show_at: Optional[datetime] = None
    reschedule_requested_at: Optional[datetime] = None
    outcome_requested_at: Optional[datetime] = None
    duration_minutes: int
    interviewer_name: Optional[str]
    interviewer_email: Optional[str]
    meet_link: Optional[str]
    location: Optional[str]
    confirmation_token: Optional[str]
    proposed_slots: Optional[str]
    confirmation_attempt_count: Optional[int] = 0
    last_confirmation_request_at: Optional[datetime] = None
    confirmation_message_id: Optional[str] = None
    confirmation_source: Optional[str] = None
    candidate_response_text: Optional[str] = None
    candidate_response_timestamp: Optional[datetime] = None
    message_delivery_status: Optional[str] = None
    calendar_event_id: Optional[str] = None
    attendance_marked: Optional[bool] = None
    reminder_sent: bool
    notes: Optional[str]
    created_at: datetime
    updated_at: datetime
