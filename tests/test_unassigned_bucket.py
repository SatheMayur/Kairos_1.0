"""Unassigned bucket — WhatsApp leads with no clear role interest.

A lead whose message names no role must land in the "General Inquiry
(Unassigned)" bucket job (never arbitrarily in the first ACTIVE job), be asked
which role they want, and move — entry and thread both — to the real job the
moment their answer makes it clear.
"""
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.candidate import Candidate, CandidateSource
from app.models.conversation import Conversation
from app.models.job import Job, JobStatus
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.services.unassigned import (
    UNASSIGNED_JOB_TITLE,
    get_or_create_unassigned_job,
    match_role_from_text,
)


# ── match_role_from_text (pure function) ────────────────────────────────────

class _J:
    def __init__(self, title):
        self.title = title


_JOBS = [_J("Sales Manager – Lithium Battery"), _J("AI & Process Automation Engineer")]


def test_match_menu_number():
    assert match_role_from_text("1", _JOBS) is _JOBS[0]
    assert match_role_from_text("option 2", _JOBS) is _JOBS[1]
    assert match_role_from_text("9", _JOBS) is None          # out of range
    assert match_role_from_text("9876543210", _JOBS) is None  # phone, not a pick


def test_match_title_words():
    assert match_role_from_text("sales wali job chahiye", _JOBS) is _JOBS[0]
    assert match_role_from_text("automation engineer role", _JOBS) is _JOBS[1]
    # nothing role-specific → None (ask, don't guess)
    assert match_role_from_text("Hello", _JOBS) is None
    assert match_role_from_text("I am interested in a job", _JOBS) is None


# ── inbound flow (in-memory DB, WhatsApp send + LLM stubbed) ────────────────

@pytest_asyncio.fixture
async def wa_env(monkeypatch):
    from app.database import Base, _import_models
    _import_models()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    import app.api.webhook as webhook
    monkeypatch.setattr(webhook, "AsyncSessionLocal", SessionLocal)

    sent = []

    async def fake_send(to, text, db=None, **kw):
        sent.append({"to": to, "text": text})
        return {"queued": True}

    monkeypatch.setattr(webhook, "send_whatsapp", fake_send)

    import app.services.llm as llm
    monkeypatch.setattr(llm, "llm_provider", lambda: "none")

    yield SessionLocal, sent

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


async def _seed_active_jobs(db):
    j1 = Job(title="Sales Manager – Lithium Battery", status=JobStatus.ACTIVE)
    j2 = Job(title="AI & Process Automation Engineer", status=JobStatus.ACTIVE)
    db.add_all([j1, j2])
    await db.flush()
    return j1, j2


@pytest.mark.asyncio
async def test_front_desk_unclear_role_goes_to_bucket(wa_env):
    """Unknown sender, message names no role → lead lands in the bucket."""
    from app.api.webhook import _handle_inbound

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        await _seed_active_jobs(db)
        await db.commit()

    await _handle_inbound(
        from_jid="919812345670@c.us",
        body_text="I am looking for a job",
        session="default",
        raw_jid="919812345670@c.us",
        push_name="Sunny",
    )

    async with SessionLocal() as db:
        cand = (await db.execute(
            select(Candidate).where(Candidate.phone.like("%9812345670"))
        )).scalars().first()
        assert cand is not None
        entry = (await db.execute(
            select(ShortlistEntry).where(ShortlistEntry.candidate_id == cand.id)
        )).scalars().first()
        job = (await db.execute(select(Job).where(Job.id == entry.job_id))).scalar_one()
        assert job.title == UNASSIGNED_JOB_TITLE
        assert job.status == JobStatus.PAUSED


