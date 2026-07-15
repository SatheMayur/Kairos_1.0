"""ShortlistEntry — links a Candidate to a Job with a score and pipeline status."""
import enum
from datetime import datetime
from typing import Optional
from sqlalchemy import (
    Integer, Float, DateTime, ForeignKey, Enum as SAEnum, JSON, Text, UniqueConstraint,
    String, inspect, event, insert
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm.attributes import get_history
from app.database import Base


class RelationshipType(str, enum.Enum):
    """HOW a candidate got linked to a job — provenance, separate from pipeline status.

    Stored as a plain VARCHAR (not a DB enum) so adding values never needs a
    migration. NULL on rows created before this field existed.
    """
    APPLIED = "APPLIED"                      # candidate applied / messaged in themselves
    SOURCED = "SOURCED"                      # pulled from a portal search for this job
    MANUALLY_ASSIGNED = "MANUALLY_ASSIGNED"  # HR linked them deliberately
    AI_RECOMMENDED = "AI_RECOMMENDED"        # system suggested the match; needs HR confirmation


class ShortlistStatus(str, enum.Enum):
    PENDING = "PENDING"
    NEW_LEAD = "NEW_LEAD"
    CONTACTED = "CONTACTED"
    INTERESTED = "INTERESTED"
    RESUME_REQUESTED = "RESUME_REQUESTED"
    RESUME_RECEIVED = "RESUME_RECEIVED"
    DETAILS_REQUESTED = "DETAILS_REQUESTED"
    DETAILS_PENDING = "DETAILS_PENDING"
    DETAILS_RECEIVED = "DETAILS_RECEIVED"
    QUERY_PENDING = "QUERY_PENDING"
    SHORTLISTED = "SHORTLISTED"
    NOT_SUITABLE = "NOT_SUITABLE"
    INTERVIEW_PENDING = "INTERVIEW_PENDING"
    INTERVIEW_CONFIRMED = "INTERVIEW_CONFIRMED"
    INTERVIEW_COMPLETED = "INTERVIEW_COMPLETED"
    SELECTED = "SELECTED"
    REJECTED = "REJECTED"
    OFFER_SENT = "OFFER_SENT"
    JOINED = "JOINED"
    NOT_INTERESTED = "NOT_INTERESTED"
    NO_RESPONSE = "NO_RESPONSE"
    # Legacy fallbacks
    INTERVIEW_SCHEDULED = "INTERVIEW_SCHEDULED"
    HIRED = "HIRED"
    DROPPED = "DROPPED"


# How "advanced" a pipeline status is. Used to pick the best row when
# de-duplicating (most-advanced wins) and to decide safe status transitions
# (never auto-move a candidate backwards past review). Higher = further along.
STATUS_RANK: dict[ShortlistStatus, int] = {
    ShortlistStatus.HIRED: 9,
    ShortlistStatus.JOINED: 9,
    ShortlistStatus.SELECTED: 8,
    ShortlistStatus.OFFER_SENT: 8,
    ShortlistStatus.INTERVIEW_COMPLETED: 7,
    ShortlistStatus.INTERVIEW_SCHEDULED: 6,
    ShortlistStatus.INTERVIEW_CONFIRMED: 6,
    ShortlistStatus.INTERVIEW_PENDING: 6,
    ShortlistStatus.DETAILS_RECEIVED: 5,
    ShortlistStatus.DETAILS_PENDING: 4,
    ShortlistStatus.DETAILS_REQUESTED: 4,
    ShortlistStatus.RESUME_RECEIVED: 4,
    ShortlistStatus.RESUME_REQUESTED: 3,
    ShortlistStatus.INTERESTED: 3,
    ShortlistStatus.CONTACTED: 2,
    ShortlistStatus.SHORTLISTED: 2,
    ShortlistStatus.PENDING: 1,
    ShortlistStatus.NEW_LEAD: 1,
    ShortlistStatus.QUERY_PENDING: 1,
    ShortlistStatus.REJECTED: 0,
    ShortlistStatus.NOT_SUITABLE: 0,
    ShortlistStatus.NOT_INTERESTED: 0,
    ShortlistStatus.NO_RESPONSE: 0,
    ShortlistStatus.DROPPED: 0,
}

# Statuses past review that re-scoring must never silently move backwards.
ADVANCED_STATUSES = frozenset({
    ShortlistStatus.CONTACTED,
    ShortlistStatus.INTERESTED,
    ShortlistStatus.RESUME_REQUESTED,
    ShortlistStatus.RESUME_RECEIVED,
    ShortlistStatus.DETAILS_REQUESTED,
    ShortlistStatus.DETAILS_PENDING,
    ShortlistStatus.DETAILS_RECEIVED,
    ShortlistStatus.INTERVIEW_PENDING,
    ShortlistStatus.INTERVIEW_CONFIRMED,
    ShortlistStatus.INTERVIEW_SCHEDULED,
    ShortlistStatus.INTERVIEW_COMPLETED,
    ShortlistStatus.SELECTED,
    ShortlistStatus.OFFER_SENT,
    ShortlistStatus.JOINED,
    ShortlistStatus.HIRED,
})


# High-stakes outcomes that represent real hiring progress. They must never be
# reached by an API jump from an early stage — a candidate can't be SELECTED /
# OFFER_SENT / JOINED / HIRED without first having reached an interview stage.
# This blocks the audit's "PENDING → HIRED" fake-progress class while leaving
# every ordinary HR move (advance, reject, re-open a rejected candidate) free.
_OFFER_OR_HIRE = frozenset({
    ShortlistStatus.SELECTED, ShortlistStatus.OFFER_SENT,
    ShortlistStatus.JOINED, ShortlistStatus.HIRED,
})
_INTERVIEW_OR_LATER_RANK = 6  # STATUS_RANK of INTERVIEW_* and above


def validate_status_transition(current: "ShortlistStatus", target: "ShortlistStatus") -> str | None:
    """Return an error message if this transition is illegal, else None.

    Deliberately permissive — HR corrections (reject/re-open/advance) all pass.
    Only guards the one dangerous class: leaping to an offer/hire outcome without
    the candidate ever reaching an interview.
    """
    if current == target:
        return None
    if target in _OFFER_OR_HIRE and STATUS_RANK.get(current, 0) < _INTERVIEW_OR_LATER_RANK:
        return (f"Can't move a candidate to {target.value} from {current.value} — "
                f"they must reach an interview stage first.")
    return None


class ShortlistEntry(Base):
    __tablename__ = "shortlist"
    __table_args__ = (
        UniqueConstraint("candidate_id", "job_id", name="uq_shortlist_candidate_job"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("jobs.id"), nullable=False, index=True)
    candidate_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("candidates.id"), nullable=False, index=True
    )

    score: Mapped[float] = mapped_column(Float, default=0.0)          # 0–100
    score_breakdown: Mapped[Optional[dict]] = mapped_column(JSON)      # per-dimension scores
    recruiter_notes: Mapped[Optional[str]] = mapped_column(Text)

    # Provenance: how this candidate-job link came to exist (RelationshipType
    # values). Nullable — legacy rows predate the field.
    relationship_type: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    status: Mapped[ShortlistStatus] = mapped_column(
        SAEnum(ShortlistStatus), default=ShortlistStatus.PENDING, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    def __repr__(self) -> str:
        return (
            f"<ShortlistEntry id={self.id} job={self.job_id} "
            f"candidate={self.candidate_id} score={self.score:.1f} status={self.status}>"
        )


class ShortlistStatusHistory(Base):
    __tablename__ = "shortlist_status_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    shortlist_entry_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("shortlist.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_status: Mapped[Optional[ShortlistStatus]] = mapped_column(
        SAEnum(ShortlistStatus), nullable=True
    )
    to_status: Mapped[ShortlistStatus] = mapped_column(
        SAEnum(ShortlistStatus), nullable=False
    )
    changed_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    actor: Mapped[Optional[str]] = mapped_column(String(100), default="SYSTEM", nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    def __repr__(self) -> str:
        return (
            f"<ShortlistStatusHistory id={self.id} entry={self.shortlist_entry_id} "
            f"from={self.from_status} to={self.to_status} changed_at={self.changed_at}>"
        )


@event.listens_for(ShortlistEntry, "after_insert")
def receive_after_insert(mapper, connection, target):
    actor = getattr(target, "_change_actor", "SYSTEM")
    reason = getattr(target, "_change_reason", "Created entry")
    connection.execute(
        insert(ShortlistStatusHistory).values(
            shortlist_entry_id=target.id,
            from_status=None,
            to_status=target.status,
            actor=actor,
            reason=reason,
            changed_at=datetime.utcnow(),
        )
    )


@event.listens_for(ShortlistEntry, "before_update")
def receive_before_update(mapper, connection, target):
    # get_history(obj, key) — the documented, version-stable API. The former
    # inspect(target).attrs.status.history path hit "InstanceState.get_history()
    # missing 1 required positional argument: 'passive'" on some SQLAlchemy builds.
    history = get_history(target, "status")
    if history.has_changes():
        old_status = history.deleted[0] if history.deleted else None
        new_status = history.added[0] if history.added else None
        if old_status != new_status:
            actor = getattr(target, "_change_actor", "SYSTEM")
            reason = getattr(target, "_change_reason", None)
            connection.execute(
                insert(ShortlistStatusHistory).values(
                    shortlist_entry_id=target.id,
                    from_status=old_status,
                    to_status=new_status,
                    actor=actor,
                    reason=reason,
                    changed_at=datetime.utcnow(),
                )
            )

