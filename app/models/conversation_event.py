"""ConversationEvent — append-only audit ledger for the conversation-intelligence layer.

Every ownership change, hold, cancellation and AI send decision writes one row
here, in the SAME transaction as the change itself. The BI dashboard and the
"who took over when, and why" questions are answered from this table — never
from logs. Rows are never updated or deleted.
"""
from datetime import datetime
from typing import Optional
from sqlalchemy import Integer, String, Text, DateTime, JSON, ForeignKey, Index
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class ConversationEvent(Base):
    __tablename__ = "conversation_event"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("conversation.id"), index=True
    )

    # HUMAN_TAKEOVER | HANDBACK | MODE_CHANGE | HOLD_SET | AI_REPLY_SENT |
    # AI_REPLY_SUPPRESSED | AI_REPLY_CANCELLED | GATE_BLOCKED | CLOSED | REOPENED
    event_type: Mapped[str] = mapped_column(String(32), index=True)
    actor_type: Mapped[str] = mapped_column(String(12), default="SYSTEM")  # AI|RECRUITER|SYSTEM|CANDIDATE
    actor_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)  # RBAC username when RECRUITER

    from_mode: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    to_mode: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    payload: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


Index("ix_conv_event_conv_created", ConversationEvent.conversation_id, ConversationEvent.created_at)
