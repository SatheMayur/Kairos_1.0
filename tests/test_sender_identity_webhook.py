"""Sender-identity gate wired into the live webhook path (Track A).

Reproduces the confirmed live incident: candidate Rahul Srivastava's number
sent back a WhatsApp Business auto-reply ("Nirmaya Care" via whatauto.ai)
that the pipeline logged and would have processed as his own reply. These
tests prove the gate stops recruitment logic before it runs, while a genuine
candidate reply on the same conversation continues to work exactly as before.
"""
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.candidate import Candidate, CandidateSource
from app.models.conversation import Conversation
from app.models.job import Job, JobStatus
from app.models.sender_identity import IdentityReview, SenderIdentityCheck
from app.models.shortlist import ShortlistEntry, ShortlistStatus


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
        return "queued:test"

    monkeypatch.setattr(webhook, "send_whatsapp", fake_send)

    import app.services.llm as llm
    monkeypatch.setattr(llm, "llm_provider", lambda: "none")

    yield SessionLocal, sent

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


async def _seed(db, *, phone: str, entry_status=ShortlistStatus.CONTACTED):
    job = Job(title="Sales Manager – Lithium Battery", status=JobStatus.ACTIVE)
    db.add(job)
    await db.flush()
    cand = Candidate(name="Rahul Srivastava", phone=phone, whatsapp=phone,
                     source=CandidateSource.APNA)
    db.add(cand)
    await db.flush()
    entry = ShortlistEntry(candidate_id=cand.id, job_id=job.id, score=0, status=entry_status)
    db.add(entry)
    await db.commit()
    return cand.id, job.id, entry.id


@pytest.mark.asyncio
async def test_business_auto_reply_does_not_advance_recruitment_stage(wa_env):
    from app.api.webhook import _handle_inbound

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        cand_id, job_id, entry_id = await _seed(db, phone="9512881595")

    await _handle_inbound(
        from_jid="919512881595@c.us",
        body_text="*Auto Reply* \nWelcome to Nirmaya Care\nwhatauto.ai",
        session="default",
        raw_jid="919512881595@c.us",
        push_name="Nirmaya Care",
    )

    # No AI reply must have been generated for a non-candidate sender.
    assert sent == []

    async with SessionLocal() as db:
        entry = await db.get(ShortlistEntry, entry_id)
        assert entry.status == ShortlistStatus.CONTACTED  # unchanged

        check = (await db.execute(
            select(SenderIdentityCheck).where(SenderIdentityCheck.candidate_id == cand_id)
        )).scalars().first()
        assert check is not None
        assert check.sender_type == "AUTOMATED_BOT"
        assert check.automation_allowed is False

        review = (await db.execute(
            select(IdentityReview).where(IdentityReview.candidate_id == cand_id)
        )).scalars().first()
        assert review is not None
        assert review.review_status == "OPEN"

        conv = (await db.execute(
            select(Conversation).where(Conversation.candidate_id == cand_id)
        )).scalars().first()
        # Message is preserved (visible in the chat), just not acted on.
        assert any("Nirmaya Care" in (h.get("text") or "") for h in conv.history)


@pytest.mark.asyncio
async def test_repeated_business_auto_reply_does_not_pile_up_review_rows(wa_env):
    """Brief Test 9: a repeating promotional auto-reply must not create a new
    review row (or a new AI reply) every single time."""
    from app.api.webhook import _handle_inbound

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        cand_id, job_id, entry_id = await _seed(db, phone="9512881596")

    for _ in range(3):
        await _handle_inbound(
            from_jid="919512881596@c.us",
            body_text="*Auto Reply* \nWelcome to Nirmaya Care\nwhatauto.ai",
            session="default",
            raw_jid="919512881596@c.us",
            push_name="Nirmaya Care",
        )

    assert sent == []
    async with SessionLocal() as db:
        reviews = (await db.execute(
            select(IdentityReview).where(IdentityReview.candidate_id == cand_id)
        )).scalars().all()
        assert len(reviews) == 1  # not one per repeat

        checks = (await db.execute(
            select(SenderIdentityCheck).where(SenderIdentityCheck.candidate_id == cand_id)
        )).scalars().all()
        assert len(checks) == 3  # full audit trail still recorded every time


@pytest.mark.asyncio
async def test_genuine_candidate_reply_still_works_unchanged(wa_env):
    """Regression guard: a real candidate reply on the same code path must
    continue to work exactly as before this change."""
    from app.api.webhook import _handle_inbound

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        cand_id, job_id, entry_id = await _seed(db, phone="9512881597")

    await _handle_inbound(
        from_jid="919512881597@c.us",
        body_text="Yes I am interested, please share more details.",
        session="default",
        raw_jid="919512881597@c.us",
        push_name="Rahul",
    )

    assert sent, "a genuine candidate reply must still get a response"

    async with SessionLocal() as db:
        check = (await db.execute(
            select(SenderIdentityCheck).where(SenderIdentityCheck.candidate_id == cand_id)
        )).scalars().first()
        assert check.sender_type == "VERIFIED_CANDIDATE"
        assert check.automation_allowed is True

        review = (await db.execute(
            select(IdentityReview).where(IdentityReview.candidate_id == cand_id)
        )).scalars().first()
        assert review is None
