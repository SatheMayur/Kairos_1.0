"""Outreach safety gates — no real person gets a bogus message, no bogus
"person" gets a real message.

Born from a real incident (2026-07-06): a pytest run leaked 120 mock candidates
(@example.com, mock-* source_refs) into the live DB against the PAUSED
HR Executive job, and the hourly auto-outreach mailed 40 of them through real
SMTP. These tests pin the gates that make that impossible now.
"""
import pytest

from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job, JobStatus
from app.models.outreach import OutreachChannel, OutreachStatus, OutreachType
from app.services.data_quality import is_placeholder_email, is_synthetic_candidate


# ── placeholder / synthetic detection (pure) ────────────────────────────────

def test_placeholder_email_detection():
    assert is_placeholder_email("priya.patel6643@example.com") is True
    assert is_placeholder_email("x@example.org") is True
    assert is_placeholder_email("dev@service.test") is True
    assert is_placeholder_email("kirti@kgirdharlal.com") is False
    assert is_placeholder_email("someone@gmail.com") is False
    assert is_placeholder_email("") is False
    assert is_placeholder_email(None) is False
    assert is_placeholder_email("not-an-email") is False


def test_synthetic_candidate_detection():
    mock_ref = Candidate(name="Pooja Singh", email="real@gmail.com",
                         source=CandidateSource.APNA, source_ref="mock-apna-9903")
    fake_mail = Candidate(name="Arjun Rao", email="arjun.rao6644@example.com",
                          source=CandidateSource.WORKINDIA, source_ref="wi-123")
    real = Candidate(name="Bhavesh Sharma", email="bhavesh@gmail.com",
                     phone="+917600563481", source=CandidateSource.MANUAL)
    assert is_synthetic_candidate(mock_ref) is True
    assert is_synthetic_candidate(fake_mail) is True
    assert is_synthetic_candidate(real) is False


# ── send_outreach hard gate ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_send_outreach_blocks_synthetic_candidate(db_session):
    from app.services.outreach import send_outreach

    job = Job(title="HR Executive", status=JobStatus.ACTIVE)
    cand = Candidate(name="Priya Patel", email="priya.patel6641@example.com",
                     phone="+917000000001", source=CandidateSource.WORKINDIA,
                     source_ref="mock-workindia-6641")
    db_session.add_all([job, cand])
    await db_session.flush()

    log = await send_outreach(
        candidate=cand, job=job,
        channel=OutreachChannel.EMAIL,
        outreach_type=OutreachType.INITIAL_CONTACT,
        db=db_session,
    )
    assert log.status == OutreachStatus.FAILED
    assert "BLOCKED" in (log.error_detail or "")


# ── sourcing refuses non-ACTIVE jobs ────────────────────────────────────────

@pytest.mark.asyncio
async def test_sourcing_refuses_paused_job(db_session, mock_adapters):
    from app.services.sourcing import (
        source_candidates_for_job,
        source_candidates_for_job_live_import_with_retry,
    )

    paused = Job(title="HR Executive", status=JobStatus.PAUSED,
                 skills=["HR"], location="Surat")
    db_session.add(paused)
    await db_session.flush()

    entries = await source_candidates_for_job(paused, db_session)
    assert entries == []

    entries, diagnostic = await source_candidates_for_job_live_import_with_retry(paused, db_session)
    assert entries == []
    assert "ACTIVE" in diagnostic.get("detail", "")
