"""Conversation-intelligence layer, Phase 1 — ownership, takeover, pre-send gate.

Acceptance criteria under test (WA_CONVERSATION_INTELLIGENCE_PLAN.md §O):
  1. AI never sends during HUMAN_OWNED — the poll gate cancels AI rows.
  2. A manual recruiter message transfers ownership and cancels pending AI replies.
  7. Every ownership change writes a conversation_event row in-transaction.
  8. Stale AI responses (version moved during composition) cannot be delivered.
  9. Handback is explicit; ESCALATED can never be exited by the system alone.
"""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.api import wa_bridge
from app.models.candidate import Candidate, CandidateSource
from app.models.conversation import Conversation
from app.models.conversation_event import ConversationEvent
from app.models.job import Job, JobStatus
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.models.wa_queue import WAQueue, WAQueueStatus
from app.services import conversation_policy as policy

H = {"x-bridge-key": wa_bridge.BRIDGE_SECRET}
PHONE = "9876543210"


@pytest.fixture(autouse=True)
def disable_throttle():
    """Disable the anti-ban send throttle so consecutive polls aren't rate-limited."""
    from app.config import get_settings
    settings = get_settings()
    old_gap = settings.wa_send_min_gap_seconds
    settings.wa_send_min_gap_seconds = 0
    wa_bridge._last_claim_ts = 0.0
    yield
    settings.wa_send_min_gap_seconds = old_gap
    wa_bridge._last_claim_ts = 0.0


async def _seed(db, *, owner_mode="AI_OWNED", version=0, **conv_kwargs):
    job = Job(title="HR Executive", company="KGI", status=JobStatus.ACTIVE)
    db.add(job)
    await db.flush()
    cand = Candidate(name="Asha P", phone=PHONE, source=CandidateSource.NAUKRI)
    db.add(cand)
    await db.flush()
    db.add(ShortlistEntry(job_id=job.id, candidate_id=cand.id, score=80,
                          status=ShortlistStatus.CONTACTED))
    conv = Conversation(candidate_id=cand.id, job_id=job.id, history=[],
                        owner_mode=owner_mode, auto_reply_enabled=(owner_mode == "AI_OWNED"),
                        version=version, **conv_kwargs)
    db.add(conv)
    await db.commit()
    return job, cand, conv


async def _events(db, conv_id, event_type=None):
    q = select(ConversationEvent).where(ConversationEvent.conversation_id == conv_id)
    if event_type:
        q = q.where(ConversationEvent.event_type == event_type)
    return (await db.execute(q)).scalars().all()


# ── State machine ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_transition_bumps_version_and_writes_event(db_session):
    _, _, conv = await _seed(db_session)
    changed = await policy.transition(db_session, conv, policy.HUMAN_OWNED,
                                      actor_type="RECRUITER", actor_id="kirti",
                                      reason="manual_send")
    await db_session.commit()
    assert changed is True
    assert conv.owner_mode == policy.HUMAN_OWNED
    assert conv.auto_reply_enabled is False
    assert conv.version == 1
    assert conv.taken_over_by == "kirti"
    assert conv.human_takeover_at is not None
    evts = await _events(db_session, conv.id, "HUMAN_TAKEOVER")
    assert len(evts) == 1
    assert evts[0].actor_id == "kirti" and evts[0].from_mode == "AI_OWNED"


@pytest.mark.asyncio
async def test_transition_same_mode_is_noop(db_session):
    _, _, conv = await _seed(db_session)
    assert await policy.transition(db_session, conv, policy.AI_OWNED,
                                   actor_type="SYSTEM") is False
    assert conv.version == 0
    assert await _events(db_session, conv.id) == []


@pytest.mark.asyncio
async def test_illegal_transition_raises(db_session):
    _, _, conv = await _seed(db_session, owner_mode="CLOSED")
    with pytest.raises(policy.IllegalTransition):
        await policy.transition(db_session, conv, policy.HUMAN_OWNED,
                                actor_type="RECRUITER", actor_id="kirti")


