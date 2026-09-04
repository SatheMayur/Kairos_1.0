"""Tests for the centralized auto-outreach service + on-add automation.

Rules under test:
  • Bulk/auto outreach contacts SHORTLISTED only (human-approved); PENDING is not
    auto-messaged, and PAUSED/CLOSED jobs are skipped.
  • An explicit single-candidate "Contact now" may include PENDING and ignores paused.
  • Unreachable candidates (no usable phone/email) are skipped, never messaged,
    and never flipped to CONTACTED.
  • A real send flips the entry to CONTACTED; re-running is idempotent.
"""
import pytest
from sqlalchemy import select

from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job
from app.models.resume_doc import ResumeDoc
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.models.outreach import OutreachChannel
from app.services.auto_outreach import contact_job_entries, contact_candidate_now


@pytest.fixture(autouse=True)
def _mock_delivery(monkeypatch):
    """Force the local mock send path: no Sheets queue (needs the google pkg, not
    installed in CI) and no SMTP password → _send_email returns a mock id (SENT).
    WhatsApp already mocks in development. Mirrors prod where delivery is real."""
    from app.config import get_settings
    s = get_settings()
    monkeypatch.setattr(s, "use_sheets_email_queue", False)
    monkeypatch.setattr(s, "smtp_password", "")
    monkeypatch.setattr(s, "app_env", "development")
    monkeypatch.setattr(s, "outreach_delay_seconds", 0)


async def _setup(db, *, reachable=True, status=ShortlistStatus.SHORTLISTED):
    # Rule-complete pair: bulk outreach now enforces the eligibility guard, so
    # the baseline fixture must genuinely pass location/salary/relevance rules.
    job = Job(title="Design Engineer", company="KGL", skills=["AutoCAD"],
              location="Surat", salary_min=15000, salary_max=30000)
    db.add(job); await db.flush()
    c = Candidate(
        name="Aarti", source=CandidateSource.NAUKRI, skills=["AutoCAD"],
        location="Surat", expected_salary=25000.0, experience_years=2.0,
        current_role="Design Engineer",
        phone="9876543210" if reachable else None,
        # A realistic address — example.com is a reserved domain that
        # send_outreach blocks as synthetic data (tests/test_outreach_safety.py).
        email="aarti.design@gmail.com" if reachable else None,
    )
    db.add(c); await db.flush()
    e = ShortlistEntry(job_id=job.id, candidate_id=c.id, score=85, status=status,
                       relationship_type="SOURCED")
    db.add(e); await db.flush()
    return job, c, e


@pytest.mark.asyncio
async def test_contact_job_entries_sends_and_marks_contacted(db_session):
    job, c, e = await _setup(db_session, reachable=True)
    res = await contact_job_entries(db_session, job, [e], channel=OutreachChannel.EMAIL)
    assert res["sent"] == 1
    assert res["contacted"] == 1
    assert e.status == ShortlistStatus.CONTACTED


@pytest.mark.asyncio
async def test_contact_job_entries_saves_resume_to_bank_after_approach(db_session, monkeypatch):
    import app.services.resume_capture as resume_capture

    async def fake_download(url):
        assert url == "https://apna.co/resumes/aarti.txt"
        text = (
            "Aarti Resume\n"
            "Email: aarti.design@gmail.com\n"
            "Phone: +91 98765 43210\n"
            "AutoCAD designer resume saved after approach.\n"
        )
        return {
            "ok": True,
            "file_bytes": text.encode("utf-8"),
            "filename": "aarti.txt",
            "content_type": "text/plain",
        }

    monkeypatch.setattr(resume_capture, "_download_resume_url", fake_download)

    job, c, e = await _setup(db_session, reachable=True)
    c.source = CandidateSource.APNA
    c.resume_url = "https://apna.co/resumes/aarti.txt"
    await db_session.flush()

    res = await contact_job_entries(db_session, job, [e], channel=OutreachChannel.EMAIL)
    assert res["contacted"] == 1
    assert res["resumes_saved"] == 1

    doc = (await db_session.execute(select(ResumeDoc))).scalar_one()
    assert doc.candidate_id == c.id
    assert doc.source == "APNA"
    assert "resume saved after approach" in doc.text
    assert doc.file_path.startswith("/static/resumes/")


