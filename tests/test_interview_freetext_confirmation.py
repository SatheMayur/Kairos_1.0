"""Free-text interview-response classification, wired into the live webhook path.

Root cause: previously only a bare "1"/"2"/"3" digit reply could confirm an
interview slot over WhatsApp, and converse() (the AI agent) was never given
the interview record at all — so any natural-language confirm/reschedule/
decline reply was invisible to the system. These tests exercise the new
deterministic check in app.api.webhook._handle_inbound that calls
app.services.interview_status.decide_interview_action() before falling
through to converse().

decide_interview_action's confirm/decline/reschedule/time-context regexes now
also match common Hinglish (Latin-script) phrasing, not just English — see
test_freetext_hinglish_confirmation_marks_interview_confirmed below.
"""
import json
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession

from app.models.candidate import Candidate, CandidateSource
from app.models.conversation import Conversation
from app.models.interview import Interview, InterviewStatus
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


async def _seed_candidate_with_open_interview(db, *, phone: str, status: InterviewStatus):
    job = Job(title="Sales Manager – Lithium Battery", status=JobStatus.ACTIVE)
    db.add(job)
    await db.flush()
    cand = Candidate(name="Ashish Gupta", phone=phone, whatsapp=phone,
                     source=CandidateSource.MANUAL)
    db.add(cand)
    await db.flush()
    entry = ShortlistEntry(candidate_id=cand.id, job_id=job.id, score=0,
                           status=ShortlistStatus.INTERVIEW_PENDING)
    db.add(entry)
    slots = [(datetime.utcnow() + timedelta(days=1)).isoformat()]
    interview = Interview(
        candidate_id=cand.id, job_id=job.id, status=status,
        proposed_slots=json.dumps(slots),
        candidate_confirmation_status="PENDING",
        confirmation_attempt_count=1,
    )
    db.add(interview)
    db.add(Conversation(candidate_id=cand.id, job_id=job.id, status="ACTIVE",
                        collected={}, history=[]))
    await db.commit()
    return cand.id, job.id, entry.id, interview.id


@pytest.mark.asyncio
async def test_freetext_english_confirmation_marks_interview_confirmed(wa_env):
    """A natural-language confirmation (not a bare digit) must confirm the
    interview and the shortlist entry — this previously required "1"/"2"/"3"."""
    from app.api.webhook import _handle_inbound

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        cand_id, job_id, entry_id, interview_id = await _seed_candidate_with_open_interview(
            db, phone="9812349001", status=InterviewStatus.AWAITING_CONFIRMATION,
        )

    await _handle_inbound(
        from_jid="919812349001@c.us",
        body_text="Yes, confirmed! I will attend tomorrow at 11:30 am.",
        session="default",
        raw_jid="919812349001@c.us",
        push_name="Ashish",
    )

    async with SessionLocal() as db:
        entry = await db.get(ShortlistEntry, entry_id)
        interview = await db.get(Interview, interview_id)
        assert entry.status == ShortlistStatus.INTERVIEW_CONFIRMED
        assert interview.status == InterviewStatus.CONFIRMED
        assert interview.confirmation_source == "WHATSAPP"

    assert sent, "a confirmation reply must be sent"
    assert "Confirmed" in sent[-1]["text"]


@pytest.mark.asyncio
async def test_freetext_hinglish_confirmation_marks_interview_confirmed(wa_env):
    """The exact Hinglish attendance-confirmation case that originally motivated
    this fix — it must confirm end-to-end through the real webhook, not just
    inside decide_interview_action() in isolation."""
    from app.api.webhook import _handle_inbound

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        cand_id, job_id, entry_id, interview_id = await _seed_candidate_with_open_interview(
            db, phone="9812349004", status=InterviewStatus.AWAITING_CONFIRMATION,
        )

    await _handle_inbound(
        from_jid="919812349004@c.us",
        body_text="Kal subah 11:30 baje interview ke liye pahoch jaunga",
        session="default",
        raw_jid="919812349004@c.us",
        push_name="Ashish",
    )

    async with SessionLocal() as db:
        entry = await db.get(ShortlistEntry, entry_id)
        interview = await db.get(Interview, interview_id)
        assert entry.status == ShortlistStatus.INTERVIEW_CONFIRMED
        assert interview.status == InterviewStatus.CONFIRMED

    assert sent and "Confirmed" in sent[-1]["text"]


@pytest.mark.asyncio
async def test_freetext_reschedule_request_escalates_without_autoconfirming(wa_env):
    """A reschedule request must NOT be treated as a confirmation, and must
    flag the thread for human follow-up instead of silently repeating."""
    from app.api.webhook import _handle_inbound

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        cand_id, job_id, entry_id, interview_id = await _seed_candidate_with_open_interview(
            db, phone="9812349002", status=InterviewStatus.PROPOSED,
        )

    await _handle_inbound(
        from_jid="919812349002@c.us",
        body_text="Can we reschedule to another time? Tomorrow doesn't work for me.",
        session="default",
        raw_jid="919812349002@c.us",
        push_name="Ashish",
    )

    async with SessionLocal() as db:
        entry = await db.get(ShortlistEntry, entry_id)
        interview = await db.get(Interview, interview_id)
        conv = (await db.execute(
            select(Conversation).where(Conversation.candidate_id == cand_id)
        )).scalars().first()
        assert interview.status == InterviewStatus.RESCHEDULE_REQUESTED
        assert entry.status != ShortlistStatus.INTERVIEW_CONFIRMED
        assert conv.needs_human is True

    assert sent, "the candidate must get an acknowledgement, not silence"
    assert "confirm" not in sent[-1]["text"].lower() or "preferred" in sent[-1]["text"].lower()


@pytest.mark.asyncio
async def test_link_not_working_offers_digit_reply_without_denying_it_was_sent(wa_env):
    """Live incident: a candidate said the confirmation link wasn't working, and
    the AI replied "we haven't shared any slot link" — false, and worse than
    unhelpful. This must be handled deterministically: acknowledge the link
    issue and offer the 1/2/3 WhatsApp reply instead, never denying a link
    was sent."""
    from app.api.webhook import _handle_inbound

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        cand_id, job_id, entry_id, interview_id = await _seed_candidate_with_open_interview(
            db, phone="9812349003", status=InterviewStatus.PROPOSED,
        )

    await _handle_inbound(
        from_jid="919812349003@c.us",
        body_text="slot link is not working..",
        session="default",
        raw_jid="919812349003@c.us",
        push_name="Ashish",
    )

    assert sent, "candidate must get a reply"
    reply = sent[-1]["text"]
    assert "haven't shared" not in reply.lower() and "we haven't sent" not in reply.lower()
    assert "*1*" in reply and "*2*" in reply and "*3*" in reply

    async with SessionLocal() as db:
        interview = await db.get(Interview, interview_id)
        # Must not be silently confirmed/altered just because the link came up.
        assert interview.status == InterviewStatus.PROPOSED


@pytest.mark.asyncio
async def test_ai_promise_to_check_with_hr_forces_escalation_on_second_stall(wa_env, monkeypatch):
    """Live incident: the AI told a candidate "I'll need to check with the HR
    team... I'll get back to you" about a reschedule request, but never set
    needs_human=True — so the conversation stayed AI_OWNED and the bot kept
    repeating the identical stall for a week across six replies.

    The first such stall is usually just normal screening completion, so it
    should NOT immediately escalate (that would flood the queue with routine
    cases) — but the SECOND one means nobody followed up the first time, and
    that must force escalation regardless of what the model's own
    needs_human flag says."""
    from app.models.job import Job, JobStatus
    import app.api.webhook as webhook
    from app.api.webhook import _handle_inbound

    async def fake_converse(**kwargs):
        return {
            "intent": "RESCHEDULE",
            "action": "answer",
            "reply": ("I've noted your request. I'll need to check with the HR team "
                      "to confirm if this slot is available. I'll get back to you soon."),
            "collected": kwargs.get("collected") or {},
            "needs_human": False,
        }

    monkeypatch.setattr(webhook, "converse", fake_converse)

    SessionLocal, sent = wa_env
    async with SessionLocal() as db:
        job = Job(title="AI & Process Automation Engineer", status=JobStatus.ACTIVE)
        db.add(job)
        await db.flush()
        cand = Candidate(name="Harshal Test", phone="9812349010", whatsapp="9812349010",
                         source=CandidateSource.MANUAL)
        db.add(cand)
        await db.flush()
        db.add(ShortlistEntry(candidate_id=cand.id, job_id=job.id, score=0,
                              status=ShortlistStatus.CONTACTED))
        db.add(Conversation(candidate_id=cand.id, job_id=job.id, status="ACTIVE",
                            collected={}, history=[]))
        await db.commit()
        cand_id = cand.id

    # First stall: noted, but not escalated yet — this is the normal case.
    await _handle_inbound(
        from_jid="919812349010@c.us",
        body_text="Please extend my slot timings to 20 july 11:00 AM please",
        session="default",
        raw_jid="919812349010@c.us",
        push_name="Harshal",
    )

    assert sent and "check with the HR team" in sent[-1]["text"]
    async with SessionLocal() as db:
        conv = (await db.execute(
            select(Conversation).where(Conversation.candidate_id == cand_id)
        )).scalars().first()
        assert conv.needs_human is False
        assert conv.owner_mode == "AI_OWNED"
        assert conv.collected.get("_stall_count") == 1

    # Second stall on the same conversation: nobody followed up — escalate.
    await _handle_inbound(
        from_jid="919812349010@c.us",
        body_text="Any update on this?",
        session="default",
        raw_jid="919812349010@c.us",
        push_name="Harshal",
    )

    async with SessionLocal() as db:
        conv = (await db.execute(
            select(Conversation).where(Conversation.candidate_id == cand_id)
        )).scalars().first()
        assert conv.needs_human is True
        assert conv.owner_mode == "SHARED_ASSIST"