@pytest.mark.asyncio
async def test_escalated_can_only_be_exited_by_recruiter(db_session):
    _, _, conv = await _seed(db_session, owner_mode="ESCALATED")
    with pytest.raises(policy.IllegalTransition):
        await policy.transition(db_session, conv, policy.AI_OWNED, actor_type="SYSTEM")
    with pytest.raises(policy.IllegalTransition):
        await policy.transition(db_session, conv, policy.AI_OWNED, actor_type="AI")
    # A human CAN resolve it — and the resolution is stamped.
    assert await policy.transition(db_session, conv, policy.AI_OWNED,
                                   actor_type="RECRUITER", actor_id="kirti")
    assert conv.resolved_by == "kirti" and conv.resolved_at is not None


@pytest.mark.asyncio
async def test_stale_version_raises(db_session):
    _, _, conv = await _seed(db_session)
    # Another writer (different session/process) moved the row after our read.
    # Update via the raw Table so the ORM does NOT synchronize the new version
    # into our in-memory object — it must stay stale at 0, like a real race.
    from sqlalchemy import update as sa_update
    await db_session.execute(
        sa_update(Conversation.__table__)
        .where(Conversation.__table__.c.id == conv.id)
        .values(version=5)
    )
    with pytest.raises(policy.StaleConversation):
        await policy.transition(db_session, conv, policy.HUMAN_OWNED,
                                actor_type="RECRUITER", actor_id="kirti")


# ── Gate conditions (checkpoint 3) ───────────────────────────────────────────

def _ai_row(conv, version=0, **kw):
    return WAQueue(phone="91" + PHONE, message="hi", origin="AI",
                   conversation_id=conv.id, conversation_version=version, **kw)


@pytest.mark.asyncio
async def test_gate_blocks_every_unsafe_condition(db_session):
    _, _, conv = await _seed(db_session)
    row = _ai_row(conv)
    now = datetime.utcnow()

    ok, _ = policy.gate_check_for_send(conv, row, now)
    assert ok  # baseline: AI_OWNED, v0, no holds → sendable

    conv.owner_mode = "HUMAN_OWNED"
    assert policy.gate_check_for_send(conv, row, now) == (False, "gate:owner_mode=HUMAN_OWNED")
    conv.owner_mode = "AI_OWNED"

    conv.auto_reply_enabled = False
    assert not policy.gate_check_for_send(conv, row, now)[0]
    conv.auto_reply_enabled = True

    conv.typing_hold_until = now + timedelta(seconds=15)
    assert policy.gate_check_for_send(conv, row, now)[1] == "gate:recruiter_typing"
    conv.typing_hold_until = None

    conv.ai_hold_until = now + timedelta(seconds=60)
    assert policy.gate_check_for_send(conv, row, now)[1] == "gate:thread_open_hold"
    conv.ai_hold_until = now - timedelta(seconds=1)      # expired hold → sendable again
    assert policy.gate_check_for_send(conv, row, now)[0]

    row.requires_approval = True
    assert policy.gate_check_for_send(conv, row, now)[1] == "gate:approval_required"
    row.requires_approval = False

    conv.version = 3                                     # thread moved on → stale
    assert "stale_version" in policy.gate_check_for_send(conv, row, now)[1]


@pytest.mark.asyncio
async def test_gate_fails_closed_without_conversation(db_session):
    _, _, conv = await _seed(db_session)
    row = _ai_row(conv)
    assert policy.gate_check_for_send(None, row)[1] == "gate:conversation_missing"


@pytest.mark.asyncio
async def test_gate_ignores_human_and_system_rows(db_session):
    _, _, conv = await _seed(db_session, owner_mode="HUMAN_OWNED")
    for origin in ("HUMAN", "SYSTEM", None):
        row = WAQueue(phone="91" + PHONE, message="hi", origin=origin,
                      conversation_id=conv.id)
        assert policy.gate_check_for_send(conv, row)[0]


# ── Poll-time enforcement (acceptance 1 & 8) ─────────────────────────────────

@pytest.mark.asyncio
async def test_poll_cancels_ai_row_after_takeover(client, db_session):
    _, _, conv = await _seed(db_session)
    row = _ai_row(conv, version=0, status=WAQueueStatus.PENDING)
    db_session.add(row)
    await policy.transition(db_session, conv, policy.HUMAN_OWNED,
                            actor_type="RECRUITER", actor_id="kirti", reason="test")
    await db_session.commit()

    resp = await client.get("/api/v1/wa/poll", headers=H)
    assert resp.status_code == 200
    assert all(m["id"] != row.id for m in resp.json())
    assert row.status == WAQueueStatus.CANCELLED
    assert "gate:" in (row.cancel_reason or "")
    assert await _events(db_session, conv.id, "GATE_BLOCKED")


