"""24h follow-up cadence: timing, 3-attempt cap, idempotency, stop conditions."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job, JobStatus
from app.models.outreach import OutreachChannel, OutreachLog, OutreachStatus, OutreachType
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.services.followup import send_followups, _idem_key


async def _setup(db, *, hours_ago: float, job_status=JobStatus.ACTIVE):
    # Rule-complete pair: the follow-up cadence now runs the same eligibility
    # guard as initial outreach, so the fixture must genuinely pass the rules.
    cand = Candidate(name="Cadence Test", email="cadence@test.in",
                     phone="+919812345000", whatsapp="+919812345000",
                     source=CandidateSource.NAUKRI, source_ref="naukri:CAD1:k",
                     location="Surat", expected_salary=25000.0,
                     experience_years=2.0, current_role="Design Engineer",
                     skills=["AutoCAD", "SolidWorks"])
    job = Job(title="Design Engineer", location="Surat", status=job_status,
              salary_min=15000, salary_max=30000, experience_min=1.0,
              experience_max=4.0, skills=["AutoCAD", "Testing"])
    db.add_all([cand, job])
    await db.flush()
    entry = ShortlistEntry(candidate_id=cand.id, job_id=job.id, score=70,
                           status=ShortlistStatus.CONTACTED,
                           relationship_type="SOURCED")
    initial = OutreachLog(
        candidate_id=cand.id, job_id=job.id, channel=OutreachChannel.WHATSAPP,
        outreach_type=OutreachType.INITIAL_CONTACT, message="hi",
        status=OutreachStatus.SENT, attempt_number=1,
        sent_at=datetime.utcnow() - timedelta(hours=hours_ago),
    )
    db.add_all([entry, initial])
    await db.flush()
    return cand, job, entry


async def _fu_logs(db, cand, job):
    return (await db.execute(select(OutreachLog).where(
        OutreachLog.candidate_id == cand.id, OutreachLog.job_id == job.id,
        OutreachLog.outreach_type == OutreachType.FOLLOW_UP,
        OutreachLog.status == OutreachStatus.SENT,
    ))).scalars().all()


async def test_no_followup_before_24h(db_session):
    cand, job, _ = await _setup(db_session, hours_ago=23)
    summary = await send_followups(db_session)
    assert summary["followup1_sent"] == 0
    assert await _fu_logs(db_session, cand, job) == []


async def test_followup_sent_after_24h_and_idempotent(db_session):
    cand, job, _ = await _setup(db_session, hours_ago=25)
    summary = await send_followups(db_session)
    assert summary["followup1_sent"] == 1
    first_run = await _fu_logs(db_session, cand, job)
    assert {l.attempt_number for l in first_run} == {2}

    # Second run within the hour: idempotency keys + 24h anchor → nothing new.
    summary2 = await send_followups(db_session)
    assert summary2["followup1_sent"] == 0
    assert len(await _fu_logs(db_session, cand, job)) == len(first_run)


async def test_reply_stops_cadence(db_session):
    cand, job, _ = await _setup(db_session, hours_ago=48)
    db_session.add(OutreachLog(
        candidate_id=cand.id, job_id=job.id, channel=OutreachChannel.WHATSAPP,
        outreach_type=OutreachType.INITIAL_CONTACT, message="hi",
        status=OutreachStatus.REPLIED, reply_text="interested",
        sent_at=datetime.utcnow() - timedelta(hours=40),
    ))
    await db_session.flush()
    summary = await send_followups(db_session)
    assert summary["followup1_sent"] == 0
    assert await _fu_logs(db_session, cand, job) == []


async def test_paused_job_stops_cadence(db_session):
    cand, job, _ = await _setup(db_session, hours_ago=30, job_status=JobStatus.PAUSED)
    summary = await send_followups(db_session)
    assert summary["followup1_sent"] == 0
    assert await _fu_logs(db_session, cand, job) == []


async def test_exhausted_after_three_attempts_no_attempt_four(db_session):
    cand, job, entry = await _setup(db_session, hours_ago=80)
    # Attempts 2 and 3 already sent (attempt 3 finished 26h ago).
    for attempt, hrs in ((2, 52), (3, 26)):
        db_session.add(OutreachLog(
            candidate_id=cand.id, job_id=job.id, channel=OutreachChannel.EMAIL,
            outreach_type=OutreachType.FOLLOW_UP, message="fu",
            status=OutreachStatus.SENT, attempt_number=attempt,
            idempotency_key=_idem_key(cand.id, job.id, attempt, "EMAIL"),
            sent_at=datetime.utcnow() - timedelta(hours=hrs),
        ))
    await db_session.flush()

    summary = await send_followups(db_session)
    assert summary["exhausted"] == 1
    assert entry.status == ShortlistStatus.NO_RESPONSE
    # No attempt 4 anywhere.
    all_logs = await _fu_logs(db_session, cand, job)
    assert all(l.attempt_number in (2, 3) for l in all_logs)

    # Running again changes nothing (entry no longer CONTACTED).
    summary2 = await send_followups(db_session)
    assert summary2["exhausted"] == 0


async def test_contactless_candidate_blocked_before_any_send(db_session):
    """No usable contact → the guard blocks BEFORE any send attempt: no logs,
    no wasted attempt, reason recorded for HR."""
    # No email/phone AND no portal ref → nothing to send through.
    cand = Candidate(name="No Contact FU", source=CandidateSource.MANUAL,
                     phone=None, whatsapp=None, email=None, source_ref=None)
    job = Job(title="Design Engineer", location="Surat", status=JobStatus.ACTIVE,
              salary_max=30000)
    db_session.add_all([cand, job])
    await db_session.flush()
    entry = ShortlistEntry(candidate_id=cand.id, job_id=job.id, score=50,
                           status=ShortlistStatus.CONTACTED,
                           relationship_type="SOURCED")
    db_session.add(entry)
    db_session.add(OutreachLog(
        candidate_id=cand.id, job_id=job.id, channel=OutreachChannel.EMAIL,
        outreach_type=OutreachType.INITIAL_CONTACT, message="hi",
        status=OutreachStatus.SENT, attempt_number=1,
        sent_at=datetime.utcnow() - timedelta(hours=30),
    ))
    await db_session.flush()

    summary = await send_followups(db_session)
    assert summary["followup1_sent"] == 0
    assert summary["blocked"].get("CONTACT_NOT_AVAILABLE") == 1
    assert entry.score_breakdown["outreach_blocked"]["reason"] == "CONTACT_NOT_AVAILABLE"
    # Blocked before sending: zero follow-up logs of any status.
    fu = (await db_session.execute(select(OutreachLog).where(
        OutreachLog.candidate_id == cand.id,
        OutreachLog.outreach_type == OutreachType.FOLLOW_UP,
    ))).scalars().all()
    assert fu == []


async def test_sequences_are_per_job(db_session):
    """Attempts for job A never bleed into job B's sequence."""
    cand, job_a, _ = await _setup(db_session, hours_ago=30)
    # Second job the same candidate genuinely passes rules for.
    job_b = Job(title="Design Engineer (CAD)", location="Surat", status=JobStatus.ACTIVE,
                salary_min=15000, salary_max=40000, experience_min=1.0,
                experience_max=4.0, skills=["AutoCAD"])
    db_session.add(job_b)
    await db_session.flush()
    db_session.add(ShortlistEntry(candidate_id=cand.id, job_id=job_b.id, score=60,
                                  status=ShortlistStatus.CONTACTED,
                                  relationship_type="SOURCED"))
    db_session.add(OutreachLog(
        candidate_id=cand.id, job_id=job_b.id, channel=OutreachChannel.EMAIL,
        outreach_type=OutreachType.INITIAL_CONTACT, message="hi",
        status=OutreachStatus.SENT, attempt_number=1,
        sent_at=datetime.utcnow() - timedelta(hours=25),
    ))
    await db_session.flush()

    await send_followups(db_session)
    logs_a = await _fu_logs(db_session, cand, job_a)
    logs_b = await _fu_logs(db_session, cand, job_b)
    assert {l.attempt_number for l in logs_a} == {2}
    assert {l.attempt_number for l in logs_b} == {2}


async def test_initial_contact_gets_attempt_number_one(db_session):
    from app.services.outreach import send_outreach
    cand = Candidate(name="Init One", email="init1@test.in", phone="+919812345001",
                     source=CandidateSource.MANUAL)
    job = Job(title="Design Engineer", location="Surat", salary_max=30000)
    db_session.add_all([cand, job])
    await db_session.flush()
    log = await send_outreach(candidate=cand, job=job, channel=OutreachChannel.EMAIL,
                              outreach_type=OutreachType.INITIAL_CONTACT,
                              db=db_session, subject="s", body="b")
    assert log.attempt_number == 1
