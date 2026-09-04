"""Sender-identity audit trail — additive only.

Neither table here modifies Candidate, Conversation, or ShortlistEntry in any
way; they exist purely to record what app.services.sender_identity decided
for each inbound message, and to queue anything that needs a recruiter's eyes.
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class SenderIdentityCheck(Base):
    """One row per inbound message classification — a full audit trail
    regardless of outcome, so every identity decision is traceable."""

    __tablename__ = "sender_identity_check"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    candidate_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("candidates.id"), nullable=True, index=True
    )
    conversation_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("conversation.id"), nullable=True, index=True
    )
    incoming_message_id: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    normalized_phone: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    profile_name: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    sender_type: Mapped[str] = mapped_column(String(32))
    identity_match_status: Mapped[str] = mapped_column(String(32))
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    signals: Mapped[Optional[list]] = mapped_column(JSON, default=list)
    automation_allowed: Mapped[bool] = mapped_column(Boolean, default=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class IdentityReview(Base):
    """Review queue — one row per conversation currently flagged for a
    recruiter to resolve. Never auto-resolved; nothing here ever deletes or
    unlinks a candidate/conversation on its own."""

    __tablename__ = "identity_review"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    candidate_id: Mapped[int] = mapped_column(Integer, ForeignKey("candidates.id"), index=True)
    conversation_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("conversation.id"), nullable=True, index=True
    )
    mismatch_reason: Mapped[str] = mapped_column(String(64))
    detected_business_name: Mapped[Optional[str]] = mapped_column(String(160), nullable=True)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    evidence: Mapped[Optional[list]] = mapped_column(JSON, default=list)
    review_status: Mapped[str] = mapped_column(String(24), default="OPEN")  # OPEN / RESOLVED
    resolution: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    reviewed_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )
