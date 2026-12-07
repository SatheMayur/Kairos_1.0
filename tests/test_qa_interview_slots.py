"""QA defect fixes: interview slots must be free, in the future, and confirmed on purpose."""
import json
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.candidate import Candidate, CandidateSource
from app.models.interview import (
    CandidateConfirmationStatus,
    Interview,
    InterviewRound,
    InterviewStatus,
)
from app.models.job import Job
from app.models.wa_queue import WAQueue
from app.services import scheduling
from app.services.post_interview import NO_CONFIRM_HOURS, process_completed_interviews
from app.services.scheduling import (
    SlotUnavailable,
    confirm_interview_slot,
    generate_slots,
    parse_slot,
    propose_interview_slots,
)
from app.utils.interview_format import ist_to_utc, utc_to_ist

SLOT_FMT = "%A, %d %B %Y %I:%M %p IST"


async def _candidate(db, n=1):
    c = Candidate(name=f"Test Person{n}", email=f"p{n}@example.com",
                  phone=f"+91987654320{n}", whatsapp=f"+91987654320{n}",
                  skills=["Python"], source=CandidateSource.MOCK)
    db.add(c)
    await db.flush()
    return c


@pytest_asyncio.fixture
async def job(db_session):
    j = Job(title="QA Engineer", company="ACME Ltd")
    db_session.add(j)
    await db_session.flush()
    return j


async def _proposal(db, candidate, job, slots_ist, *, token="tok-1", hours_since_request=1):
    iv = Interview(
        candidate_id=candidate.id, job_id=job.id, round=InterviewRound.FACE_TO_FACE,
        status=InterviewStatus.PROPOSED,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        proposed_slots=json.dumps([s.strftime(SLOT_FMT) for s in slots_ist]),
        confirmation_token=token, confirmation_attempt_count=1,
        proposed_at=datetime.utcnow() - timedelta(hours=hours_since_request + 1),
        last_confirmation_request_at=datetime.utcnow() - timedelta(hours=hours_since_request),
    )
    db.add(iv)
    await db.flush()
    return iv


def _future_ist(days=3, hour=11):
    return (utc_to_ist(datetime.utcnow()) + timedelta(days=days)).replace(
        hour=hour, minute=0, second=0, microsecond=0)


# ── Slot generation ──────────────────────────────────────────────────────────

def test_generated_slots_skip_times_already_taken():
    first = generate_slots(num_slots=3)
    again = generate_slots(num_slots=3, taken={first[0], first[1]})
    assert first[0] not in again and first[1] not in again
    assert len(again) == 3


def test_slots_generated_on_friday_evening_fall_on_the_next_working_day():
    friday_evening_utc = datetime(2026, 12, 11, 15, 0)  # a Friday, 8:30 PM IST
    slots = generate_slots(num_slots=3, now=friday_evening_utc)
    assert [s.weekday() for s in slots] == [0, 0, 0]  # Monday
    assert all(s.date() == datetime(2026, 12, 14).date() for s in slots)


# ── Confirmation guards ──────────────────────────────────────────────────────

async def test_a_slot_in_the_past_cannot_be_confirmed(db_session, job):
    cand = await _candidate(db_session)
    past = utc_to_ist(datetime.utcnow()) - timedelta(days=1)
    iv = await _proposal(db_session, cand, job, [past])
    with pytest.raises(SlotUnavailable):
        await confirm_interview_slot(token="tok-1", selected_slot_index=0, db=db_session)
    assert iv.status == InterviewStatus.PROPOSED


async def test_a_slot_another_candidate_confirmed_cannot_be_confirmed_again(db_session, job):
    slot = _future_ist()
    first = await _proposal(db_session, await _candidate(db_session, 1), job, [slot], token="tok-a")
    second = await _proposal(db_session, await _candidate(db_session, 2), job, [slot], token="tok-b")

    assert (await confirm_interview_slot(token="tok-a", selected_slot_index=0, db=db_session)
            ).status == InterviewStatus.CONFIRMED
    with pytest.raises(SlotUnavailable):
        await confirm_interview_slot(token="tok-b", selected_slot_index=0, db=db_session)
    assert second.status == InterviewStatus.PROPOSED
    assert first.scheduled_at == ist_to_utc(slot)


async def test_new_proposals_do_not_offer_a_time_that_is_already_confirmed(db_session, job):
    default_first = generate_slots(num_slots=3)[0]
    taken = Interview(
        candidate_id=(await _candidate(db_session, 1)).id, job_id=job.id,
        round=InterviewRound.FACE_TO_FACE, status=InterviewStatus.CONFIRMED,
        candidate_confirmation_status=CandidateConfirmationStatus.CONFIRMED.value,
        scheduled_at=ist_to_utc(default_first),
    )
    db_session.add(taken)
    await db_session.flush()

    iv = await propose_interview_slots(candidate=await _candidate(db_session, 2), job=job, db=db_session)
    offered = [parse_slot(s) for s in json.loads(iv.proposed_slots)]
    assert ist_to_utc(default_first) not in offered
    assert len(offered) == 3


# ── Nudges ───────────────────────────────────────────────────────────────────

async def test_nudge_replaces_slots_that_have_already_passed(db_session, job):
    cand = await _candidate(db_session)
    past = [utc_to_ist(datetime.utcnow()) - timedelta(days=1, hours=h) for h in (3, 2, 1)]
    iv = await _proposal(db_session, cand, job, past, hours_since_request=NO_CONFIRM_HOURS + 1)

    result = await process_completed_interviews(db_session)
    await db_session.flush()

    assert result["slot_nudges_sent"] == 1
    now = datetime.utcnow()
    offered = [parse_slot(s) for s in json.loads(iv.proposed_slots)]
    assert offered and all(s > now for s in offered)
    nudge = (await db_session.execute(select(WAQueue))).scalars().all()[-1].message
    for old in past:
        assert old.strftime(SLOT_FMT) not in nudge


