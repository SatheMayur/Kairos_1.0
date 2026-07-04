import json

import pytest
from sqlalchemy import select

from app.models.candidate import Candidate, CandidateSource
from app.models.conversation import Conversation
from app.models.interview import Interview, InterviewStatus
from app.models.job import Job, JobStatus
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.models.wa_queue import WAQueue


class _ExistingSession:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _patch_inbound_session(monkeypatch, db_session):
    import app.api.webhook as webhook

    monkeypatch.setattr(webhook, "AsyncSessionLocal", lambda: _ExistingSession(db_session))


async def _seed(db_session, *, score=80, status=ShortlistStatus.CONTACTED):
    job = Job(
        title="HR Executive",
        company="K. Girdharlal International",
        location="Ichchhapor, Surat",
        status=JobStatus.ACTIVE,
    )
    db_session.add(job)
    await db_session.flush()
    cand = Candidate(
        name="Kavya Rao",
        phone="9753124680",
        whatsapp="9753124680",
        source=CandidateSource.NAUKRI,
    )
    db_session.add(cand)
    await db_session.flush()
    db_session.add(ShortlistEntry(
        job_id=job.id,
        candidate_id=cand.id,
        score=score,
        status=status,
    ))
    await db_session.commit()
    return job.id, cand.id


@pytest.mark.asyncio
async def test_whatsapp_rejects_below_40_score(db_session, monkeypatch):
    from app.api.wa_bridge import inbound_message

    _patch_inbound_session(monkeypatch, db_session)
    await _seed(db_session, score=39)

    result = await inbound_message(
        {"from": "919753124680@c.us", "body": "Yes interested", "session": "default"}
    )
    assert result["status"] == "processed"

    entry = (await db_session.execute(select(ShortlistEntry))).scalar_one()
    queued = (await db_session.execute(select(WAQueue))).scalars().all()

    assert entry.status == ShortlistStatus.REJECTED
    assert queued
    assert "not been shortlisted" in queued[0].message


@pytest.mark.asyncio
async def test_whatsapp_rejects_age_outside_allowed_range(db_session, monkeypatch):
    from app.api.wa_bridge import inbound_message

    _patch_inbound_session(monkeypatch, db_session)
    await _seed(db_session, score=80)

    result = await inbound_message(
        {"from": "919753124680@c.us", "body": "My age is 50 and I am interested", "session": "default"}
    )
    assert result["status"] == "processed"

    entry = (await db_session.execute(select(ShortlistEntry))).scalar_one()
    queued = (await db_session.execute(select(WAQueue))).scalars().all()

    assert entry.status == ShortlistStatus.REJECTED
    assert queued
    assert "not been shortlisted" in queued[0].message


@pytest.mark.asyncio
async def test_whatsapp_slot_choice_waits_for_required_details(db_session, monkeypatch):
    from app.api.wa_bridge import inbound_message

    _patch_inbound_session(monkeypatch, db_session)
    job_id, cand_id = await _seed(db_session, score=80, status=ShortlistStatus.INTERESTED)
    db_session.add(Interview(
        candidate_id=cand_id,
        job_id=job_id,
        status=InterviewStatus.PROPOSED,
        proposed_slots=json.dumps(["2026-07-01T10:00:00"]),
    ))
    await db_session.commit()

    result = await inbound_message(
        {"from": "919753124680@c.us", "body": "1", "session": "default"}
    )
    assert result["status"] == "processed"

    interview = (await db_session.execute(select(Interview))).scalar_one()
    entry = (await db_session.execute(select(ShortlistEntry))).scalar_one()
    queued = (await db_session.execute(select(WAQueue))).scalars().all()
    conv = (await db_session.execute(select(Conversation))).scalar_one()

    assert interview.status == InterviewStatus.PROPOSED
    assert entry.status == ShortlistStatus.INTERESTED
    assert conv.status == "ACTIVE"
    assert queued
    assert "Kindly share the following details" in queued[0].message
    assert "Designation:" in queued[0].message
