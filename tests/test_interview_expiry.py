"""Interview slot-confirmation cadence: 48h re-nudge (up to 3 attempts) then expiry."""
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job
from app.models.interview import (
    CandidateConfirmationStatus,
    Interview,
    InterviewRound,
    InterviewStatus,
)
from app.services.post_interview import (
    MAX_CONFIRMATION_ATTEMPTS,
    NO_CONFIRM_HOURS,
    process_completed_interviews,
)


@pytest_asyncio.fixture
async def candidate(db_session):
    c = Candidate(
        name="Priya Shah", email="priya@example.com",
        phone="+919876543212", whatsapp="+919876543212",
        skills=["Python"], source=CandidateSource.MOCK,
    )
    db_session.add(c)
    await db_session.flush()
    return c


@pytest_asyncio.fixture
async def job(db_session):
    j = Job(title="QA Engineer", company="ACME Ltd")
    db_session.add(j)
    await db_session.flush()
    return j


async def _make_proposal(db, candidate, job, *, attempts: int, last_request_hours_ago: float):
    iv = Interview(
        candidate_id=candidate.id, job_id=job.id, round=InterviewRound.FACE_TO_FACE,
        status=InterviewStatus.PROPOSED,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        proposed_slots="[\"Monday, 01 January 2027 10:00 AM\"]",
        confirmation_token="tok-expiry-test",
        confirmation_attempt_count=attempts,
        proposed_at=datetime.utcnow() - timedelta(hours=last_request_hours_ago + 100),
        last_confirmation_request_at=datetime.utcnow() - timedelta(hours=last_request_hours_ago),
    )
    db.add(iv)
    await db.flush()
    return iv


@pytest.mark.asyncio
async def test_no_nudge_before_48h(candidate, job, db_session):
    iv = await _make_proposal(db_session, candidate, job, attempts=1, last_request_hours_ago=10)
    result = await process_completed_interviews(db_session)
    assert result["slot_nudges_sent"] == 0
    assert iv.confirmation_attempt_count == 1


@pytest.mark.asyncio
async def test_nudge_sent_after_48h_and_attempt_incremented(candidate, job, db_session):
    iv = await _make_proposal(
        db_session, candidate, job, attempts=1, last_request_hours_ago=NO_CONFIRM_HOURS + 1,
    )
    result = await process_completed_interviews(db_session)
    assert result["slot_nudges_sent"] == 1
    assert iv.confirmation_attempt_count == 2
    assert iv.status == InterviewStatus.PROPOSED  # still awaiting confirmation
    assert result["interviews_expired"] == 0


@pytest.mark.asyncio
async def test_not_expired_before_grace_window_after_last_attempt(candidate, job, db_session):
    # Maxed out on attempts, but the last nudge was recent — must not expire yet.
    iv = await _make_proposal(
        db_session, candidate, job,
        attempts=MAX_CONFIRMATION_ATTEMPTS, last_request_hours_ago=5,
    )
    result = await process_completed_interviews(db_session)
    assert result["interviews_expired"] == 0
    assert result["slot_nudges_sent"] == 0
    assert iv.status == InterviewStatus.PROPOSED


@pytest.mark.asyncio
async def test_expires_after_max_attempts_and_grace_window(candidate, job, db_session):
    iv = await _make_proposal(
        db_session, candidate, job,
        attempts=MAX_CONFIRMATION_ATTEMPTS, last_request_hours_ago=NO_CONFIRM_HOURS + 1,
    )
    result = await process_completed_interviews(db_session)
    assert result["interviews_expired"] == 1
    assert result["slot_nudges_sent"] == 0
    assert iv.status == InterviewStatus.EXPIRED
    assert iv.candidate_confirmation_status == CandidateConfirmationStatus.EXPIRED.value
    assert iv.expired_at is not None


@pytest.mark.asyncio
async def test_expired_interview_has_history_row(candidate, job, db_session):
    from app.models.interview import InterviewStatusHistory

    iv = await _make_proposal(
        db_session, candidate, job,
        attempts=MAX_CONFIRMATION_ATTEMPTS, last_request_hours_ago=NO_CONFIRM_HOURS + 1,
    )
    await process_completed_interviews(db_session)
    await db_session.flush()
    history = (await db_session.execute(
        select(InterviewStatusHistory).where(InterviewStatusHistory.interview_id == iv.id)
    )).scalars().all()
    assert any(h.to_status == InterviewStatus.EXPIRED for h in history)