@pytest.mark.asyncio
async def test_poll_hands_out_fresh_ai_row(client, db_session):
    _, _, conv = await _seed(db_session)
    row = _ai_row(conv, version=0, status=WAQueueStatus.PENDING)
    db_session.add(row)
    await db_session.commit()

    resp = await client.get("/api/v1/wa/poll", headers=H)
    assert any(m["id"] == row.id for m in resp.json())
    assert row.status == WAQueueStatus.PENDING and row.claimed_at is not None


@pytest.mark.asyncio
async def test_stale_version_row_never_delivered(client, db_session):
    """Reply composed against v0; recruiter took over and handed back (v2).
    Even though the thread is AI_OWNED again, the v0 reply is from a stale
    world — it must die at the gate."""
    _, _, conv = await _seed(db_session)
    row = _ai_row(conv, version=0, status=WAQueueStatus.PENDING)
    db_session.add(row)
    await policy.transition(db_session, conv, policy.HUMAN_OWNED,
                            actor_type="RECRUITER", actor_id="kirti")
    await policy.transition(db_session, conv, policy.AI_OWNED,
                            actor_type="RECRUITER", actor_id="kirti")
    await db_session.commit()
    assert conv.owner_mode == "AI_OWNED" and conv.version == 2

    await client.get("/api/v1/wa/poll", headers=H)
    assert row.status == WAQueueStatus.CANCELLED
    assert "stale_version" in (row.cancel_reason or "")


# ── send_whatsapp checkpoint 2 (covers the immediate Cloud path) ─────────────

@pytest.mark.asyncio
async def test_send_whatsapp_blocks_ai_origin_for_human_owned(db_session):
    from app.services.whatsapp_openclaw import send_whatsapp
    _, _, conv = await _seed(db_session, owner_mode="HUMAN_OWNED")
    result = await send_whatsapp(PHONE, "AI reply", db=db_session,
                                 origin="AI", conversation_id=conv.id,
                                 conversation_version=0)
    assert result is None
    row = (await db_session.execute(
        select(WAQueue).where(WAQueue.conversation_id == conv.id)
    )).scalars().one()
    assert row.status == WAQueueStatus.CANCELLED
    assert "gate:" in (row.cancel_reason or "")


# ── Manual send = takeover + cancellation (acceptance 2 & 7) ─────────────────

@pytest.mark.asyncio
async def test_manual_send_takes_over_and_cancels_pending_ai(client, db_session):
    _, _, conv = await _seed(db_session)
    pending_ai = _ai_row(conv, version=0, status=WAQueueStatus.PENDING)
    db_session.add(pending_ai)
    await db_session.commit()

    resp = await client.post("/api/v1/wa/dashboard/send",
                             json={"phone": PHONE, "message": "Namaste, Kirti here"})
    assert resp.status_code == 200

    assert conv.owner_mode == "HUMAN_OWNED"
    assert conv.auto_reply_enabled is False
    # "test-admin" with auth configured; "owner" fallback when it isn't
    assert conv.taken_over_by in ("test-admin", "owner")
    assert conv.takeover_reason == "manual_send"
    await db_session.refresh(pending_ai)   # core UPDATE — sync the ORM copy
    assert pending_ai.status == WAQueueStatus.CANCELLED
    assert pending_ai.cancel_reason == "human_takeover"
    # The recruiter's own message queued as HUMAN and is untouched by the gate
    human_row = (await db_session.execute(
        select(WAQueue).where(WAQueue.origin == "HUMAN")
    )).scalars().one()
    assert human_row.status == WAQueueStatus.PENDING
    # Audit trail: takeover + cancellation both on the ledger
    assert await _events(db_session, conv.id, "HUMAN_TAKEOVER")
    assert await _events(db_session, conv.id, "AI_REPLY_CANCELLED")


# ── Takeover / handback endpoints (acceptance 9) ─────────────────────────────

