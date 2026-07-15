"""Backend outreach guard: automation cannot message unvalidated candidates.

Covers the KEYUR PATIL incident class (2026-07-10): never-evaluated score-0
imports auto-shortlisted + auto-messaged, blank relationship, wrong-channel
history text.
"""
from datetime import datetime, timedelta

from sqlalchemy import select

from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job, JobStatus
from app.models.outreach import OutreachChannel, OutreachLog, OutreachStatus, OutreachType
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.services.outreach_guard import auto_outreach_block_reason
from app.services.auto_outreach import contact_job_entries


def _job(**over):
    base = dict(title="Electronic & Communication Engineer", location="Surat",
                salary_min=15000.0, salary_max=30000.0,
                skills=["PCB design", "Embedded systems", "Testing"],
                status=JobStatus.ACTIVE)
    base.update(over)
    return Job(**base)


def _cand(**over):
    base = dict(name="Guard Test", phone="+919812347001", whatsapp="+919812347001",
                source=CandidateSource.APNA, location="Surat",
                expected_salary=25000.0, experience_years=2.0,
                current_role="Electronics Engineer",
                skills=["PCB designing", "Embedded systems"])
    base.update(over)
    return Candidate(**base)


def _entry(cand, job, **over):
    base = dict(candidate_id=cand.id, job_id=job.id, score=0.0,
                status=ShortlistStatus.SHORTLISTED, relationship_type="SOURCED")
    base.update(over)
    return ShortlistEntry(**base)


# ── Unit: block reasons ───────────────────────────────────────────────────────

def test_keyur_patil_case_is_blocked():
    """Salary over budget → SALARY_OUT_OF_RANGE, whatever the stored score says."""
    job, cand = _job(), _cand(expected_salary=32000.0)
    cand.id, job.id = 1, 1
    e = _entry(cand, job)
    assert auto_outreach_block_reason(e, cand, job) == "SALARY_OUT_OF_RANGE"


def test_missing_relationship_blocks():
    job, cand = _job(), _cand()
    cand.id, job.id = 1, 1
    e = _entry(cand, job, relationship_type=None)
    assert auto_outreach_block_reason(e, cand, job) == "RELATIONSHIP_TYPE_MISSING"


def test_inactive_job_blocks():
    job, cand = _job(status=JobStatus.PAUSED), _cand()
    cand.id, job.id = 1, 1
    assert auto_outreach_block_reason(_entry(cand, job), cand, job) == "JOB_INACTIVE"


def test_incomplete_job_config_blocks():
    job, cand = _job(salary_max=None), _cand()
    cand.id, job.id = 1, 1
    assert auto_outreach_block_reason(_entry(cand, job), cand, job) == "JOB_CONFIGURATION_INCOMPLETE"


def test_location_and_skill_and_designation_blocks():
    job = _job(); job.id = 1
    c1 = _cand(location="Hyderabad"); c1.id = 1
    assert auto_outreach_block_reason(_entry(c1, job), c1, job) == "LOCATION_MISMATCH"
    c2 = _cand(skills=["Management", "Communication"]); c2.id = 2
    assert auto_outreach_block_reason(_entry(c2, job), c2, job) == "NO_RELEVANT_SKILL"
    c3 = _cand(current_role="Graphic Designer"); c3.id = 3
    assert auto_outreach_block_reason(_entry(c3, job), c3, job) == "DESIGNATION_MISMATCH"


def test_missing_data_needs_review_not_send():
    job = _job(); job.id = 1
    c = _cand(expected_salary=None); c.id = 1
    assert auto_outreach_block_reason(_entry(c, job), c, job) == "NEEDS_HR_REVIEW"


def test_no_contact_blocks():
    job = _job(); job.id = 1
    c = _cand(phone=None, whatsapp=None, email=None); c.id = 1
    assert auto_outreach_block_reason(_entry(c, job), c, job) == "CONTACT_NOT_AVAILABLE"


def test_fully_eligible_passes():
    job, cand = _job(), _cand()
    cand.id, job.id = 1, 1
    assert auto_outreach_block_reason(_entry(cand, job), cand, job) is None


# ── Integration: bulk contact refuses blocked entries, sends eligible ─────────

