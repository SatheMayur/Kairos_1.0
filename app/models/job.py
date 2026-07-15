"""Job / Job Requisition model."""
import enum
from datetime import datetime
from typing import Optional
from sqlalchemy import String, Text, Integer, Float, DateTime, Boolean, Enum as SAEnum, JSON
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class JobStatus(str, enum.Enum):
    DRAFT = "DRAFT"
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    CLOSED = "CLOSED"


class DeactivationReason(str, enum.Enum):
    PAUSED = "PAUSED"
    CLOSED = "CLOSED"
    TESTING = "TESTING"
    NO_LONGER_NEEDED = "NO_LONGER_NEEDED"


ACTIVE_STATUSES = frozenset({JobStatus.ACTIVE})
NON_ACTIVE_STATUSES = frozenset({JobStatus.DRAFT, JobStatus.PAUSED, JobStatus.CLOSED})

DEACTIVATION_TO_STATUS = {
    DeactivationReason.PAUSED: JobStatus.PAUSED,
    DeactivationReason.CLOSED: JobStatus.CLOSED,
    DeactivationReason.TESTING: JobStatus.PAUSED,
    DeactivationReason.NO_LONGER_NEEDED: JobStatus.CLOSED,
}


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    company: Mapped[Optional[str]] = mapped_column(String(255))
    raw_jd: Mapped[Optional[str]] = mapped_column(Text)

    # Extracted fields from JD analysis
    skills: Mapped[Optional[list]] = mapped_column(JSON, default=list)
    experience_min: Mapped[Optional[float]] = mapped_column(Float)
    experience_max: Mapped[Optional[float]] = mapped_column(Float)
    salary_min: Mapped[Optional[float]] = mapped_column(Float)
    salary_max: Mapped[Optional[float]] = mapped_column(Float)
    location: Mapped[Optional[str]] = mapped_column(String(255))
    notice_period_days: Mapped[Optional[int]] = mapped_column(Integer)
    education: Mapped[Optional[str]] = mapped_column(String(255))
    job_type: Mapped[Optional[str]] = mapped_column(String(100))  # full-time / part-time / contract
    description: Mapped[Optional[str]] = mapped_column(Text)

    # Whether the JD explicitly allows freshers. True/False when confirmed (from
    # JD text or HR), NULL = not configured — rule-based shortlisting applies NO
    # fresher relaxation on NULL (missing data is never treated as permission).
    fresher_allowed: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)

    status: Mapped[JobStatus] = mapped_column(
        SAEnum(JobStatus), default=JobStatus.ACTIVE, nullable=False
    )
    deactivation_reason: Mapped[Optional[str]] = mapped_column(
        String(50), nullable=True, default=None
    )
    opened_at: Mapped[Optional[datetime]] = mapped_column(DateTime, default=datetime.utcnow)
    paused_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    reopened_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    deactivated_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    def activate(self) -> None:
        self.status = JobStatus.ACTIVE
        self.deactivation_reason = None
        self.deactivated_at = None
        self.reopened_at = datetime.utcnow()

    def deactivate(self, reason: DeactivationReason) -> None:
        now = datetime.utcnow()
        self.status = DEACTIVATION_TO_STATUS[reason]
        self.deactivation_reason = reason.value
        self.deactivated_at = now
        if reason in (DeactivationReason.CLOSED, DeactivationReason.NO_LONGER_NEEDED):
            self.closed_at = now
        else:
            self.paused_at = now

    def __repr__(self) -> str:
        return f"<Job id={self.id} title={self.title!r} status={self.status} active={self.is_active}>"
