"""Tests for the no-contact ingestion gate + cleanup.

Rule (owner): a candidate with no usable email and no usable phone/WhatsApp can
never be contacted, so they must not be added to the system — at import, at
sourcing, or via manual add. Existing ones can be cleaned up safely.
"""
import pytest

from app.adapters.base import RawCandidate
from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job
from app.api.import_csv import _run_import_pipeline
from app.services.data_quality import is_reachable_contact


def test_is_reachable_contact():
    assert is_reachable_contact(email="a@b.com")
    assert is_reachable_contact(phone="9876543210")
    assert is_reachable_contact(whatsapp="+91 98765 43210")
    # None of these are contactable:
    assert not is_reachable_contact()
    assert not is_reachable_contact(email="not-an-email", phone="NA")
    assert not is_reachable_contact(phone="123")           # too short
    assert not is_reachable_contact(phone="04012345678")   # landline-ish, not a mobile


def test_has_email_and_phone_requires_both():
    from app.services.data_quality import has_email_and_phone
    # Both present → ok
    assert has_email_and_phone(email="a@b.com", phone="9876543210")
    assert has_email_and_phone(email="a@b.com", whatsapp="+91 98765 43210")
    # Only one → not enough for sourcing
    assert not has_email_and_phone(email="a@b.com")            # no phone
    assert not has_email_and_phone(phone="9876543210")         # no email
    assert not has_email_and_phone(email="a@b.com", phone="NA")  # phone invalid
    assert not has_email_and_phone(email="bad", phone="9876543210")  # email invalid


@pytest.mark.asyncio
async def test_sourcing_requires_email_and_phone(db_session, mock_adapters):
    """Sourcing skips candidates missing either phone or email."""
    from app.models.job import Job
    from app.services.sourcing import source_candidates_for_job
    from app.adapters import registry as reg

    # A custom adapter returning three candidates: both / email-only / phone-only.
    class _Stub:
        async def search(self, **kw):
            return [
                RawCandidate(name="Both", source=CandidateSource.NAUKRI,
                             email="both@x.com", phone="9876543210", skills=["AutoCAD"]),
                RawCandidate(name="EmailOnly", source=CandidateSource.NAUKRI,
                             email="e@x.com", skills=["AutoCAD"]),
                RawCandidate(name="PhoneOnly", source=CandidateSource.NAUKRI,
                             phone="9876500000", skills=["AutoCAD"]),
            ]
    reg._registry = {"stub": _Stub()}
    try:
        job = Job(title="Design Engineer", company="KGL", skills=["AutoCAD"], location=None)
        db_session.add(job); await db_session.flush()
        await source_candidates_for_job(job, db_session)
        from sqlalchemy import select
        names = {c.name for c in (await db_session.execute(select(Candidate))).scalars().all()}
        assert "Both" in names
        assert "EmailOnly" not in names   # missing phone → not sourced
        assert "PhoneOnly" not in names   # missing email → not sourced
    finally:
        reg.reset_registry()


@pytest.mark.asyncio
async def test_live_import_skips_unreachable_and_ineligible_before_insert(db_session, monkeypatch):
    from sqlalchemy import select
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.services.sourcing import source_candidates_for_job_live_import_with_retry

    job = Job(
        title="Server",
        company="Bookends",
        location="Surat",
        salary_min=15000.0,
        salary_max=20000.0,
        experience_min=0.0,
        experience_max=2.0,
        skills=["customer service"],
        fresher_allowed=True,
    )
    db_session.add(job)
    await db_session.flush()

    raws = [
        RawCandidate(
            name="No Contact",
            source=CandidateSource.APNA,
            location="Surat",
            experience_years=0.0,
            skills=["customer service"],
        ),
        RawCandidate(
            name="Over Budget",
            source=CandidateSource.APNA,
            phone="9876543210",
            location="Surat",
            current_role="Server",
            expected_salary=30000.0,
            experience_years=1.0,
            skills=["customer service"],
        ),
        RawCandidate(
            name="Review Reachable",
            source=CandidateSource.APNA,
            phone="9876500000",
            location="Surat",
            experience_years=0.0,
            skills=["customer service"],
        ),
    ]

    async def fake_apna(*args, **kwargs):
        return raws

    monkeypatch.setattr("app.services.sourcing._source_from_apna_with_keywords", fake_apna)

    entries, _diag = await source_candidates_for_job_live_import_with_retry(
        job, db_session, limit=20, max_attempts=1, portals={"APNA"}, broaden_location=False
    )

    assert len(entries) == 1, diag
    assert entries[0].status == ShortlistStatus.PENDING
    candidate_names = {
        c.name for c in (await db_session.execute(select(Candidate))).scalars().all()
    }
    assert candidate_names == {"Review Reachable"}
    shortlist_count = len((await db_session.execute(select(ShortlistEntry))).scalars().all())
    assert shortlist_count == 1


