"""Deterministic two-stage shortlisting rules — no LLM in the decision.

Stage 1 (mandatory): location AND salary. A candidate who fails either can
never be auto-shortlisted, whatever their score.
Stage 2 (relevance): experience, designation, fresher eligibility, >=1 real
skill matching the JD.

Every check returns PASS / FAIL / REVIEW with a plain-English reason. Missing
or implausible data is never silently passed OR failed — it goes to HR review.
The final outcome is one of:
  SHORTLIST            — all checks passed
  NOT_ELIGIBLE         — at least one check failed on confirmed evidence
  NEEDS_REVIEW         — no failure, but something is unconfirmed
  JOB_CONFIG_INCOMPLETE — the job lacks mandatory criteria; auto-shortlisting
                          is blocked until HR configures it
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from app.models.candidate import Candidate
from app.models.job import Job
from app.services.location_match import classify_location
from app.utils.roles import roles_match, is_fresher_title

RULE_VERSION = "1.0"

PASS, FAIL, REVIEW = "PASS", "FAIL", "REVIEW"

# Stored candidate salaries are supposed to be MONTHLY INR, but legacy data
# mixes annual figures and junk (observed range: 12 .. 2.6 billion). Values
# outside this window are treated as UNCONFIRMED, never converted by guesswork.
PLAUSIBLE_MONTHLY_MIN = 3_000
PLAUSIBLE_MONTHLY_MAX = 300_000

# Words too generic to count as a skill match on their own.
GENERIC_SKILL_WORDS = frozenset({
    "management", "work", "team", "teamwork", "communication", "company",
    "responsible", "hardworking", "hard working", "dedicated", "leadership",
    "computer", "basic", "ms office", "english", "hindi", "gujarati",
    "time management", "problem solving",
})


@dataclass
class RuleResult:
    outcome: str
    reasons: list[str] = field(default_factory=list)
    checks: dict = field(default_factory=dict)
    rule_version: str = RULE_VERSION

    def as_dict(self) -> dict:
        return {
            "outcome": self.outcome,
            "reasons": self.reasons,
            "checks": self.checks,
            "rule_version": self.rule_version,
        }


def _check(status: str, reason: str, **extra) -> dict:
    return {"status": status, "reason": reason, **extra}


def job_config_problems(job: Job) -> list[str]:
    """Mandatory criteria the job must define before auto-shortlisting."""
    problems = []
    if not (job.location or "").strip():
        problems.append("Job has no work location configured")
    if job.salary_max is None:
        problems.append("Job has no maximum salary configured")
    return problems


def _location_check(candidate: Candidate, job: Job) -> dict:
    status = classify_location(
        candidate.location, job.location, relocate_text=candidate.raw_profile)
    if status in ("local", "nearby", "any"):
        return _check(PASS, f"Location matched: {candidate.location or job.location} ({status})",
                      classification=status)
    if status == "relocate":
        return _check(PASS, "Candidate explicitly willing to relocate", classification=status)
    if status == "missing":
        return _check(REVIEW, "Location not confirmed", classification=status)
    return _check(FAIL,
                  f"Location mismatch: {candidate.location}; job requires {job.location}",
                  classification=status)


def _salary_check(candidate: Candidate, job: Job) -> dict:
    expected = candidate.expected_salary
    if expected is None or expected <= 0:
        return _check(REVIEW, "Salary not available")
    if not (PLAUSIBLE_MONTHLY_MIN <= expected <= PLAUSIBLE_MONTHLY_MAX):
        # Legacy/junk value (annual figure or typo) — do NOT guess a conversion.
        return _check(REVIEW,
                      f"Salary not confirmed — stored value ₹{expected:,.0f} is not a "
                      f"plausible monthly figure")
    # Business rule (matches existing scoring): expectation must not exceed the
    # approved maximum; below-minimum does not make a candidate ineligible.
    if expected > job.salary_max:
        return _check(FAIL,
                      f"Salary above range: ₹{expected:,.0f}/mo; maximum ₹{job.salary_max:,.0f}/mo")
    note = ""
    if job.salary_min is not None and expected < job.salary_min:
        note = " (below the job minimum — kept eligible)"
    return _check(PASS,
                  f"Expected ₹{expected:,.0f}/mo within budget ₹{job.salary_max:,.0f}/mo{note}")


def _is_confirmed_fresher(candidate: Candidate) -> bool:
    """Fresher only on reliable evidence — never because experience is missing."""
    if candidate.experience_years is not None and float(candidate.experience_years) == 0.0:
        return True
    return is_fresher_title(candidate.current_role)


def _experience_check(candidate: Candidate, job: Job, fresher_relaxed: bool) -> dict:
    exp = candidate.experience_years
    if job.experience_min is None and job.experience_max is None:
        return _check(PASS, "Job defines no experience requirement")
    if fresher_relaxed:
        return _check(PASS, "Fresher — experience requirement relaxed (job allows freshers)")
    if exp is None:
        return _check(REVIEW, "Experience not available")
    lo = job.experience_min or 0.0
    if exp < lo:
        return _check(FAIL, f"Experience {exp:g}y below minimum {lo:g}y")
    if job.experience_max is not None and exp > job.experience_max:
        # Existing business rule: exceeding the maximum is not disqualifying.
        return _check(PASS,
                      f"Experience {exp:g}y above maximum {job.experience_max:g}y (allowed)")
    return _check(PASS, f"Experience {exp:g}y within "
                        f"{lo:g}–{job.experience_max if job.experience_max is not None else '∞'}y")


def _designation_check(candidate: Candidate, job: Job, fresher_relaxed: bool) -> dict:
    if fresher_relaxed:
        return _check(PASS, "Fresher — designation requirement relaxed (job allows freshers)")
    if not (candidate.current_role or "").strip():
        return _check(REVIEW, "Designation unclear (no confirmed designation)")
    if roles_match(candidate.current_role, job.title):
        return _check(PASS, f"Designation matched: {candidate.current_role}")
    return _check(FAIL,
                  f"Designation not relevant: {candidate.current_role} vs job {job.title}")


def _skill_check(candidate: Candidate, job: Job) -> dict:
    jd_skills = [s for s in (job.skills or []) if str(s).strip()]
    if not jd_skills:
        return _check(REVIEW, "Job has no required skills configured")
    cand_skills = [s for s in (candidate.skills or []) if str(s).strip()]
    if not cand_skills:
        return _check(REVIEW, "Candidate has no recorded skills")

    def usable(s: str) -> bool:
        return s.strip().lower() not in GENERIC_SKILL_WORDS

    matched, jd_low = [], [(j, j.strip().lower()) for j in jd_skills if usable(j)]
    if not jd_low:
        return _check(REVIEW, "Job skills are all generic terms — nothing to match on")
    def phrase_match(a: str, b: str) -> bool:
        if a == b:
            return True
        return (
            re.search(r"(?<![a-z0-9])" + re.escape(a) + r"(?![a-z0-9])", b) is not None
            or re.search(r"(?<![a-z0-9])" + re.escape(b) + r"(?![a-z0-9])", a) is not None
        )

    for cs in cand_skills:
        cl = cs.strip().lower()
        if not usable(cs):
            continue
        for j_orig, jl in jd_low:
            if phrase_match(cl, jl):
                matched.append(cs)
                break
    missing = [j for j, jl in jd_low if not any(
        phrase_match(m.strip().lower(), jl)
        for m in matched)]
    if matched:
        return _check(PASS, f"Skills matched ({len(matched)}): {', '.join(matched[:6])}",
                      matched_skills=matched[:15], missing_skills=missing[:15],
                      candidate_skill_source="profile", jd_skill_source="job.skills")
    return _check(FAIL, "No relevant skill matches the JD",
                  matched_skills=[], missing_skills=missing[:15])


def evaluate_candidate_for_job(candidate: Candidate, job: Job) -> RuleResult:
    """Run the deterministic two-stage evaluation. Pure function of stored data."""
    problems = job_config_problems(job)
    if problems:
        return RuleResult(outcome="JOB_CONFIG_INCOMPLETE",
                          reasons=problems,
                          checks={"job_config": _check(REVIEW, "; ".join(problems))})

    fresher_relaxed = bool(job.fresher_allowed) and _is_confirmed_fresher(candidate)

    checks = {
        # Stage 1 — mandatory (AND, never OR)
        "location": _location_check(candidate, job),
        "salary": _salary_check(candidate, job),
        # Stage 2 — relevance
        "experience": _experience_check(candidate, job, fresher_relaxed),
        "designation": _designation_check(candidate, job, fresher_relaxed),
        "skills": _skill_check(candidate, job),
    }
    # Informational: records whether relaxation applied (never PASS/FAIL gates).
    checks["fresher"] = _check(
        PASS,
        ("Confirmed fresher and job allows freshers — experience/designation relaxed"
         if fresher_relaxed else "No fresher relaxation applied"),
        job_allows_freshers=bool(job.fresher_allowed),
        confirmed_fresher=_is_confirmed_fresher(candidate),
    )

    gate_names = ["location", "salary", "experience", "designation", "skills"]
    failed = [n for n in gate_names if checks[n]["status"] == FAIL]
    review = [n for n in gate_names if checks[n]["status"] == REVIEW]

    reasons = [checks[n]["reason"] for n in gate_names]
    if failed:
        return RuleResult(outcome="NOT_ELIGIBLE", reasons=reasons, checks=checks)
    if review:
        return RuleResult(outcome="NEEDS_REVIEW", reasons=reasons, checks=checks)
    return RuleResult(outcome="SHORTLIST", reasons=reasons, checks=checks)
