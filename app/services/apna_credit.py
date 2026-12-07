"""Apna credit protection: reuse known contacts, cap daily spend, audit every unlock.

Rule (same as Naukri): never spend an Apna credit on a profile whose contact we
already hold, never spend past the daily budget, and never spend one without
writing a SourceUsageTransaction row.
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.candidate import Candidate
from app.models.source_usage_transaction import SourceUsageTransaction
from app.utils.logging import get_logger

logger = get_logger(__name__)

SOURCE = "APNA"
ACTION = "CONTACT_UNLOCK"
# Outcomes that are treated as a spent credit. NO_CONTACT counts: Apna may charge
# even when the response carries no phone, so the budget errs on the safe side.
_CONSUMED = {"UNLOCKED": True, "NO_CONTACT": True, "SKIPPED_KNOWN": False, "SKIPPED_BUDGET": False}


async def unlocks_spent_today(db: AsyncSession) -> int:
    start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    return int(await db.scalar(
        select(func.count()).select_from(SourceUsageTransaction).where(
            SourceUsageTransaction.source == SOURCE,
            SourceUsageTransaction.action_type == ACTION,
            SourceUsageTransaction.credit_consumed.is_(True),
            SourceUsageTransaction.requested_at >= start,
        )
    ) or 0)


async def plan_unlocks(
    db: AsyncSession, apna_ids: list[str], *, daily_budget: int,
) -> tuple[list[str], dict[str, dict]]:
    """Split locked Apna IDs into (ids worth paying for, contacts we already hold).

    Returns the IDs to unlock — capped by what is left of today's budget — and a
    map of id -> {"phone", "email"} for profiles already saved with a contact.
    """
    known: dict[str, dict] = {}
    if apna_ids:
        rows = await db.execute(
            select(Candidate).where(Candidate.source_ref.in_([f"apna:{i}" for i in apna_ids]))
        )
        for cand in rows.scalars().all():
            phone = cand.phone or cand.whatsapp
            if phone or cand.email:
                known[cand.source_ref.split(":", 1)[1]] = {"phone": phone, "email": cand.email}
    unknown = [i for i in apna_ids if i not in known]
    remaining = max(0, int(daily_budget) - await unlocks_spent_today(db))
    return unknown[:remaining], known


async def log_apna_unlock(
    db: AsyncSession, apna_id: str, outcome: str, *,
    job_id: Optional[int] = None, candidate_id: Optional[int] = None, detail: Optional[str] = None,
) -> None:
    """Append one audit row. Never raises — auditing must not break sourcing."""
    try:
        note = f"job={job_id}" + (f" {detail}" if detail else "")
        db.add(SourceUsageTransaction(
            source=SOURCE,
            source_candidate_id=str(apna_id),
            internal_candidate_id=candidate_id,
            action_type=ACTION,
            credit_consumed=_CONSUMED.get(outcome),
            import_status=outcome,
            failure_reason=note[:2000],
            completed_at=datetime.utcnow(),
        ))
        await db.flush()
    except Exception as exc:
        logger.warning("apna credit audit write failed (%s %s): %s", apna_id, outcome, exc)
