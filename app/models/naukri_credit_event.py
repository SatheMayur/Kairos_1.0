"""NaukriCreditEvent — audit record for every Naukri credit-consuming attempt.

Born from the 2026-07 credit-burn incident: 597 credits consumed with no durable
record of which profile was unlocked, when, for which job, or whether the data
was ever persisted. Every contact-unlock / resume-fetch attempt now writes one
row here BEFORE the outcome is known, then the outcome is recorded — so credits
can always be reconciled against saved candidates.
"""
from datetime import datetime
from typing import Optional
from sqlalchemy import String, Text, Integer, DateTime, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class CreditAction:
    CONTACT_UNLOCK = "CONTACT_UNLOCK"   # /jsprofile/contactdetails — 1 credit
    RESUME_FETCH = "RESUME_FETCH"       # resume via same endpoint — 1 credit


class CreditOutcome:
    UNLOCKED = "UNLOCKED"               # call succeeded, contact/resume returned (credit spent)
    NO_CONTACT = "NO_CONTACT"           # call succeeded but Naukri had no contact (credit likely spent)
    SKIPPED_KNOWN = "SKIPPED_KNOWN"     # idempotency: we already had this data — NO credit spent
    FAILED = "FAILED"                   # call errored (quota/session/HTTP) — credit unknown
    TIMEOUT = "TIMEOUT"                 # relay never answered — credit unknown


class NaukriCreditEvent(Base):
    __tablename__ = "naukri_credit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    # uniqueId part of "naukri:{uniqueId}:{key}" — stable per person, used for
    # repeat-access detection. The full ref's contact key rotates per search.
    external_uid: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    external_ref: Mapped[Optional[str]] = mapped_column(String(512))

    action_type: Mapped[str] = mapped_column(String(20), nullable=False)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)

    candidate_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("candidates.id"), nullable=True, index=True
    )
    job_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("jobs.id"), nullable=True, index=True
    )
    # Free text: error detail, caller name, masked candidate name, etc.
    detail: Mapped[Optional[str]] = mapped_column(Text)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)

    def __repr__(self) -> str:
        return (f"<NaukriCreditEvent id={self.id} uid={self.external_uid} "
                f"action={self.action_type} outcome={self.outcome}>")