@pytest.mark.asyncio
async def test_takeover_and_handback_endpoints(client, db_session):
    _, _, conv = await _seed(db_session)

    r = await client.post("/api/v1/wa/dashboard/takeover", json={"phone": PHONE})
    assert r.status_code == 200 and r.json()["taken_over"] == 1
    assert conv.owner_mode == "HUMAN_OWNED"

    r = await client.post("/api/v1/wa/dashboard/handback", json={"phone": PHONE})
    assert r.status_code == 200 and r.json()["handed_back"] == 1
    assert conv.owner_mode == "AI_OWNED"
    assert conv.auto_reply_enabled is True
    assert conv.taken_over_by is None


@pytest.mark.asyncio
async def test_takeover_precreates_conversation_when_none_exists(client, db_session):
    """A recruiter can claim a chat BEFORE the candidate ever replies — the
    endpoint creates the thread instead of 404ing (inbox rows show a takeover
    button even when no Conversation row exists yet)."""
    job = Job(title="HR Executive", company="KGI", status=JobStatus.ACTIVE)
    db_session.add(job)
    await db_session.flush()
    cand = Candidate(name="Asha P", phone=PHONE, source=CandidateSource.NAUKRI)
    db_session.add(cand)
    await db_session.flush()
    db_session.add(ShortlistEntry(job_id=job.id, candidate_id=cand.id, score=80,
                                  status=ShortlistStatus.CONTACTED))
    await db_session.commit()   # note: NO Conversation row

    r = await client.post("/api/v1/wa/dashboard/takeover", json={"phone": PHONE})
    assert r.status_code == 200 and r.json()["taken_over"] == 1
    conv = (await db_session.execute(
        select(Conversation).where(Conversation.candidate_id == cand.id)
    )).scalars().one()
    assert conv.owner_mode == "HUMAN_OWNED"
    assert conv.auto_reply_enabled is False


@pytest.mark.asyncio
async def test_holds_block_generation_and_expire(client, db_session):
    _, _, conv = await _seed(db_session)

    r = await client.post("/api/v1/wa/dashboard/typing", json={"phone": PHONE})
    assert r.status_code == 200 and r.json()["held"] == 1
    allowed, why = policy.ai_may_generate(conv)
    assert not allowed and why == "recruiter_typing"
    # Holds self-expire — no sweeper involved
    conv.typing_hold_until = datetime.utcnow() - timedelta(seconds=1)
    assert policy.ai_may_generate(conv)[0]

    r = await client.post("/api/v1/wa/dashboard/opened", json={"phone": PHONE})
    assert r.status_code == 200 and r.json()["held"] == 1
    assert not policy.ai_may_generate(conv)[0]
    # Opening a thread must NOT change ownership (rule 2)
    assert conv.owner_mode == "AI_OWNED"


# ── human_involved: CLOSED must not freeze the person (regression guard) ─────

@pytest.mark.asyncio
async def test_closed_thread_does_not_count_as_human_involved(db_session):
    _, _, conv = await _seed(db_session, owner_mode="CLOSED")
    held, _ = policy.human_involved(conv)
    assert held is False        # old closed thread ≠ recruiter involvement


# ── Follow-up cron skips human-held candidates ───────────────────────────────

@pytest.mark.asyncio
async def test_followups_skip_human_owned_candidate(db_session, monkeypatch):
    from app.models.outreach import OutreachLog, OutreachChannel, OutreachStatus, OutreachType
    from app.services import followup as fu
    from app.services import outreach_guard

    job, cand, conv = await _seed(db_session, owner_mode="HUMAN_OWNED")
    # A silent CONTACTED sequence, last attempt 25h ago → due for follow-up #2
    db_session.add(OutreachLog(
        candidate_id=cand.id, job_id=job.id, message="initial hello",
        channel=OutreachChannel.WHATSAPP, status=OutreachStatus.SENT,
        outreach_type=OutreachType.INITIAL_CONTACT, attempt_number=1,
        sent_at=datetime.utcnow() - timedelta(hours=25),
    ))
    await db_session.commit()
    monkeypatch.setattr(outreach_guard, "auto_outreach_block_reason",
                        lambda *a, **k: None)

    sends = []

    async def _fake_send(*a, **k):
        sends.append(1)
        return None

    monkeypatch.setattr(fu, "send_outreach", _fake_send)

    summary = await fu.send_followups(db_session)
    assert sends == []                                   # nothing went out
    assert summary.get("blocked", {}).get("human_owned", 0) >= 1