async def test_bulk_contact_blocks_and_records_reason(db_session):
    job = _job()
    good = _cand(name="Eligible One", phone="+919812347010", whatsapp="+919812347010")
    over_budget = _cand(name="Over Budget", phone="+919812347011",
                        whatsapp="+919812347011", expected_salary=50000.0)
    legacy = _cand(name="Legacy Link", phone="+919812347012", whatsapp="+919812347012")
    db_session.add_all([job, good, over_budget, legacy])
    await db_session.flush()
    e_good = _entry(good, job)
    e_over = _entry(over_budget, job)
    e_legacy = _entry(legacy, job, relationship_type=None)
    db_session.add_all([e_good, e_over, e_legacy])
    await db_session.flush()

    summary = await contact_job_entries(db_session, job, [e_good, e_over, e_legacy])

    assert summary["blocked"] == {"SALARY_OUT_OF_RANGE": 1, "RELATIONSHIP_TYPE_MISSING": 1}
    assert summary["sent"] == 1 and summary["contacted"] == 1
    assert e_good.status == ShortlistStatus.CONTACTED
    # Blocked entries: status untouched, reason recorded for HR.
    assert e_over.status == ShortlistStatus.SHORTLISTED
    assert e_over.score_breakdown["outreach_blocked"]["reason"] == "SALARY_OUT_OF_RANGE"
    assert e_legacy.score_breakdown["outreach_blocked"]["reason"] == "RELATIONSHIP_TYPE_MISSING"
    # No outreach rows for blocked candidates.
    logs = (await db_session.execute(select(OutreachLog))).scalars().all()
    assert {l.candidate_id for l in logs} == {good.id}


async def test_history_reason_uses_actual_channel(db_session):
    """EMAIL requested, candidate has no email → WhatsApp used → history must
    say WHATSAPP (the 10-Jul record said EMAIL)."""
    from app.models.shortlist import ShortlistStatusHistory
    job = _job()
    cand = _cand(name="No Email WA", email=None)
    db_session.add_all([job, cand])
    await db_session.flush()
    entry = _entry(cand, job)
    db_session.add(entry)
    await db_session.flush()

    await contact_job_entries(db_session, job, [entry], channel=OutreachChannel.EMAIL)
    await db_session.flush()

    assert entry.status == ShortlistStatus.CONTACTED
    hist = (await db_session.execute(
        select(ShortlistStatusHistory).where(
            ShortlistStatusHistory.shortlist_entry_id == entry.id,
            ShortlistStatusHistory.to_status == ShortlistStatus.CONTACTED)
    )).scalars().all()
    assert hist and "via WHATSAPP" in hist[-1].reason
    assert "via EMAIL" not in hist[-1].reason


async def test_followup_blocked_for_legacy_relationship(db_session):
    """Follow-up cadence refuses a CONTACTED legacy entry with no provenance."""
    from app.services.followup import send_followups
    job = _job()
    cand = _cand(name="Legacy Contacted", email="legacy@test.in")
    db_session.add_all([job, cand])
    await db_session.flush()
    entry = _entry(cand, job, status=ShortlistStatus.CONTACTED, relationship_type=None)
    db_session.add(entry)
    db_session.add(OutreachLog(
        candidate_id=cand.id, job_id=job.id, channel=OutreachChannel.WHATSAPP,
        outreach_type=OutreachType.INITIAL_CONTACT, message="hi",
        status=OutreachStatus.SENT, attempt_number=1,
        sent_at=datetime.utcnow() - timedelta(hours=30),
    ))
    await db_session.flush()

    summary = await send_followups(db_session)
    assert summary["followup1_sent"] == 0
    assert summary["blocked"].get("RELATIONSHIP_TYPE_MISSING") == 1
    assert entry.score_breakdown["outreach_blocked"]["context"] == "followup_cadence"


async def test_import_no_longer_auto_shortlists_ineligible(db_session):
    """Live-import path: rules decide the landing status now."""
    from app.services.sourcing import _import_without_score
    job = _job()
    keyur_like = _cand(name="Import Over Budget", expected_salary=32000.0)
    eligible = _cand(name="Import Eligible", phone="+919812347020",
                     whatsapp="+919812347020")
    db_session.add_all([job, keyur_like, eligible])
    await db_session.flush()

    e1 = await _import_without_score(keyur_like, job, db_session)
    e2 = await _import_without_score(eligible, job, db_session)
    assert e1.status == ShortlistStatus.PENDING          # HR review, not auto-shortlist
    assert e1.score_breakdown["rules"]["outcome"] == "NOT_ELIGIBLE"
    assert e2.status == ShortlistStatus.SHORTLISTED
    assert e2.score_breakdown["rules"]["outcome"] == "SHORTLIST"


async def test_reconciliation_report_read_only(client, db_session):
    job = _job()
    cand = _cand(name="Recon Case", email=None)
    db_session.add_all([job, cand])
    await db_session.flush()
    db_session.add(_entry(cand, job, status=ShortlistStatus.CONTACTED,
                          relationship_type=None))
    await db_session.flush()

    r = await client.get("/api/v1/analytics/outreach-reconciliation")
    assert r.status_code == 200
    body = r.json()
    assert body["read_only"] is True
    assert body["counts"]["score0_but_shortlisted_or_contacted"] >= 1
    assert body["counts"]["relationship_type_missing"] >= 1
    assert body["counts"]["contacted_without_successful_send"] >= 1
