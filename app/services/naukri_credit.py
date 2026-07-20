"""Naukri credit protection: idempotency check + audit logging.

Rule: never spend a Resdex credit on a profile whose contact we already hold,
and never spend one without writing a NaukriCreditEvent row.
"""
from typing import Optional
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.candidate import Candidate
from app.models.naukri_credit_event import NaukriCreditEvent
from app.models.source_usage_transaction import SourceUsageTransaction
from app.utils.logging import get_logger

logger = get_logger(__name__)


def _credit_consumed_for_outcome(outcome: str) -> Optional[bool]:
    if outcome in {"UNLOCKED", "NO_CONTACT"}:
        return True
    if outcome == "SKIPPED_KNOWN":
        return False
    return None


def parse_uid(source_ref: Optional[str]) -> Optional[str]:
    """uniqueId from 'naukri:{uniqueId}:{key}' — the stable per-person part."""
    if not source_ref:
        return None
    parts = source_ref.split(":")
    return parts[1] if len(parts) >= 2 and parts[0].lower() == "naukri" and parts[1] else None


async def find_known_candidate(db: AsyncSession, source_ref: Optional[str]) -> Optional[Candidate]:
    """Candidate who already carries contact info for this Naukri profile.

    Matches on the uniqueId portion (the contact key rotates per search, so an
    exact source_ref match would miss re-searches of the same person).
    """
    uid = parse_uid(source_ref)
    if not uid:
        return None
    result = await db.execute(
        select(Candidate).where(Candidate.source_ref.like(f"naukri:{uid}:%"))
    )
    for cand in result.scalars().all():
        if cand.phone or cand.whatsapp or cand.email:
            return cand
    return None


async def log_credit_event(
    db: AsyncSession,
    *,
    source_ref: Optional[str],
    action_type: str,
    outcome: str,
    candidate_id: Optional[int] = None,
    job_id: Optional[int] = None,
    detail: Optional[str] = None,
) -> None:
    """Append one audit row. Never raises — auditing must not break sourcing."""
    try:
        uid = parse_uid(source_ref)
        db.add(NaukriCreditEvent(
            external_uid=uid,
            external_ref=(source_ref or "")[:512] or None,
            action_type=action_type,
            outcome=outcome,
            candidate_id=candidate_id,
            job_id=job_id,
            detail=(detail or "")[:2000] or None,
        ))
        failure_reason = (detail or "")[:2000] or None
        db.add(SourceUsageTransaction(
            source="NAUKRI",
            source_candidate_id=uid,
            internal_candidate_id=candidate_id,
            action_type=action_type,
            credit_consumed=_credit_consumed_for_outcome(outcome),
            import_status=outcome,
            duplicate_candidate_id=candidate_id if outcome == "SKIPPED_KNOWN" else None,
            failure_reason=failure_reason if outcome in {"FAILED", "TIMEOUT"} else None,
            import_batch_id=None,
            requested_by=None,
        ))
        await db.flush()
    except Exception as exc:
        logger.warning("naukri credit audit write failed (%s %s): %s", action_type, outcome, exc)
