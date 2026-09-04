"""wa_queue_validator: block sends for a real closed/paused job (the safety
net this exists for), but not for the permanent Unassigned-bucket sentinel,
which is kept PAUSED by design to stop *automation* — not to stop a
recruiter's own manual reply to a bucketed lead who has no real job yet.
"""
import pytest

from app.models.job import Job, JobStatus
from app.services.unassigned import get_or_create_unassigned_job
from app.services.wa_queue_validator import validate_queue_item


@pytest.mark.asyncio
async def test_real_paused_job_still_blocks_send(db_session):
    job = Job(title="Graphic Designer", status=JobStatus.PAUSED)
    db_session.add(job)
    await db_session.flush()

    is_valid, reason = await validate_queue_item(db_session, job_id=job.id, candidate_id=None)
    assert is_valid is False
    assert "PAUSED" in reason


@pytest.mark.asyncio
async def test_real_closed_job_still_blocks_send(db_session):
    job = Job(title="Sr. Graphic Designer", status=JobStatus.CLOSED)
    db_session.add(job)
    await db_session.flush()

    is_valid, reason = await validate_queue_item(db_session, job_id=job.id, candidate_id=None)
    assert is_valid is False


@pytest.mark.asyncio
async def test_unassigned_bucket_job_is_exempt_from_pause_block(db_session):
    bucket = await get_or_create_unassigned_job(db_session)
    assert bucket.status == JobStatus.PAUSED  # confirms the premise

    is_valid, reason = await validate_queue_item(db_session, job_id=bucket.id, candidate_id=None)
    assert is_valid is True
    assert reason is None
