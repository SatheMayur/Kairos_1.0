"""Backend eligibility guard for AUTOMATED outreach.

Every automated send (bulk initial contact, follow-up cadence, scheduler runs)
must pass this guard — the frontend cannot bypass it because it runs inside the
sending services themselves. An explicit single-candidate HR action
(contact_candidate_now) intentionally stays outside it: that is a human
decision, recorded as such.

Born from the KEYUR PATIL incident (2026-07-10): a never-evaluated (score-0
placeholder) live-import entry was auto-shortlisted and auto-messaged for a job
whose salary budget he exceeded, with no relationship type and a wrong-channel
history line.
"""
from datetime import datetime
from typing import Optional

from app.models.candidate import Candidate
from app.models.job import Job, JobStatus
from app.models.shortlist import ShortlistEntry
from app.services.shortlist_rules import evaluate_candidate_for_job
from app.utils.logging import get_logger

logger = get_logger(__name__)

# Relationship types that permit automation. Legacy rows (NULL) and anything
# unrecognised require HR review first — never invent a provenance.
VALID_RELATIONSHIPS = frozenset({
    "APPLIED", "SOURCED", "MANUALLY_ASSIGNED", "AI_RECOMMENDED",
})

# Rule-check name → blocked-reason code (first FAILing mandatory/relevance gate).
_CHECK_TO_REASON = {
    "location": "LOCATION_MISMATCH",
    "salary": "SALARY_OUT_OF_RANGE",
    "experience": "EXPERIENCE_MISMATCH",
    "designation": "DESIGNATION_MISMATCH",
    "skills": "NO_RELEVANT_SKILL",
}


def auto_outreach_block_reason(
    entry: ShortlistEntry, candidate: Optional[Candidate], job: Optional[Job],
) -> Optional[str]:
    """Reason code why this entry must NOT be auto-messaged; None = allowed.

    Runs the deterministic rule engine fresh — a stale or missing stored score
    can neither allow nor block anything (score 0 placeholders included).
    """
    if job is None or job.status != JobStatus.ACTIVE:
        return "JOB_INACTIVE"
    if candidate is None:
        return "CANDIDATE_INACTIVE"
    if (entry.relationship_type or "") not in VALID_RELATIONSHIPS:
        return "RELATIONSHIP_TYPE_MISSING"

    from app.services.data_quality import is_reachable
    if not is_reachable(candidate):
        return "CONTACT_NOT_AVAILABLE"

    rules = evaluate_candidate_for_job(candidate, job)
    if rules.outcome == "JOB_CONFIG_INCOMPLETE":
        return "JOB_CONFIGURATION_INCOMPLETE"
    if rules.outcome == "NOT_ELIGIBLE":
        for name, code in _CHECK_TO_REASON.items():
            if rules.checks.get(name, {}).get("status") == "FAIL":
                return code
        return "NOT_ELIGIBLE"
    if rules.outcome == "NEEDS_REVIEW":
        return "NEEDS_HR_REVIEW"
    return None


def record_block(entry: ShortlistEntry, reason: str, *, context: str) -> None:
    """Persist the blocked reason on the entry (audit; visible to HR).

    Additive JSON on score_breakdown — no schema change, no status change; the
    candidate stays exactly where they are for HR review.
    """
    bd = dict(entry.score_breakdown or {})
    bd["outreach_blocked"] = {
        "reason": reason,
        "context": context,
        "at": datetime.utcnow().isoformat(),
    }
    entry.score_breakdown = bd
    logger.info("Auto-outreach BLOCKED [%s]: entry=%d candidate=%d job=%d reason=%s",
                context, entry.id, entry.candidate_id, entry.job_id, reason)
