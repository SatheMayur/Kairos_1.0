"""Conversation — per candidate+job WhatsApp thread memory for the Conversation Agent.

Stores the running message history and the facts collected so far (CTC, notice
period, location, availability) so the agent reasons over the whole conversation
instead of treating each reply in isolation.
"""
from datetime import datetime
from typing import Optional
from sqlalchemy import Integer, String, DateTime, Boolean, JSON, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class Conversation(Base):
    __tablename__ = "conversation"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    candidate_id: Mapped[int] = mapped_column(Integer, ForeignKey("candidates.id"), index=True)
    job_id: Mapped[int] = mapped_column(Integer, ForeignKey("jobs.id"), index=True)

    # Facts gathered from the candidate: expected_ctc, current_ctc, notice_period, location, availability
    collected: Mapped[Optional[dict]] = mapped_column(JSON, default=dict)
    # Running thread: [{dir: "in"|"out", text: str, ts: iso}] (capped to recent turns)
    history: Mapped[Optional[list]] = mapped_column(JSON, default=list)

    status: Mapped[str] = mapped_column(String(24), default="ACTIVE")  # ACTIVE/SCHEDULING/SCHEDULED/NOT_INTERESTED/NEEDS_HUMAN/CLOSED
    last_intent: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    needs_human: Mapped[bool] = mapped_column(Boolean, default=False)

    # ── Ownership (conversation-intelligence layer) ─────────────────────────
    # Who runs this thread. Changed ONLY via conversation_policy.transition() —
    # never assigned directly. NULL (legacy rows pre-backfill) reads as AI_OWNED.
    owner_mode: Mapped[Optional[str]] = mapped_column(
        String(16), default="AI_OWNED"
    )  # AI_OWNED/HUMAN_OWNED/SHARED_ASSIST/ESCALATED/CLOSED
    auto_reply_enabled: Mapped[Optional[bool]] = mapped_column(Boolean, default=True)
    # Optimistic lock: bumped on every ownership change. An AI reply queued
    # against version N is stale (and must not send) once the version moves.
    version: Mapped[Optional[int]] = mapped_column(Integer, default=0)

    human_takeover_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    taken_over_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    takeover_reason: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    last_human_activity_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # Recruiter veto on auto-handback: thread stays human until explicitly released.
    keep_human: Mapped[Optional[bool]] = mapped_column(Boolean, default=False)

    # Transient holds — they expire by timestamp comparison, no sweeper needed.
    ai_hold_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)      # recruiter has thread open
    typing_hold_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)  # recruiter is typing

    escalated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    escalated_reason: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    resolved_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    close_reason: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )
