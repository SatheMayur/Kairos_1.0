import pytest
from app.api import wa_bridge
from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job, JobStatus
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.models.wa_queue import WAQueue, WAQueueStatus
from sqlalchemy import select


from app.config import get_settings

@pytest.fixture(autouse=True)
def disable_throttle():
    """Disable anti-ban throttle during tests so consecutive polls do not get rate-limited."""
    settings = get_settings()
    old_gap = settings.wa_send_min_gap_seconds
    settings.wa_send_min_gap_seconds = 0
    wa_bridge._last_claim_ts = 0.0
    yield
    settings.wa_send_min_gap_seconds = old_gap
    wa_bridge._last_claim_ts = 0.0


@pytest.mark.asyncio
async def test_just_in_time_validation_active_job(client, db_session):
    """If a job is ACTIVE and candidate is eligible, the message is sent."""
    h = {"x-bridge-key": wa_bridge.BRIDGE_SECRET}

    job = Job(title="Active Dev Role", status=JobStatus.ACTIVE)
    db_session.add(job)
    await db_session.flush()

    candidate = Candidate(
        name="John Doe",
        phone="9876543210",
        whatsapp="9876543210",
        source=CandidateSource.MANUAL,
    )
    db_session.add(candidate)
    await db_session.flush()

    entry = ShortlistEntry(
        candidate_id=candidate.id,
        job_id=job.id,
        status=ShortlistStatus.SHORTLISTED,
    )
    db_session.add(entry)
    await db_session.flush()

    db_session.add(WAQueue(
        phone="919876543210",
        message="Active message",
        status=WAQueueStatus.PENDING,
        job_id=job.id,
        candidate_id=candidate.id,
    ))
    await db_session.commit()

    # Poll the queue
    resp = await client.get("/api/v1/wa/poll", headers=h)
    assert resp.status_code == 200
    res = resp.json()
    assert len(res) == 1
    assert res[0]["message"] == "Active message"

    # Verify queue status is still active (claimed: PENDING but updated last_retry_at / retry_count)
    q = (await db_session.execute(select(WAQueue))).scalar_one()
    assert q.status == WAQueueStatus.PENDING
    assert q.retry_count == 1
    assert q.cancel_reason is None


@pytest.mark.asyncio
async def test_just_in_time_validation_closed_job(client, db_session):
    """If a job is CLOSED at poll time, the message must be CANCELLED."""
    h = {"x-bridge-key": wa_bridge.BRIDGE_SECRET}

    job = Job(title="Closed Dev Role", status=JobStatus.CLOSED)
    db_session.add(job)
    await db_session.flush()

    candidate = Candidate(
        name="Jane Smith",
        phone="9876543210",
        whatsapp="9876543210",
        source=CandidateSource.MANUAL,
    )
    db_session.add(candidate)
    await db_session.flush()

    entry = ShortlistEntry(
        candidate_id=candidate.id,
        job_id=job.id,
        status=ShortlistStatus.SHORTLISTED,
    )
    db_session.add(entry)
    await db_session.flush()

    db_session.add(WAQueue(
        phone="919876543210",
        message="Stale message for closed job",
        status=WAQueueStatus.PENDING,
        job_id=job.id,
        candidate_id=candidate.id,
    ))
    await db_session.commit()

    # Poll the queue
    resp = await client.get("/api/v1/wa/poll", headers=h)
    assert resp.status_code == 200
    res = resp.json()
    assert len(res) == 0  # Cancelled JIT, not returned!

    # Verify queue status changed to CANCELLED with reason
    q = (await db_session.execute(select(WAQueue))).scalar_one()
    assert q.status == WAQueueStatus.CANCELLED
    assert "is CLOSED" in q.cancel_reason