@pytest.mark.asyncio
async def test_recruiter_apna_source_can_save_locked_profiles_for_review(db_session, monkeypatch):
    from sqlalchemy import select
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.services.sourcing import source_candidates_for_job_live_import_with_retry

    job = Job(
        title="Server",
        company="Bookends",
        location="Surat",
        salary_min=15000.0,
        salary_max=20000.0,
        experience_min=0.0,
        experience_max=2.0,
        skills=["customer service"],
        fresher_allowed=True,
    )
    db_session.add(job)
    await db_session.flush()

    raws = [
        RawCandidate(
            name="Locked Apna Match",
            source=CandidateSource.APNA,
            location="Surat",
            current_role="Server",
            experience_years=1.0,
            expected_salary=18000.0,
            skills=["customer service"],
            source_ref="apna-locked-1",
        )
    ]

    async def fake_apna(*args, **kwargs):
        return raws

    monkeypatch.setattr("app.services.sourcing._source_from_apna_with_keywords", fake_apna)

    entries, diag = await source_candidates_for_job_live_import_with_retry(
        job,
        db_session,
        limit=20,
        max_attempts=1,
        portals={"APNA"},
        broaden_location=False,
        allow_no_contact_pipeline=True,
    )

    assert len(entries) == 1, diag
    assert entries[0].status == ShortlistStatus.PENDING
    assert entries[0].score_breakdown["contact_gate"]["reason"] == "CONTACT_NOT_AVAILABLE"
    assert diag["skipped_by_reason"]["CONTACT_NOT_AVAILABLE"] == 1

    candidate_names = {
        c.name for c in (await db_session.execute(select(Candidate))).scalars().all()
    }
    assert candidate_names == {"Locked Apna Match"}
    shortlist_count = len((await db_session.execute(select(ShortlistEntry))).scalars().all())
    assert shortlist_count == 1


@pytest.mark.asyncio
async def test_apna_unlock_skips_visibly_ineligible_profiles(db_session, monkeypatch):
    from sqlalchemy import select
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.services.app_settings import set_setting
    from app.services.sourcing import source_candidates_for_job_live_import_with_retry

    job = Job(
        title="Server",
        company="Bookends",
        location="Surat",
        salary_min=15000.0,
        salary_max=20000.0,
        experience_min=0.0,
        experience_max=2.0,
        skills=["customer service"],
        fresher_allowed=True,
    )
    db_session.add(job)
    await db_session.flush()
    await set_setting(db_session, "apna_token", "eyJtoken")

    raw_response = {
        "data": {
            "searchId": "search-1",
            "baseQueryId": "base-1",
            "subQueryId": "sub-1",
            "users": [
                {
                    "candidateId": "over-budget",
                    "fullName": "Over Budget",
                    "currentDesignation": "Server",
                    "location": {"cityName": "Surat"},
                    "totalExperienceInYears": 1.0,
                    "currentSalary": 360000,
                    "skills": ["customer service"],
                },
                {
                    "candidateId": "review-candidate",
                    "fullName": "Review Candidate",
                    "location": {"cityName": "Surat"},
                    "totalExperienceInYears": 0.0,
                    "skills": ["customer service"],
                },
            ],
            "count": 2,
        }
    }
    requested_unlocks = {}

    async def fake_search_raw(self, **kwargs):
        return raw_response

    async def fake_unlock_batch(self, candidate_ids, **kwargs):
        requested_unlocks["ids"] = list(candidate_ids)
        return {
            "data": {
                "data": [
                    {
                        "candidate_id": "review-candidate",
                        "phone_number": "9876500000",
                    }
                ]
            }
        }

    async def fail_single_unlock(self, *args, **kwargs):
        raise AssertionError("single unlock should not be called")

    monkeypatch.setattr("app.adapters.apna.ApnaAdapter.search_raw", fake_search_raw)
    monkeypatch.setattr("app.adapters.apna.ApnaAdapter.unlock_candidates_batch", fake_unlock_batch)
    monkeypatch.setattr("app.adapters.apna.ApnaAdapter.unlock_candidate", fail_single_unlock)

    entries, _diag = await source_candidates_for_job_live_import_with_retry(
        job, db_session, limit=20, max_attempts=1, portals={"APNA"}, broaden_location=False
    )

    assert requested_unlocks["ids"] == ["review-candidate"]
    assert len(entries) == 1
    assert entries[0].status == ShortlistStatus.PENDING
    candidate_names = {
        c.name for c in (await db_session.execute(select(Candidate))).scalars().all()
    }
    assert candidate_names == {"Review Candidate"}
    shortlist_count = len((await db_session.execute(select(ShortlistEntry))).scalars().all())
    assert shortlist_count == 1