@pytest.mark.asyncio
async def test_front_desk_clear_role_goes_to_that_job(wa_env):
    """Unknown sender who names the role skips the bucket entirely."""
    from app.api.webhook import _handle_inbound

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        j1, _ = await _seed_active_jobs(db)
        await db.commit()
        j1_id = j1.id

    await _handle_inbound(
        from_jid="919812345671@c.us",
        body_text="interested in the sales manager job",
        session="default",
        raw_jid="919812345671@c.us",
        push_name="Raju",
    )

    async with SessionLocal() as db:
        cand = (await db.execute(
            select(Candidate).where(Candidate.phone.like("%9812345671"))
        )).scalars().first()
        assert cand is not None
        entry = (await db.execute(
            select(ShortlistEntry).where(ShortlistEntry.candidate_id == cand.id)
        )).scalars().first()
        assert entry.job_id == j1_id


@pytest.mark.asyncio
async def test_bucket_menu_number_moves_entry_and_thread(wa_env):
    """Bucket lead replies "1" → entry + conversation move to that job."""
    from app.api.webhook import _handle_inbound

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        j1, _ = await _seed_active_jobs(db)
        bucket = await get_or_create_unassigned_job(db)
        cand = Candidate(name="Sunny Verma", phone="9812345672",
                         whatsapp="9812345672", source=CandidateSource.MANUAL)
        db.add(cand)
        await db.flush()
        db.add(ShortlistEntry(candidate_id=cand.id, job_id=bucket.id,
                              score=0, status=ShortlistStatus.PENDING))
        db.add(Conversation(candidate_id=cand.id, job_id=bucket.id, status="ACTIVE",
                            collected={}, history=[{"dir": "in", "text": "Hello"}]))
        await db.commit()
        cand_id, j1_id, bucket_id = cand.id, j1.id, bucket.id

    await _handle_inbound(
        from_jid="919812345672@c.us",
        body_text="1",
        session="default",
        raw_jid="919812345672@c.us",
        push_name="Sunny",
    )

    async with SessionLocal() as db:
        entry = (await db.execute(
            select(ShortlistEntry).where(ShortlistEntry.candidate_id == cand_id)
        )).scalars().first()
        assert entry.job_id == j1_id

        moved = (await db.execute(select(Conversation).where(
            Conversation.candidate_id == cand_id, Conversation.job_id == j1_id,
        ))).scalars().first()
        assert moved is not None, "thread must follow the entry to the real job"
        assert moved.history[0]["text"] == "Hello"          # earlier chat kept
        left_behind = (await db.execute(select(Conversation).where(
            Conversation.candidate_id == cand_id, Conversation.job_id == bucket_id,
        ))).scalars().first()
        assert left_behind is None

    assert sent and "Sales Manager" in sent[-1]["text"]     # confirmation names the role


@pytest.mark.asyncio
async def test_bucket_unclear_reply_gets_role_menu(wa_env):
    """Bucket lead stays put on an unclear reply and is shown the role menu."""
    from app.api.webhook import _handle_inbound

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        await _seed_active_jobs(db)
        bucket = await get_or_create_unassigned_job(db)
        cand = Candidate(name="Sunny Verma", phone="9812345673",
                         whatsapp="9812345673", source=CandidateSource.MANUAL)
        db.add(cand)
        await db.flush()
        db.add(ShortlistEntry(candidate_id=cand.id, job_id=bucket.id,
                              score=0, status=ShortlistStatus.PENDING))
        await db.commit()
        cand_id, bucket_id = cand.id, bucket.id

    await _handle_inbound(
        from_jid="919812345673@c.us",
        body_text="haan bhai batao",
        session="default",
        raw_jid="919812345673@c.us",
        push_name="Sunny",
    )

    async with SessionLocal() as db:
        entry = (await db.execute(
            select(ShortlistEntry).where(ShortlistEntry.candidate_id == cand_id)
        )).scalars().first()
        assert entry.job_id == bucket_id                     # still waiting in bucket

    assert sent, "the agent must reply with the role menu"
    menu = sent[-1]["text"]
    assert "Sales Manager" in menu and "Automation Engineer" in menu
