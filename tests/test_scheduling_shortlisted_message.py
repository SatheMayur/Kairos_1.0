"""WhatsApp reply document, Steps 4-5: candidates should be told they're
shortlisted and asked if they're available for a face-to-face interview.

Business decision (confirmed with Kirti): keep the faster system-proposes-
3-slots mechanic rather than rebuilding the document's separate "share your
preferred date, HR confirms" round-trip — but stop skipping the shortlisted
framing entirely. This test locks in that the "shortlisted... available for
a face-to-face interview" language now appears in the same message that
offers the 3 slots.
"""
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.candidate import Candidate, CandidateSource
from app.models.conversation import Conversation
from app.models.job import Job, JobStatus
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


@pytest.mark.asyncio
async def test_schedule_action_tells_candidate_they_are_shortlisted(wa_env):
    from app.api.webhook import _handle_inbound

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        job = Job(title="Process Engineer", company="KGL", status=JobStatus.ACTIVE)
        db.add(job)
        await db.flush()
        cand = Candidate(name="Arjun Patel", phone="9812349100", whatsapp="9812349100",
                         source=CandidateSource.MANUAL)
        db.add(cand)
        await db.flush()
        db.add(ShortlistEntry(candidate_id=cand.id, job_id=job.id, score=60,
                              status=ShortlistStatus.CONTACTED))
        # Screening already asked, and every required detail already
        # collected — the next reply should move straight to "schedule".
        collected = {
            "_asked": True,
            "full_name": "Arjun Patel", "designation": "Engineer",
            "total_experience": "5 years", "current_company": "Acme",
            "current_ctc": "5 LPA", "expected_ctc": "7 LPA",
            "notice_period": "30 days", "joining_month": "August",
            "reason_for_change": "growth", "location": "Surat",
            "location_comfort": "Yes", "age": 28,
        }
        db.add(Conversation(candidate_id=cand.id, job_id=job.id, status="ACTIVE",
                            collected=collected, history=[]))
        await db.commit()

    await _handle_inbound(
        from_jid="919812349100@c.us",
        body_text="Yes that all sounds good",
        session="default",
        raw_jid="919812349100@c.us",
        push_name="Arjun",
    )

    assert sent, "a scheduling reply must be sent"
    reply = sent[-1]["text"]
    assert "shortlisted" in reply.lower()
    assert "available for a face-to-face interview" in reply.lower()
    # Still offers the (kept) 3-slot picker, not the document's separate ask.
    assert "reply with" in reply.lower()
    assert "*1*" in reply and "*2*" in reply and "*3*" in reply
