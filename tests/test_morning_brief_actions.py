"""Morning Briefing "Needs your attention" — pure workflow-state rules.

Regression for the bug where COMPLETED interviews appeared forever: the
Interview row stays COMPLETED after the outcome is submitted, and the old
count was `sum(status == COMPLETED)`, so logged interviews never left the
briefing. The rules are state-based (no dates):

  outcome pending  = COMPLETED + outcome NOT submitted + pipeline undecided + job active
  needs scheduling = INTERESTED + no open interview for the pair + job active
"""
import pytest

from app.models.candidate import Candidate, CandidateSource
from app.models.interview import Interview, InterviewRound, InterviewStatus
from app.models.job import Job, JobStatus
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.services.agent_memory import build_morning_brief


async def _mk(db, *, job_status=JobStatus.ACTIVE, sl_status=ShortlistStatus.INTERVIEW_SCHEDULED,
              name="Cand"):
    job = Job(title="Role X", status=job_status)
    cand = Candidate(name=name, phone="919000000001", source=CandidateSource.MANUAL)
    db.add_all([job, cand])
    await db.flush()
    entry = ShortlistEntry(candidate_id=cand.id, job_id=job.id, status=sl_status, score=50)
    db.add(entry)
    await db.flush()
    return job, cand, entry


@pytest.mark.asyncio
async def test_completed_with_outcome_submitted_is_hidden(db_session):
    job, cand, entry = await _mk(db_session)
    db_session.add(Interview(candidate_id=cand.id, job_id=job.id,
                             round=InterviewRound.FACE_TO_FACE,
                             status=InterviewStatus.COMPLETED, outcome="HIRED"))
    await db_session.commit()
    brief = await build_morning_brief(db_session)
    assert brief["action_needed"]["interviews_to_log_outcome"] == 0


@pytest.mark.asyncio
async def test_completed_without_outcome_shows_once(db_session):
    job, cand, entry = await _mk(db_session)
    # two completed rows for the same pair -> still ONE action (deduped)
    for _ in range(2):
        db_session.add(Interview(candidate_id=cand.id, job_id=job.id,
                                 round=InterviewRound.FACE_TO_FACE,
                                 status=InterviewStatus.COMPLETED))
    await db_session.commit()
    brief = await build_morning_brief(db_session)
    act = brief["action_needed"]
    assert act["interviews_to_log_outcome"] == 1
    assert len(act["interviews_to_log_outcome_items"]) == 1


@pytest.mark.asyncio
async def test_decided_pipeline_or_closed_job_hides_pending_outcome(db_session):
    # pipeline already decided (HIRED) -> hidden even without outcome field
    job1, cand1, _ = await _mk(db_session, sl_status=ShortlistStatus.HIRED, name="Hired H")
    db_session.add(Interview(candidate_id=cand1.id, job_id=job1.id,
                             status=InterviewStatus.COMPLETED))
    # job closed -> hidden
    job2, cand2, _ = await _mk(db_session, job_status=JobStatus.CLOSED, name="Closed J")
    db_session.add(Interview(candidate_id=cand2.id, job_id=job2.id,
                             status=InterviewStatus.COMPLETED))
    await db_session.commit()
    brief = await build_morning_brief(db_session)
    assert brief["action_needed"]["interviews_to_log_outcome"] == 0


@pytest.mark.asyncio
async def test_interested_hidden_once_interview_is_open(db_session):
    job, cand, entry = await _mk(db_session, sl_status=ShortlistStatus.INTERESTED, name="Keen K")
    await db_session.commit()
    brief = await build_morning_brief(db_session)
    assert len(brief["action_needed"]["interested_to_schedule"]) == 1

    # slots proposed -> recruiter action moved on; row must disappear
    db_session.add(Interview(candidate_id=cand.id, job_id=job.id,
                             status=InterviewStatus.PROPOSED))
    await db_session.commit()
    brief = await build_morning_brief(db_session)
    assert brief["action_needed"]["interested_to_schedule"] == []
