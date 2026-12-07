"""QA defect fixes: a failed inbound message can be retried, and the auto-reply
switch silences every automatic message, not only AI-written ones."""
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models.candidate import Candidate, CandidateSource
from app.models.conversation import Conversation
from app.models.job import Job, JobStatus
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.models.wa_inbound import WaInbound
from app.models.wa_queue import WAQueue


class _ExistingSession:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        return False


async def _seed(db, monkeypatch, *, score=39):
    import app.api.webhook as webhook

    monkeypatch.setattr(webhook, "AsyncSessionLocal", lambda: _ExistingSession(db))
    job = Job(title="HR Executive", company="K. Girdharlal International",
              location="Ichchhapor, Surat", status=JobStatus.ACTIVE)
    db.add(job)
    await db.flush()
    cand = Candidate(name="Kavya Rao", phone="9753124680", whatsapp="9753124680",
                     source=CandidateSource.NAUKRI)
    db.add(cand)
    await db.flush()
    db.add(ShortlistEntry(job_id=job.id, candidate_id=cand.id, score=score,
                          status=ShortlistStatus.CONTACTED))
    await db.commit()
    return job, cand


_MSG = {"from": "919753124680@c.us", "body": "Yes interested", "session": "default",
        "message_id": "MSG-1"}


# ── Retry after a failure ────────────────────────────────────────────────────

async def test_failed_processing_tells_the_bridge_to_retry(db_session, monkeypatch):
    import app.api.webhook as webhook
    from app.api.wa_bridge import inbound_message

    await _seed(db_session, monkeypatch)

    async def boom(*args, **kwargs):
        raise RuntimeError("database briefly unavailable")

    monkeypatch.setattr(webhook, "send_whatsapp", boom)
    with pytest.raises(HTTPException) as err:
        await inbound_message(dict(_MSG))
    assert err.value.status_code == 503


async def test_message_that_failed_once_is_processed_when_delivered_again(db_session, monkeypatch):
    import app.api.webhook as webhook
    from app.api.wa_bridge import inbound_message

    await _seed(db_session, monkeypatch)
    real_send = webhook.send_whatsapp
    attempts = {"n": 0}

    async def flaky(*args, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("database briefly unavailable")
        return await real_send(*args, **kwargs)

    monkeypatch.setattr(webhook, "send_whatsapp", flaky)
    with pytest.raises(HTTPException):
        await inbound_message(dict(_MSG))
    assert (await db_session.execute(select(WaInbound))).scalars().all() == []

    result = await inbound_message(dict(_MSG))

    assert result["status"] == "processed"
    queued = (await db_session.execute(select(WAQueue))).scalars().all()
    assert len(queued) == 1 and "not been shortlisted" in queued[0].message


async def test_successfully_processed_message_is_still_ignored_when_repeated(db_session, monkeypatch):
    from app.api.wa_bridge import inbound_message

    await _seed(db_session, monkeypatch)
    await inbound_message(dict(_MSG))
    await inbound_message(dict(_MSG))
    assert len((await db_session.execute(select(WAQueue))).scalars().all()) == 1


# ── Auto-reply switch ────────────────────────────────────────────────────────

async def test_auto_reply_off_sends_nothing_at_all(db_session, monkeypatch):
    from app.api.wa_bridge import inbound_message

    job, cand = await _seed(db_session, monkeypatch)
    db_session.add(Conversation(candidate_id=cand.id, job_id=job.id, collected={}, history=[],
                                status="ACTIVE", owner_mode="AI_OWNED", auto_reply_enabled=False))
    await db_session.commit()

    result = await inbound_message(dict(_MSG))

    assert result["status"] == "processed"
    assert (await db_session.execute(select(WAQueue))).scalars().all() == []
    entry = (await db_session.execute(select(ShortlistEntry))).scalar_one()
    assert entry.status == ShortlistStatus.CONTACTED  # no automated rejection either
    conv = (await db_session.execute(select(Conversation))).scalar_one()
    assert conv.history[-1]["text"] == "Yes interested"  # still visible to the recruiter


async def test_auto_reply_off_on_a_closed_old_thread_does_not_silence_a_new_one(db_session, monkeypatch):
    from app.api.wa_bridge import inbound_message

    job, cand = await _seed(db_session, monkeypatch)
    old_job = Job(title="Old Role", company="K. Girdharlal International", status=JobStatus.CLOSED)
    db_session.add(old_job)
    await db_session.flush()
    db_session.add(Conversation(candidate_id=cand.id, job_id=old_job.id, collected={}, history=[],
                                status="CLOSED", owner_mode="CLOSED", auto_reply_enabled=False))
    await db_session.commit()

    await inbound_message(dict(_MSG))

    assert len((await db_session.execute(select(WAQueue))).scalars().all()) == 1
