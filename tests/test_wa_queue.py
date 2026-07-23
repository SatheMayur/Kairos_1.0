"""Regression test: the WhatsApp send queue must not re-send a claimed message.

Bug fixed: poll_queue returned PENDING rows without claiming them, so the bridge's
3-second re-poll re-fetched and RE-SENT the same message many times (candidates got
10+ duplicate messages). Polling now claims rows so a second poll won't return them.
"""
import pytest

from app.api import wa_bridge
from app.models.candidate import Candidate, CandidateSource
from app.models.conversation import Conversation
from app.models.job import Job
from app.models.wa_queue import WAQueue, WAQueueStatus


@pytest.mark.asyncio
async def test_poll_claims_messages_no_duplicate_send(client, db_session):
    h = {"x-bridge-key": wa_bridge.BRIDGE_SECRET}
    db_session.add(WAQueue(phone="919876543210", message="hello", status=WAQueueStatus.PENDING))
    await db_session.commit()

    first = await client.get("/api/v1/wa/poll", headers=h)
    assert first.status_code == 200
    assert len(first.json()) == 1            # first poll hands it to the bridge

    second = await client.get("/api/v1/wa/poll", headers=h)
    assert second.json() == []               # claimed → NOT re-sent on the next poll


@pytest.mark.asyncio
async def test_poll_requires_bridge_key(client):
    bad = await client.get("/api/v1/wa/poll", headers={"x-bridge-key": "wrong"})
    assert bad.status_code == 401


@pytest.mark.asyncio
async def test_inbound_message_id_is_unique(db_session):
    """The idempotency key behind no-duplicate-replies: the same WhatsApp message
    id can be recorded only once."""
    from sqlalchemy.exc import IntegrityError
    from app.models.wa_inbound import WaInbound
    db_session.add(WaInbound(message_id="WAMSG-1", phone="919876543210"))
    await db_session.commit()
    db_session.add(WaInbound(message_id="WAMSG-1", phone="919876543210"))
    with pytest.raises(IntegrityError):
        await db_session.commit()


@pytest.mark.asyncio
async def test_whatsapp_conversations_infers_name_and_hides_invalid_phone(client, db_session):
    job = Job(title="Sr. Graphic Designer", company="KGI")
    db_session.add(job)
    await db_session.flush()
    candidate = Candidate(
        name="WhatsApp Lead",
        phone="1709080611",
        whatsapp="1709080611",
        source=CandidateSource.MANUAL,
    )
    db_session.add(candidate)
    await db_session.flush()
    db_session.add(Conversation(
        candidate_id=candidate.id,
        job_id=job.id,
        status="ACTIVE",
        history=[{
            "dir": "in",
            "text": "Dear Sir/Madam,\nI Hardik Gandhi am interested to apply.\nName - Hardik Gandhi",
        }],
    ))
    await db_session.commit()

    response = await client.get("/api/v1/wa/dashboard/conversations")

    assert response.status_code == 200
    row = response.json()[0]
    assert row["candidate_name"] == "Hardik Gandhi"
    assert row["name_unconfirmed"] is False
    assert row["candidate_phone"] == ""
    assert row["candidate_reply_phone"] == ""
    assert row["phone_unavailable"] is True


@pytest.mark.asyncio
async def test_no_auto_reply_for_offer_made(monkeypatch):
    """_handle_inbound() opens its OWN session via app.api.webhook.AsyncSessionLocal
    — it does NOT go through the `db_session`/`client` fixtures' dependency
    override, so without this isolated engine it silently hit the real
    production database. That's exactly what happened on 2026-06-29: this test
    created a real "Hardik Gandhi" / phone 9876543210 lead and queued (and the
    bridge actually SENT) a live WhatsApp message from production data — a
    leak of the same kind as the 2026-07-06 pytest-mock bounce storm.
    Never call _handle_inbound without pointing AsyncSessionLocal at an
    isolated engine first."""
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
    from app.database import Base, _import_models
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.models.wa_queue import WAQueue
    from app.api.webhook import _handle_inbound
    from sqlalchemy import select

    _import_models()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    import app.api.webhook as webhook
    monkeypatch.setattr(webhook, "AsyncSessionLocal", SessionLocal)

    async def fake_send(to, text, db=None, **kw):
        raise AssertionError("send_whatsapp must not be called for an OFFER_SENT candidate")
    monkeypatch.setattr(webhook, "send_whatsapp", fake_send)

    try:
        async with SessionLocal() as db:
            # 1. Create a job
            job = Job(title="Graphic Designer", description="Clean design skills.")
            db.add(job)
            await db.flush()

            # 2. Create a candidate
            candidate = Candidate(
                name="Hardik Gandhi",
                phone="9876543210",
                whatsapp="9876543210",
                source=CandidateSource.MANUAL,
            )
            db.add(candidate)
            await db.flush()

            # 3. Create a shortlist entry with status OFFER_SENT
            entry = ShortlistEntry(
                candidate_id=candidate.id,
                job_id=job.id,
                status=ShortlistStatus.OFFER_SENT,
                score=85,
            )
            db.add(entry)
            await db.commit()

        # 4. Trigger inbound webhook message
        await _handle_inbound(
            from_jid="919876543210@c.us",
            body_text="Yes I am interested",
            session="default",
            raw_jid="919876543210@c.us",
            push_name="Hardik",
            message_id="MSG-OFFER-1"
        )

        # 5. Check WAQueue. There should be NO outgoing messages queued for this candidate!
        async with SessionLocal() as db:
            q_res = await db.execute(select(WAQueue))
            queued = q_res.scalars().all()
            assert len(queued) == 0, f"Expected 0 auto replies, got: {[q.message for q in queued]}"
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()
