"""Regression tests: the duplicate-send (resend) cluster — audit CR-8.

Covered fixes:
  1. /wa/ack is idempotent — a replayed ack (bridge's durable ack backlog) can't
     flip an already-SENT row, and a CANCELLED row is never resurrected into the
     retryable FAILED state.
  2. /wa/poll dead-letters rows that used all 3 claims without ever being acked,
     instead of leaving them invisible PENDING forever.
  3. send_whatsapp suppresses queueing an identical PENDING message twice
     (double-click / overlapping cron + scheduler triggers).
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.api import wa_bridge
from app.models.wa_queue import WAQueue, WAQueueStatus

H = {"x-bridge-key": wa_bridge.BRIDGE_SECRET}


@pytest.mark.asyncio
async def test_ack_failed_does_not_resurrect_cancelled(client, db_session):
    row = WAQueue(phone="919876543210", message="hi", status=WAQueueStatus.CANCELLED,
                  cancel_reason="job closed")
    db_session.add(row)
    await db_session.commit()

    resp = await client.post("/api/v1/wa/ack", headers=H,
                             json={"results": [{"id": row.id, "status": "failed", "error": "boom"}]})
    assert resp.status_code == 200
    assert row.status == WAQueueStatus.CANCELLED       # NOT flipped to FAILED (retryable)
    assert row.cancel_reason == "job closed"


@pytest.mark.asyncio
async def test_ack_sent_on_cancelled_records_truth(client, db_session):
    """If the bridge really sent it before the cancellation landed, record SENT —
    the message did go out, and receipts must be able to find the row."""
    row = WAQueue(phone="919876543210", message="hi", status=WAQueueStatus.CANCELLED)
    db_session.add(row)
    await db_session.commit()

    await client.post("/api/v1/wa/ack", headers=H,
                      json={"results": [{"id": row.id, "status": "sent", "msg_id": "WAMID-1"}]})
    assert row.status == WAQueueStatus.SENT
    assert row.wa_msg_id == "WAMID-1"


@pytest.mark.asyncio
async def test_ack_replay_is_idempotent(client, db_session):
    row = WAQueue(phone="919876543210", message="hi", status=WAQueueStatus.PENDING)
    db_session.add(row)
    await db_session.commit()

    await client.post("/api/v1/wa/ack", headers=H,
                      json={"results": [{"id": row.id, "status": "sent", "msg_id": "WAMID-2"}]})
    assert row.status == WAQueueStatus.SENT
    first_sent_at = row.sent_at

    # Replayed ack (durable backlog re-flush) — must not change the outcome,
    # even if the replay claims a different status.
    await client.post("/api/v1/wa/ack", headers=H,
                      json={"results": [{"id": row.id, "status": "failed", "error": "late"}]})
    assert row.status == WAQueueStatus.SENT
    assert row.sent_at == first_sent_at
    assert row.wa_msg_id == "WAMID-2"


@pytest.mark.asyncio
async def test_poll_dead_letters_exhausted_unacked_rows(client, db_session):
    """A row claimed 3 times with no ack used to stay PENDING forever but be
    excluded from every poll — invisible. It must surface as FAILED."""
    row = WAQueue(phone="919876543210", message="hi", status=WAQueueStatus.PENDING,
                  retry_count=3, last_retry_at=datetime.utcnow() - timedelta(minutes=10))
    db_session.add(row)
    await db_session.commit()

    resp = await client.get("/api/v1/wa/poll", headers=H)
    assert resp.status_code == 200
    assert all(m["id"] != row.id for m in resp.json())   # never handed out again
    assert row.status == WAQueueStatus.FAILED
    assert "dead-letter" in (row.error or "")


@pytest.mark.asyncio
async def test_poll_leaves_inflight_third_attempt_alone(client, db_session):
    """A 3rd attempt claimed moments ago is still in flight — the dead-letter
    sweep must wait out the 3-minute ack window before declaring it dead."""
    row = WAQueue(phone="919876543210", message="hi", status=WAQueueStatus.PENDING,
                  retry_count=3, last_retry_at=datetime.utcnow())
    db_session.add(row)
    await db_session.commit()

    await client.get("/api/v1/wa/poll", headers=H)
    assert row.status == WAQueueStatus.PENDING


@pytest.mark.asyncio
async def test_send_whatsapp_suppresses_duplicate_pending(db_session):
    from app.services.whatsapp_openclaw import send_whatsapp

    first = await send_whatsapp("9876543210", "Namaste, role available", db=db_session)
    second = await send_whatsapp("9876543210", "Namaste, role available", db=db_session)
    assert first is not None and first.startswith("queued:")
    assert second == first                               # same queue row, not a new one

    rows = (await db_session.execute(
        select(WAQueue).where(WAQueue.phone == "919876543210")
    )).scalars().all()
    assert len(rows) == 1

    # A different text for the same number is NOT a duplicate.
    third = await send_whatsapp("9876543210", "Interview kal 11 baje", db=db_session)
    assert third is not None and third != first


@pytest.mark.asyncio
async def test_send_whatsapp_blocks_terminal_candidate_at_send_time(db_session):
    """Parity with /wa/poll: a send carrying job/candidate context for a
    REJECTED candidate is recorded CANCELLED and never queued/sent — this now
    guards the Cloud API direct path too, which used to bypass validation."""
    from app.models.candidate import Candidate, CandidateSource
    from app.models.job import Job
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.services.whatsapp_openclaw import send_whatsapp

    job = Job(title="Sales Executive", company="KGI")
    cand = Candidate(name="Test Reject", phone="9876500001", source=CandidateSource.MANUAL)
    db_session.add_all([job, cand])
    await db_session.flush()
    db_session.add(ShortlistEntry(candidate_id=cand.id, job_id=job.id,
                                  status=ShortlistStatus.REJECTED, score=20))
    await db_session.commit()

    result = await send_whatsapp("9876500001", "Aapka interview fix ho gaya",
                                 db=db_session, job_id=job.id, candidate_id=cand.id)
    assert result is None
    row = (await db_session.execute(
        select(WAQueue).where(WAQueue.phone == "919876500001")
    )).scalars().one()
    assert row.status == WAQueueStatus.CANCELLED
    assert "REJECTED" in (row.cancel_reason or "")


@pytest.mark.asyncio
async def test_run_lock_skips_overlapping_trigger():
    """Cross-trigger lock: while one trigger holds a named lock, any other
    trigger of the same routine skips instead of double-running."""
    import asyncio
    from app.utils.run_lock import locked_job

    started = asyncio.Event()
    release = asyncio.Event()
    runs = []

    @locked_job("test-routine")
    async def routine(tag):
        runs.append(tag)
        started.set()
        await release.wait()
        return {"ran": tag}

    t1 = asyncio.create_task(routine("first"))
    await started.wait()
    second = await routine("second")          # overlaps → must skip
    assert second == {"skipped": True,
                      "reason": "'test-routine' is already running via another trigger"}
    release.set()
    assert (await t1) == {"ran": "first"}
    assert runs == ["first"]

    third = await routine("third")            # lock released → runs again
    assert third == {"ran": "third"}