# ── Confirmation link ────────────────────────────────────────────────────────

async def test_opening_the_confirmation_link_does_not_confirm(client, db_session, job):
    iv = await _proposal(db_session, await _candidate(db_session), job, [_future_ist()], token="tok-link")
    await db_session.commit()

    resp = await client.get("/api/v1/interviews/confirm/tok-link")
    assert resp.status_code == 200
    assert "<form" in resp.text.lower()
    await db_session.refresh(iv)
    assert iv.status == InterviewStatus.PROPOSED


async def test_pressing_confirm_on_the_link_page_confirms_the_slot(client, db_session, job):
    slot = _future_ist()
    iv = await _proposal(db_session, await _candidate(db_session), job, [slot], token="tok-link")
    await db_session.commit()

    resp = await client.post("/api/v1/interviews/confirm/tok-link", data={"slot": "0"})
    assert resp.status_code == 200
    await db_session.refresh(iv)
    assert iv.status == InterviewStatus.CONFIRMED
    assert iv.scheduled_at == ist_to_utc(slot)


async def test_confirming_a_passed_slot_by_link_is_refused_politely(client, db_session, job):
    past = utc_to_ist(datetime.utcnow()) - timedelta(days=1)
    iv = await _proposal(db_session, await _candidate(db_session), job, [past], token="tok-link")
    await db_session.commit()

    resp = await client.post("/api/v1/interviews/confirm/tok-link", data={"slot": "0"})
    assert resp.status_code == 409
    await db_session.refresh(iv)
    assert iv.status == InterviewStatus.PROPOSED


# ── WhatsApp "reply 1, 2 or 3" path ──────────────────────────────────────────

class _ExistingSession:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        return False


_FULL_DETAILS = {
    "full_name": "Kavya Rao", "designation": "HR Executive", "total_experience": "4 years",
    "current_company": "ACME", "current_ctc": "30000", "expected_ctc": "35000",
    "notice_period": "30 days", "joining_month": "January", "reason_for_change": "Growth",
    "location": "Surat", "location_comfort": "Yes", "age": 30,
}


async def _whatsapp_ready_candidate(db, monkeypatch, slots_ist):
    import app.api.webhook as webhook
    from app.models.conversation import Conversation
    from app.models.job import JobStatus
    from app.models.shortlist import ShortlistEntry, ShortlistStatus

    monkeypatch.setattr(webhook, "AsyncSessionLocal", lambda: _ExistingSession(db))
    job = Job(title="HR Executive", company="K. Girdharlal International",
              location="Ichchhapor, Surat", status=JobStatus.ACTIVE)
    db.add(job)
    await db.flush()
    cand = Candidate(name="Kavya Rao", phone="9753124680", whatsapp="9753124680",
                     source=CandidateSource.NAUKRI)
    db.add(cand)
    await db.flush()
    db.add(ShortlistEntry(job_id=job.id, candidate_id=cand.id, score=80,
                          status=ShortlistStatus.INTERESTED))
    db.add(Conversation(candidate_id=cand.id, job_id=job.id, collected=dict(_FULL_DETAILS),
                        history=[{"dir": "in", "text": "Please find my resume attached"}],
                        status="ACTIVE"))
    iv = await _proposal(db, cand, job, slots_ist, token="tok-wa")
    await db.commit()
    return job, cand, iv


async def test_whatsapp_reply_picking_a_passed_slot_gets_new_times_instead(db_session, monkeypatch):
    from app.api.wa_bridge import inbound_message

    past = utc_to_ist(datetime.utcnow()) - timedelta(days=1)
    _, _, iv = await _whatsapp_ready_candidate(db_session, monkeypatch, [past])

    result = await inbound_message({"from": "919753124680@c.us", "body": "1", "session": "default"})
    assert result["status"] == "processed"

    await db_session.refresh(iv)
    assert iv.status == InterviewStatus.PROPOSED
    now = datetime.utcnow()
    assert all(parse_slot(s) > now for s in json.loads(iv.proposed_slots))
    last = (await db_session.execute(select(WAQueue))).scalars().all()[-1].message
    assert "no longer available" in last


async def test_whatsapp_reply_picking_a_future_free_slot_still_confirms(db_session, monkeypatch):
    from app.api.wa_bridge import inbound_message

    slot = _future_ist()
    _, _, iv = await _whatsapp_ready_candidate(db_session, monkeypatch, [slot])

    await inbound_message({"from": "919753124680@c.us", "body": "1", "session": "default"})

    await db_session.refresh(iv)
    assert iv.status == InterviewStatus.CONFIRMED
    assert iv.scheduled_at == ist_to_utc(slot)


async def test_whatsapp_reply_picking_a_slot_someone_else_holds_is_refused(db_session, monkeypatch):
    from app.api.wa_bridge import inbound_message

    slot = _future_ist()
    job, _, iv = await _whatsapp_ready_candidate(db_session, monkeypatch, [slot])
    other = await _candidate(db_session, 7)
    db_session.add(Interview(
        candidate_id=other.id, job_id=job.id, round=InterviewRound.FACE_TO_FACE,
        status=InterviewStatus.CONFIRMED,
        candidate_confirmation_status=CandidateConfirmationStatus.CONFIRMED.value,
        scheduled_at=ist_to_utc(slot)))
    await db_session.commit()

    await inbound_message({"from": "919753124680@c.us", "body": "1", "session": "default"})

    await db_session.refresh(iv)
    assert iv.status == InterviewStatus.PROPOSED
    assert ist_to_utc(slot) not in [parse_slot(s) for s in json.loads(iv.proposed_slots)]