@pytest.mark.asyncio
async def test_just_in_time_validation_paused_job(client, db_session):
    """If a job is PAUSED at poll time, the message must be CANCELLED."""
    h = {"x-bridge-key": wa_bridge.BRIDGE_SECRET}

    job = Job(title="Paused Dev Role", status=JobStatus.PAUSED)
    db_session.add(job)
    await db_session.flush()

    candidate = Candidate(
        name="Jane Smith",
        phone="9876543210",
        whatsapp="9876543210",
        source=CandidateSource.MANUAL,
    )
    db_session.add(candidate)
    await db_session.flush()

    entry = ShortlistEntry(
        candidate_id=candidate.id,
        job_id=job.id,
        status=ShortlistStatus.SHORTLISTED,
    )
    db_session.add(entry)
    await db_session.flush()

    db_session.add(WAQueue(
        phone="919876543210",
        message="Stale message for paused job",
        status=WAQueueStatus.PENDING,
        job_id=job.id,
        candidate_id=candidate.id,
    ))
    await db_session.commit()

    # Poll the queue
    resp = await client.get("/api/v1/wa/poll", headers=h)
    assert resp.status_code == 200
    res = resp.json()
    assert len(res) == 0

    # Verify queue status changed to CANCELLED
    q = (await db_session.execute(select(WAQueue))).scalar_one()
    assert q.status == WAQueueStatus.CANCELLED
    assert "is PAUSED" in q.cancel_reason


@pytest.mark.asyncio
async def test_just_in_time_validation_rejected_candidate(client, db_session):
    """If a candidate's pipeline status is REJECTED at poll time, the message must be CANCELLED."""
    h = {"x-bridge-key": wa_bridge.BRIDGE_SECRET}

    job = Job(title="Active Dev Role", status=JobStatus.ACTIVE)
    db_session.add(job)
    await db_session.flush()

    candidate = Candidate(
        name="Rejected Cand",
        phone="9876543210",
        whatsapp="9876543210",
        source=CandidateSource.MANUAL,
    )
    db_session.add(candidate)
    await db_session.flush()

    entry = ShortlistEntry(
        candidate_id=candidate.id,
        job_id=job.id,
        status=ShortlistStatus.REJECTED,  # Terminal state
    )
    db_session.add(entry)
    await db_session.flush()

    db_session.add(WAQueue(
        phone="919876543210",
        message="Stale message for rejected cand",
        status=WAQueueStatus.PENDING,
        job_id=job.id,
        candidate_id=candidate.id,
    ))
    await db_session.commit()

    # Poll the queue
    resp = await client.get("/api/v1/wa/poll", headers=h)
    assert resp.status_code == 200
    res = resp.json()
    assert len(res) == 0

    # Verify queue status changed to CANCELLED
    q = (await db_session.execute(select(WAQueue))).scalar_one()
    assert q.status == WAQueueStatus.CANCELLED
    assert "is REJECTED" in q.cancel_reason


@pytest.mark.asyncio
async def test_just_in_time_validation_legacy_message(client, db_session):
    """Legacy messages with no job_id or candidate_id always pass validation."""
    h = {"x-bridge-key": wa_bridge.BRIDGE_SECRET}

    db_session.add(WAQueue(
        phone="919876543210",
        message="Legacy message",
        status=WAQueueStatus.PENDING,
        job_id=None,
        candidate_id=None,
    ))
    await db_session.commit()

    # Poll the queue
    resp = await client.get("/api/v1/wa/poll", headers=h)
    assert resp.status_code == 200
    res = resp.json()
    assert len(res) == 1
    assert res[0]["message"] == "Legacy message"

    q = (await db_session.execute(select(WAQueue))).scalar_one()
    assert q.status == WAQueueStatus.PENDING
    assert q.cancel_reason is None


@pytest.mark.asyncio
async def test_retry_endpoint_validation(client, db_session):
    """The /dashboard/retry endpoint must validate and cancel failed items if job is closed."""
    job = Job(title="Closed Job", status=JobStatus.CLOSED)
    db_session.add(job)
    await db_session.flush()

    db_session.add(WAQueue(
        phone="919876543210",
        message="Failed retry message",
        status=WAQueueStatus.FAILED,
        job_id=job.id,
        candidate_id=None,
    ))
    await db_session.commit()

    # Call retry endpoint
    resp = await client.post("/api/v1/wa/dashboard/retry")
    assert resp.status_code == 200
    data = resp.json()
    assert data["retried"] == 0
    assert data["cancelled"] == 1

    # Verify database state
    q = (await db_session.execute(select(WAQueue))).scalar_one()
    assert q.status == WAQueueStatus.CANCELLED
    assert "is CLOSED" in q.cancel_reason
