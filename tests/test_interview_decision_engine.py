from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.candidate import Candidate, CandidateSource
from app.models.interview import (
    CandidateConfirmationStatus,
    Interview,
    InterviewStatus,
    InterviewStatusHistory,
)
from app.models.job import Job
from app.services.interview_status import (
    apply_manual_interview_status,
    build_interview_counts,
    decide_interview_action,
    mark_interview_confirmed,
)


async def _candidate_job(db_session):
    candidate = Candidate(
        name="Decision Candidate",
        phone="919999999999",
        source=CandidateSource.MANUAL,
    )
    job = Job(title="Process Engineer", company="KGL")
    db_session.add_all([candidate, job])
    await db_session.flush()
    return candidate, job


@pytest.mark.asyncio
async def test_proposed_interview_counts_as_awaiting_confirmation(db_session):
    candidate, job = await _candidate_job(db_session)
    interview = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.PROPOSED,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        proposed_slots='["22 July 2026 11:00 AM IST"]',
    )
    db_session.add(interview)
    await db_session.flush()

    counts = build_interview_counts([interview], now=datetime(2026, 7, 21, 6, 0, 0))

    assert counts["total_records"] == 1
    assert counts["awaiting_confirmation"] == 1
    assert counts["confirmed_upcoming"] == 0
    assert counts["interview_today"] == 0


@pytest.mark.asyncio
async def test_ambiguous_okay_is_not_confirmation(db_session):
    candidate, job = await _candidate_job(db_session)
    interview = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.PROPOSED,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        proposed_slots='["22 July 2026 11:00 AM IST"]',
    )

    decision = decide_interview_action(
        interview=interview,
        candidate_response_text="Okay",
        candidate_message_id="wamid.okay",
    )

    assert decision["action"] == "SEND_CLARIFICATION"
    assert decision["candidate_confirmation_status"] == "PENDING"
    assert decision["count_bucket"] == "AWAITING_CONFIRMATION"
    assert decision["auto_send"] is True


@pytest.mark.asyncio
async def test_explicit_confirmation_requires_date_or_time_context(db_session):
    candidate, job = await _candidate_job(db_session)
    scheduled_at = datetime.utcnow() + timedelta(days=1)
    interview = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.PROPOSED,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        scheduled_at=scheduled_at,
        proposed_slots='["22 July 2026 11:00 AM IST"]',
    )

    decision = decide_interview_action(
        interview=interview,
        candidate_response_text="Yes, I will attend tomorrow at 11 AM.",
        candidate_message_id="wamid.confirm",
    )

    assert decision["action"] == "MARK_CONFIRMED"
    assert decision["interview_status"] == "CONFIRMED"
    assert decision["candidate_confirmation_status"] == "CONFIRMED"


@pytest.mark.asyncio
async def test_hinglish_confirmation_is_recognized(db_session):
    """Candidates overwhelmingly reply in Hinglish, not English — a
    transliterated confirmation must match just like the English phrasing."""
    candidate, job = await _candidate_job(db_session)
    scheduled_at = datetime.utcnow() + timedelta(days=1)
    interview = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.AWAITING_CONFIRMATION,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        scheduled_at=scheduled_at,
        proposed_slots='["22 July 2026 11:30 AM IST"]',
    )

    decision = decide_interview_action(
        interview=interview,
        candidate_response_text="Kal subah 11:30 baje interview ke liye pahoch jaunga",
        candidate_message_id="wamid.hinglish-confirm",
    )

    assert decision["action"] == "MARK_CONFIRMED"
    assert decision["candidate_confirmation_status"] == "CONFIRMED"


@pytest.mark.asyncio
async def test_extend_slot_timing_phrasing_is_recognized_as_reschedule(db_session):
    """Live incident: 'Please can you extend my slot timings to 20 july 11:00
    AM please' was never recognized as a reschedule request at all — it fell
    through to the AI, which promised to 'check with HR' and then repeated
    that same stall for a week."""
    candidate, job = await _candidate_job(db_session)
    interview = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.CONFIRMED,
        candidate_confirmation_status=CandidateConfirmationStatus.CONFIRMED.value,
        scheduled_at=datetime(2026, 7, 1, 5, 30),
        proposed_slots='["Wednesday, 01 July 2026 11:00 AM IST"]',
    )

    decision = decide_interview_action(
        interview=interview,
        candidate_response_text="Please can you extend my slot timings to 20 july 11:00 AM please",
    )

    assert decision["action"] == "MARK_RESCHEDULE_REQUESTED"