@pytest.mark.asyncio
async def test_unreachable_is_skipped_not_contacted(db_session):
    job, c, e = await _setup(db_session, reachable=False)
    res = await contact_job_entries(db_session, job, [e], channel=OutreachChannel.EMAIL)
    assert res["sent"] == 0
    assert res["contacted"] == 0
    # The eligibility guard catches missing contact first, with a recorded reason.
    assert res["blocked"] == {"CONTACT_NOT_AVAILABLE": 1}
    # Must remain SHORTLISTED (surfaced in data-quality checks), never falsely contacted.
    assert e.status == ShortlistStatus.SHORTLISTED


@pytest.mark.asyncio
async def test_already_advanced_entry_is_not_recontacted(db_session):
    job, c, e = await _setup(db_session, reachable=True, status=ShortlistStatus.INTERVIEW_SCHEDULED)
    res = await contact_job_entries(db_session, job, [e], channel=OutreachChannel.EMAIL)
    assert res["sent"] == 0
    assert e.status == ShortlistStatus.INTERVIEW_SCHEDULED


@pytest.mark.asyncio
async def test_idempotent_second_run_contacts_nobody(db_session):
    job, c, e = await _setup(db_session, reachable=True)
    await contact_job_entries(db_session, job, [e], channel=OutreachChannel.EMAIL)
    # second pass — e is now CONTACTED, so it's no longer eligible
    res2 = await contact_job_entries(db_session, job, [e], channel=OutreachChannel.EMAIL)
    assert res2["sent"] == 0


@pytest.mark.asyncio
async def test_contact_candidate_now(db_session):
    job, c, e = await _setup(db_session, reachable=True)
    res = await contact_candidate_now(db_session, c.id)
    assert res["contacted"] == 1
    assert e.status == ShortlistStatus.CONTACTED


@pytest.mark.asyncio
async def test_contact_candidate_now_no_pipeline(db_session):
    c = Candidate(name="Loner", source=CandidateSource.MANUAL, phone="9876543210")
    db_session.add(c); await db_session.flush()
    res = await contact_candidate_now(db_session, c.id)
    assert res["reason"] == "no_open_pipeline_entry"


# ── API endpoints ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_pending_not_auto_contacted_by_default(db_session):
    """PENDING (AI-suggested, not reviewed) must NOT be auto-messaged in bulk."""
    job, c, e = await _setup(db_session, reachable=True, status=ShortlistStatus.PENDING)
    res = await contact_job_entries(db_session, job, [e], channel=OutreachChannel.EMAIL)
    assert res["sent"] == 0
    assert e.status == ShortlistStatus.PENDING


@pytest.mark.asyncio
async def test_paused_job_is_skipped(db_session):
    """A reachable SHORTLISTED candidate on a PAUSED job is not contacted."""
    from app.models.job import JobStatus
    job, c, e = await _setup(db_session, reachable=True, status=ShortlistStatus.SHORTLISTED)
    job.status = JobStatus.PAUSED
    await db_session.flush()
    res = await contact_job_entries(db_session, job, [e], channel=OutreachChannel.EMAIL)
    assert res.get("skipped_inactive_job") is True
    assert e.status == ShortlistStatus.SHORTLISTED


@pytest.mark.asyncio
async def test_contact_candidate_now_allows_pending_and_paused(db_session):
    """Explicit single-candidate contact may include PENDING and ignores paused."""
    from app.models.job import JobStatus
    job, c, e = await _setup(db_session, reachable=True, status=ShortlistStatus.PENDING)
    job.status = JobStatus.PAUSED
    await db_session.flush()
    res = await contact_candidate_now(db_session, c.id)
    assert res["contacted"] == 1
    assert e.status == ShortlistStatus.CONTACTED


