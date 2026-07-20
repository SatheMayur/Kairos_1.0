"""Immutable source-usage ledger for paid external profile actions."""
from datetime import datetime
from typing import Optional
from uuid import uuid4

from sqlalchemy import Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class SourceUsageTransaction(Base):
    __tablename__ = "source_usage_transactions"

    transaction_id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid4())
    )
    source: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    source_candidate_id: Mapped[Optional[str]] = mapped_column(String(128), index=True)
    internal_candidate_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    action_type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    credit_consumed: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    import_status: Mapped[Optional[str]] = mapped_column(String(40), index=True)
    duplicate_candidate_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    failure_reason: Mapped[Optional[str]] = mapped_column(Text)
    import_batch_id: Mapped[Optional[str]] = mapped_column(String(80), index=True)
    requested_by: Mapped[Optional[str]] = mapped_column(String(120))
    requested_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)

    def __repr__(self) -> str:
        return (
            f"<SourceUsageTransaction id={self.transaction_id} "
            f"source={self.source} action={self.action_type}>"
        )