@pytest.mark.asyncio
async def test_hinglish_decline_is_not_mistaken_for_confirmation(db_session):
    candidate, job = await _candidate_job(db_session)
    interview = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.PROPOSED,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        proposed_slots='["22 July 2026 11:00 AM IST"]',
    )

    decision = decide_interview_action(
        interview=interview,
        candidate_response_text="Sorry, kal main nahi aa sakta, kuch kaam aa gaya",
    )

    assert decision["action"] == "MARK_DECLINED"


@pytest.mark.asyncio
async def test_hinglish_reschedule_request_is_recognized(db_session):
    candidate, job = await _candidate_job(db_session)
    interview = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.PROPOSED,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        proposed_slots='["22 July 2026 11:00 AM IST"]',
    )

    decision = decide_interview_action(
        interview=interview,
        candidate_response_text="Kal nahi ho payega, koi aur time de dijiye",
    )

    assert decision["action"] == "MARK_RESCHEDULE_REQUESTED"


@pytest.mark.asyncio
async def test_reschedule_request_wins_over_bare_no(db_session):
    candidate, job = await _candidate_job(db_session)
    interview = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.PROPOSED,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        proposed_slots='["22 July 2026 11:00 AM IST"]',
    )

    decision = decide_interview_action(
        interview=interview,
        candidate_response_text="No, tomorrow possible but after 3 pm",
    )

    assert decision["action"] == "MARK_RESCHEDULE_REQUESTED"
    assert decision["candidate_confirmation_status"] == "RESCHEDULE_REQUESTED"


@pytest.mark.asyncio
async def test_counts_separate_confirmed_today_completed_and_cancelled(db_session):
    candidate, job = await _candidate_job(db_session)
    now = datetime(2026, 7, 21, 6, 0, 0)
    today = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.CONFIRMED,
        candidate_confirmation_status=CandidateConfirmationStatus.CONFIRMED.value,
        scheduled_at=now + timedelta(hours=2),
        confirmed_at=now,
    )
    completed = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.COMPLETED,
        candidate_confirmation_status=CandidateConfirmationStatus.CONFIRMED.value,
        scheduled_at=now - timedelta(days=1),
        completed_at=now,
    )
    cancelled = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.CANCELLED,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        cancelled_at=now,
    )
    db_session.add_all([today, completed, cancelled])
    await db_session.flush()

    counts = build_interview_counts([today, completed, cancelled], now=now)

    assert counts["confirmed_upcoming"] == 1
    assert counts["interview_today"] == 1
    assert counts["completed"] == 1
    assert counts["cancelled"] == 1


@pytest.mark.asyncio
async def test_interview_status_history_records_status_and_confirmation_changes(db_session):
    candidate, job = await _candidate_job(db_session)
    interview = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.PROPOSED,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        proposed_slots='["22 July 2026 11:00 AM IST"]',
    )
    db_session.add(interview)
    await db_session.flush()

    mark_interview_confirmed(
        interview,
        scheduled_at=datetime.utcnow() + timedelta(days=1),
        source="WHATSAPP",
        confirmation_message_id="wamid.123",
        response_text="Confirmed for tomorrow at 11 AM",
    )
    await db_session.commit()

    rows = (await db_session.execute(
        select(InterviewStatusHistory)
        .where(InterviewStatusHistory.interview_id == interview.id)
        .order_by(InterviewStatusHistory.changed_at)
    )).scalars().all()

    assert len(rows) == 2
    assert rows[0].from_status is None
    assert rows[0].to_status == InterviewStatus.PROPOSED
    assert rows[1].from_status == InterviewStatus.PROPOSED
    assert rows[1].to_status == InterviewStatus.CONFIRMED
    assert rows[1].from_candidate_confirmation_status == "PENDING"
    assert rows[1].to_candidate_confirmation_status == "CONFIRMED"
    assert rows[1].source_message_id == "wamid.123"


@pytest.mark.asyncio
async def test_manual_completed_sets_completed_at_and_attendance(db_session):
    candidate, job = await _candidate_job(db_session)
    interview = Interview(
        candidate_id=candidate.id,
        job_id=job.id,
        status=InterviewStatus.CONFIRMED,
        candidate_confirmation_status=CandidateConfirmationStatus.CONFIRMED.value,
        scheduled_at=datetime.utcnow() - timedelta(hours=2),
    )
    db_session.add(interview)
    await db_session.flush()

    apply_manual_interview_status(interview, InterviewStatus.COMPLETED)

    assert interview.completed_at is not None
    assert interview.attendance_marked is True
    assert interview.candidate_confirmation_status == "CONFIRMED"
