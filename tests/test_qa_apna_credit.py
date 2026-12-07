"""QA defect fixes: Apna contact unlocks must be reused, budgeted and audited.

All network calls are mocked — these tests never reach Apna.
"""
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job
from app.models.source_usage_transaction import SourceUsageTransaction
from app.services.apna_credit import log_apna_unlock, plan_unlocks
from app.services.app_settings import set_setting
from app.services.sourcing import source_candidates_for_job


@pytest.fixture(autouse=True)
def _use_mock_adapters(mock_adapters):
    yield


async def _spend(db, n, *, when=None):
    for i in range(n):
        db.add(SourceUsageTransaction(
            source="APNA", source_candidate_id=f"old-{i}-{when}", action_type="CONTACT_UNLOCK",
            credit_consumed=True, import_status="UNLOCKED",
            requested_at=when or datetime.utcnow()))
    await db.flush()


# ── Planning ─────────────────────────────────────────────────────────────────

async def test_profile_we_already_hold_a_phone_for_is_reused_not_unlocked(db_session):
    db_session.add(Candidate(name="Known Person", phone="+919876543210",
                             source=CandidateSource.APNA, source_ref="apna:A1"))
    await db_session.flush()

    to_unlock, known = await plan_unlocks(db_session, ["A1", "A2"], daily_budget=30)

    assert to_unlock == ["A2"]
    assert known["A1"]["phone"] == "+919876543210"


async def test_saved_profile_without_any_contact_is_still_unlocked(db_session):
    db_session.add(Candidate(name="No Contact", source=CandidateSource.APNA, source_ref="apna:A1"))
    await db_session.flush()
    to_unlock, known = await plan_unlocks(db_session, ["A1"], daily_budget=30)
    assert to_unlock == ["A1"] and known == {}


async def test_unlocks_stop_at_the_daily_budget(db_session):
    await _spend(db_session, 28)
    to_unlock, _ = await plan_unlocks(db_session, ["A1", "A2", "A3", "A4"], daily_budget=30)
    assert to_unlock == ["A1", "A2"]


async def test_budget_already_used_up_allows_no_unlocks(db_session):
    await _spend(db_session, 30)
    to_unlock, _ = await plan_unlocks(db_session, ["A1"], daily_budget=30)
    assert to_unlock == []


async def test_yesterdays_spend_does_not_count_against_today(db_session):
    await _spend(db_session, 30, when=datetime.utcnow() - timedelta(days=2))
    to_unlock, _ = await plan_unlocks(db_session, ["A1"], daily_budget=30)
    assert to_unlock == ["A1"]


# ── Audit ────────────────────────────────────────────────────────────────────

async def test_every_unlock_attempt_writes_an_audit_row(db_session):
    await log_apna_unlock(db_session, "A9", "UNLOCKED", job_id=3)
    row = (await db_session.execute(select(SourceUsageTransaction))).scalar_one()
    assert (row.source, row.source_candidate_id, row.action_type) == ("APNA", "A9", "CONTACT_UNLOCK")
    assert row.credit_consumed is True and row.import_status == "UNLOCKED"


# ── Wired into sourcing ──────────────────────────────────────────────────────

@pytest_asyncio.fixture
async def job(db_session):
    j = Job(title="HR Executive", company="K. Girdharlal International",
            skills=["HR", "Payroll"], experience_min=1.0, experience_max=3.0, location="Surat",
            salary_min=20000, salary_max=40000)
    db_session.add(j)
    await db_session.flush()
    return j


def _mock_apna(monkeypatch, calls):
    locked_profile = {"data": {"users": [{
        "candidateId": "live-123", "fullName": "Apna Locked Candidate",
        "skills": ["HR", "Payroll"], "totalExperienceInYears": 2.0,
        "location": {"cityName": "Surat"}, "currentSalary": 25000,
        "currentDesignation": "HR Executive",
    }], "count": 1}}

    async def fake_search_raw(self, **kwargs):
        return locked_profile

    async def fake_batch(self, ids, **kwargs):
        calls.append(("batch", list(ids)))
        return {}

    async def fake_single(self, apna_id, **kwargs):
        calls.append(("single", apna_id))
        return {}

    monkeypatch.setattr("app.adapters.apna.ApnaAdapter.search_raw", fake_search_raw)
    monkeypatch.setattr("app.adapters.apna.ApnaAdapter.unlock_candidates_batch", fake_batch)
    monkeypatch.setattr("app.adapters.apna.ApnaAdapter.unlock_candidate", fake_single)


async def test_sourcing_does_not_pay_again_for_a_profile_already_held(job, db_session, monkeypatch):
    await set_setting(db_session, "apna_token", "eyJtoken")
    db_session.add(Candidate(name="Apna Locked Candidate", phone="+919876543210",
                             email="held@example.com", source=CandidateSource.APNA,
                             source_ref="apna:live-123"))
    await db_session.flush()
    calls: list = []
    _mock_apna(monkeypatch, calls)

    await source_candidates_for_job(job, db_session)

    assert calls == []
    rows = (await db_session.execute(select(SourceUsageTransaction))).scalars().all()
    assert [r.import_status for r in rows if r.source_candidate_id == "live-123"] == ["SKIPPED_KNOWN"]


async def test_sourcing_audits_each_new_unlock(job, db_session, monkeypatch):
    await set_setting(db_session, "apna_token", "eyJtoken")
    calls: list = []
    _mock_apna(monkeypatch, calls)

    await source_candidates_for_job(job, db_session)

    assert ("batch", ["live-123"]) in calls
    rows = (await db_session.execute(
        select(SourceUsageTransaction).where(SourceUsageTransaction.source == "APNA"))).scalars().all()
    assert [r.source_candidate_id for r in rows] == ["live-123"]


async def test_sourcing_makes_no_unlock_calls_once_the_budget_is_spent(job, db_session, monkeypatch):
    from app.config import get_settings
    await set_setting(db_session, "apna_token", "eyJtoken")
    await _spend(db_session, get_settings().apna_daily_unlock_budget)
    calls: list = []
    _mock_apna(monkeypatch, calls)

    await source_candidates_for_job(job, db_session)

    assert calls == []
