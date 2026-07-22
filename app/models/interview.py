"""Interview model — scheduled interview slots."""
import enum
from datetime import datetime
from typing import Optional
from sqlalchemy import (
    Integer, String, Text, DateTime, ForeignKey, Enum as SAEnum, Boolean,
    event, insert,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm.attributes import get_history
from app.database import Base


class InterviewRound(str, enum.Enum):
    SCREENING = "SCREENING"
    FACE_TO_FACE = "FACE_TO_FACE"
    TECHNICAL = "TECHNICAL"
    HR = "HR"
    FINAL = "FINAL"


class InterviewStatus(str, enum.Enum):
    DRAFT = "DRAFT"
    PROPOSED = "PROPOSED"       # slots sent to candidate
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    CONFIRMED = "CONFIRMED"     # candidate picked a slot
    RESCHEDULE_REQUESTED = "RESCHEDULE_REQUESTED"
    CANCELLED = "CANCELLED"
    RESCHEDULED = "RESCHEDULED"  # legacy open-reschedule state
    RESCHEDULED_CONFIRMED = "RESCHEDULED_CONFIRMED"
    COMPLETED = "COMPLETED"
    DECLINED = "DECLINED"
    NO_SHOW = "NO_SHOW"
    EXPIRED = "EXPIRED"


class CandidateConfirmationStatus(str, enum.Enum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    DECLINED = "DECLINED"
    RESCHEDULE_REQUESTED = "RESCHEDULE_REQUESTED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


class Interview(Base):
    __tablename__ = "interviews"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    candidate_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("candidates.id"), nullable=False, index=True
    )
    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("jobs.id"), nullable=False, index=True)

    round: Mapped[InterviewRound] = mapped_column(
        SAEnum(InterviewRound), default=InterviewRound.FACE_TO_FACE
    )
    status: Mapped[InterviewStatus] = mapped_column(
        SAEnum(InterviewStatus), default=InterviewStatus.PROPOSED, nullable=False
    )
    candidate_confirmation_status: Mapped[str] = mapped_column(
        String(32), default=CandidateConfirmationStatus.PENDING.value, nullable=False
    )

    scheduled_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    proposed_start_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    proposed_end_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    proposed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    declined_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    expired_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    no_show_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    reschedule_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    outcome_requested_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    duration_minutes: Mapped[int] = mapped_column(Integer, default=30)
    interviewer_name: Mapped[Optional[str]] = mapped_column(String(255))
    interviewer_email: Mapped[Optional[str]] = mapped_column(String(255))
    meet_link: Mapped[Optional[str]] = mapped_column(String(512))
    location: Mapped[Optional[str]] = mapped_column(String(512))  # in-person office address
    confirmation_token: Mapped[Optional[str]] = mapped_column(String(128), index=True)
    proposed_slots: Mapped[Optional[str]] = mapped_column(Text)  # JSON list of ISO datetimes
    confirmation_attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    last_confirmation_request_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    confirmation_message_id: Mapped[Optional[str]] = mapped_column(String(160))
    confirmation_source: Mapped[Optional[str]] = mapped_column(String(40))
    candidate_response_text: Mapped[Optional[str]] = mapped_column(Text)
    candidate_response_timestamp: Mapped[Optional[datetime]] = mapped_column(DateTime)
    message_delivery_status: Mapped[Optional[str]] = mapped_column(String(40))
    calendar_event_id: Mapped[Optional[str]] = mapped_column(String(160))
    attendance_marked: Mapped[Optional[bool]] = mapped_column(Boolean)

    reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    # Recruiter's submitted result (HIRED / NEXT_ROUND / REJECTED / NO_SHOW).
    # NULL = outcome not yet logged — the workflow fact "action still pending";
    # status alone can't express this because COMPLETED is terminal.
    outcome: Mapped[Optional[str]] = mapped_column(String(20))

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    def __repr__(self) -> str:
        return (
            f"<Interview id={self.id} round={self.round} "
            f"candidate={self.candidate_id} status={self.status}>"
        )


class InterviewStatusHistory(Base):
    __tablename__ = "interview_status_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    interview_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("interviews.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_status: Mapped[Optional[InterviewStatus]] = mapped_column(
        SAEnum(InterviewStatus), nullable=True
    )
    to_status: Mapped[InterviewStatus] = mapped_column(
        SAEnum(InterviewStatus), nullable=False
    )
    from_candidate_confirmation_status: Mapped[Optional[str]] = mapped_column(String(32))
    to_candidate_confirmation_status: Mapped[Optional[str]] = mapped_column(String(32))
    changed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    actor: Mapped[Optional[str]] = mapped_column(String(100), default="SYSTEM", nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source_message_id: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)


def _confirmation_value(target: Interview) -> str:
    return (
        target.candidate_confirmation_status
        or CandidateConfirmationStatus.PENDING.value
    )


@event.listens_for(Interview, "after_insert")
def interview_after_insert(mapper, connection, target):
    connection.execute(
        insert(InterviewStatusHistory).values(
            interview_id=target.id,
            from_status=None,
            to_status=target.status,
            from_candidate_confirmation_status=None,
            to_candidate_confirmation_status=_confirmation_value(target),
            actor=getattr(target, "_change_actor", "SYSTEM"),
            reason=getattr(target, "_change_reason", "Created interview"),
            source_message_id=getattr(target, "_change_source_message_id", None),
            changed_at=datetime.utcnow(),
        )
    )


@event.listens_for(Interview, "before_update")
def interview_before_update(mapper, connection, target):
    status_history = get_history(target, "status")
    confirmation_history = get_history(target, "candidate_confirmation_status")
    if not (status_history.has_changes() or confirmation_history.has_changes()):
        return

    old_status = status_history.deleted[0] if status_history.deleted else target.status
    new_status = status_history.added[0] if status_history.added else target.status
    old_confirmation = (
        confirmation_history.deleted[0]
        if confirmation_history.deleted
        else _confirmation_value(target)
    )
    new_confirmation = (
        confirmation_history.added[0]
        if confirmation_history.added
        else _confirmation_value(target)
    )
    if old_status == new_status and old_confirmation == new_confirmation:
        return

    connection.execute(
        insert(InterviewStatusHistory).values(
            interview_id=target.id,
            from_status=old_status,
            to_status=new_status,
            from_candidate_confirmation_status=old_confirmation,
            to_candidate_confirmation_status=new_confirmation,
            actor=getattr(target, "_change_actor", "SYSTEM"),
            reason=getattr(target, "_change_reason", None),
            source_message_id=getattr(target, "_change_source_message_id", None),
            changed_at=datetime.utcnow(),
        )
    )