@pytest.mark.asyncio
async def test_import_skips_no_contact(db_session, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "imports_enabled", True)  # exercise the pipeline logic
    job = Job(title="Design Engineer", company="KGL")
    db_session.add(job); await db_session.flush()
    raws = [
        RawCandidate(name="HasPhone", source=CandidateSource.APNA, phone="9876543210", skills=["AutoCAD"]),
        RawCandidate(name="LockedApna", source=CandidateSource.APNA, skills=["AutoCAD"]),  # no contact
    ]
    res = await _run_import_pipeline(raws, job.id, auto_outreach=False, db=db_session)
    assert res.skipped_no_contact == 1
    assert res.inserted == 1
    from sqlalchemy import select
    names = {c.name for c in (await db_session.execute(select(Candidate))).scalars().all()}
    assert "HasPhone" in names
    assert "LockedApna" not in names          # never added


@pytest.mark.asyncio
async def test_imports_disabled_by_default(db_session):
    """CSV/Apna/batch imports are turned off — the pipeline refuses with 403."""
    from fastapi import HTTPException
    from app.api.import_csv import _run_import_pipeline
    job = Job(title="X", company="K"); db_session.add(job); await db_session.flush()
    raw = RawCandidate(name="Anyone", source=CandidateSource.NAUKRI,
                       email="a@b.com", phone="9876543210")
    with pytest.raises(HTTPException) as ei:
        await _run_import_pipeline([raw], job.id, auto_outreach=False, db=db_session)
    assert ei.value.status_code == 403
    assert "turned off" in ei.value.detail.lower()


@pytest.mark.asyncio
async def test_manual_add_no_contact_refused(client):
    r = await client.post("/api/v1/candidates", json={"name": "Ghost"})
    assert r.status_code == 422
    assert "contacted" in r.json()["detail"].lower()
    r2 = await client.post("/api/v1/candidates", json={"name": "Real", "phone": "9876543210"})
    assert r2.status_code == 201


@pytest.mark.asyncio
async def test_ingest_applicants(client, db_session):
    from app.models.job import Job
    job = Job(title="Design Engineer", company="KGL", skills=["AutoCAD"])
    db_session.add(job); await db_session.flush(); await db_session.commit()

    body = {"job_id": job.id, "applicants": [
        {"name": "Dev Saini", "phone": "9876543210", "source": "WORKINDIA",
         "current_role": "CAD Designer", "experience_years": 1.0},          # reachable (phone)
        {"name": "No Contact Guy", "source": "WORKINDIA"},                    # no contact → skipped
    ]}
    r = await client.post("/api/v1/candidates/ingest-applicants", json=body)
    assert r.status_code == 200
    d = r.json()
    assert d["added"] == 1
    assert d["skipped_no_contact"] == 1
    assert d["scored"] == 1          # the reachable one got scored against the job

    from sqlalchemy import select
    names = {c.name for c in (await db_session.execute(select(Candidate))).scalars().all()}
    assert "Dev Saini" in names
    assert "No Contact Guy" not in names


@pytest.mark.asyncio
async def test_ingest_applicants_dedupes(client, db_session):
    db_session.add(Candidate(name="Existing", email="dev@x.com", source=CandidateSource.WORKINDIA))
    await db_session.commit()
    body = {"applicants": [{"name": "Dev (again)", "email": "dev@x.com", "phone": "9876543210"}]}
    d = (await client.post("/api/v1/candidates/ingest-applicants", json=body)).json()
    assert d["duplicates"] == 1 and d["added"] == 0


@pytest.mark.asyncio
async def test_cleanup_no_contact_dry_run_then_confirm(client, db_session):
    db_session.add_all([
        Candidate(name="Ghost", source=CandidateSource.APNA),                       # no contact
        Candidate(name="Reachable", source=CandidateSource.NAUKRI, phone="9876543210"),
    ])
    await db_session.commit()

    dry = (await client.post("/api/v1/candidates/cleanup-no-contact")).json()
    assert dry["dry_run"] is True
    assert dry["would_remove"] == 1
    assert any(c["name"] == "Ghost" for c in dry["candidates"])

    done = (await client.post("/api/v1/candidates/cleanup-no-contact?confirm=true")).json()
    assert done["removed"] == 1

    from sqlalchemy import select
    names = {c.name for c in (await db_session.execute(select(Candidate))).scalars().all()}
    assert "Ghost" not in names
    assert "Reachable" in names