@pytest.mark.asyncio
async def test_contact_all_for_job_endpoint(client, db_session):
    job, c, e = await _setup(db_session, reachable=True)
    await db_session.commit()
    r = await client.post(f"/api/v1/jobs/{job.id}/contact-all")
    assert r.status_code == 200
    assert r.json()["contacted"] == 1


# ── location gate (added after the 2026-07-07 Surat-job/Hyderabad-candidate leak) ──

async def _setup_located(db, cand_location, job_location="Surat"):
    job = Job(title="Admin Executive", company="KGL", skills=["Excel"],
              location=job_location, salary_min=12000, salary_max=25000)
    db.add(job); await db.flush()
    c = Candidate(
        name="Loc Test", source=CandidateSource.NAUKRI, skills=["Excel"],
        phone="9876543210", email="loc.test@gmail.com", location=cand_location,
        expected_salary=20000.0, experience_years=1.0,
        current_role="Admin Executive",
    )
    db.add(c); await db.flush()
    e = ShortlistEntry(job_id=job.id, candidate_id=c.id, score=85,
                       status=ShortlistStatus.SHORTLISTED,
                       relationship_type="SOURCED")
    db.add(e); await db.flush()
    return job, c, e


@pytest.mark.asyncio
async def test_outstation_candidate_not_auto_contacted(db_session):
    """A Hyderabad candidate must never be bulk-messaged for an on-site Surat job."""
    job, c, e = await _setup_located(db_session, "Hyderabad")
    res = await contact_job_entries(db_session, job, [e], channel=OutreachChannel.EMAIL)
    assert res["sent"] == 0
    # The eligibility guard now catches this first, with an explicit reason.
    assert res["blocked"] == {"LOCATION_MISMATCH": 1}
    assert e.status == ShortlistStatus.SHORTLISTED  # not falsely CONTACTED


@pytest.mark.asyncio
async def test_missing_location_not_auto_contacted(db_session):
    """Unknown location ≠ local: needs manual review before any auto-message."""
    job, c, e = await _setup_located(db_session, None)
    res = await contact_job_entries(db_session, job, [e], channel=OutreachChannel.EMAIL)
    assert res["sent"] == 0
    # Unknown location = unconfirmed data → HR review, never a silent pass.
    assert res["blocked"] == {"NEEDS_HR_REVIEW": 1}
    assert e.status == ShortlistStatus.SHORTLISTED


@pytest.mark.asyncio
async def test_local_and_nearby_candidates_still_contacted(db_session):
    job, c, e = await _setup_located(db_session, "Pal, Surat")
    res = await contact_job_entries(db_session, job, [e], channel=OutreachChannel.EMAIL)
    assert res["contacted"] == 1
    job2, c2, e2 = await _setup_located(db_session, "Navsari")
    res2 = await contact_job_entries(db_session, job2, [e2], channel=OutreachChannel.EMAIL)
    assert res2["contacted"] == 1


@pytest.mark.asyncio
async def test_explicit_contact_now_bypasses_location_gate(db_session):
    """HR clicking Contact on a chosen outstation candidate is their call."""
    job, c, e = await _setup_located(db_session, "Hyderabad")
    res = await contact_candidate_now(db_session, c.id)
    assert res["contacted"] == 1
    assert e.status == ShortlistStatus.CONTACTED


@pytest.mark.asyncio
async def test_remote_job_has_no_location_gate(db_session):
    job, c, e = await _setup_located(db_session, "Hyderabad", job_location="Remote")
    res = await contact_job_entries(db_session, job, [e], channel=OutreachChannel.EMAIL)
    assert res["contacted"] == 1


@pytest.mark.asyncio
async def test_contact_candidate_endpoint_refuses_unreachable(client, db_session):
    job, c, e = await _setup(db_session, reachable=False)
    await db_session.commit()
    r = await client.post(f"/api/v1/candidates/{c.id}/contact")
    assert r.status_code == 422
    assert "contact info" in r.json()["detail"].lower()
