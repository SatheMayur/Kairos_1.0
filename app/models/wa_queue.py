"""WhatsApp outgoing message queue — polled by the Baileys bridge every 3 s.

Just-in-time validation: every queued message carries job_id + candidate_id so
the poll endpoint can check the LIVE database state before handing it to the
bridge. Messages for closed/paused jobs or rejected/hired candidates are
CANCELLED at poll time — never sent.
"""
import enum
from datetime import datetime
from sqlalchemy import Integer, String, Text, DateTime, Boolean, Enum as SAEnum, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class WAQueueStatus(str, enum.Enum):
    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"  # killed by just-in-time validation (job closed, candidate rejected, etc.)


class WAQueue(Base):
    __tablename__ = "wa_queue"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[WAQueueStatus] = mapped_column(
        SAEnum(WAQueueStatus), default=WAQueueStatus.PENDING, nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    last_retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # WhatsApp delivery tracking — real receipts reported by the Baileys bridge.
    # Never inferred: delivered_at/read_at stay NULL until WhatsApp confirms.
    wa_msg_id: Mapped[str | None] = mapped_column(String(160), nullable=True, index=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # ── Just-in-time validation context ────────────────────────────────────────
    # Nullable so legacy rows (queued before this change) pass through safely.
    job_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("jobs.id"), nullable=True, index=True
    )
    candidate_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("candidates.id"), nullable=True, index=True
    )
    cancel_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ── Conversation ownership context (conversation-intelligence layer) ──────
    # origin: who authored this message. AI rows face the ownership pre-send
    # gate at poll time; HUMAN/SYSTEM rows only face the job/candidate checks.
    # NULL (legacy) reads as SYSTEM.
    origin: Mapped[str | None] = mapped_column(String(8), default="SYSTEM")  # AI|HUMAN|SYSTEM
    conversation_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("conversation.id"), nullable=True, index=True
    )
    # Conversation.version snapshotted BEFORE the AI started composing. If the
    # conversation moved on (takeover, handback), this no longer matches and the
    # row is stale — cancelled at the gate, never sent.
    conversation_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    requires_approval: Mapped[bool | None] = mapped_column(Boolean, default=False)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
