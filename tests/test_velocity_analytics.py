import pytest
from datetime import datetime, timedelta
from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job
from app.models.shortlist import ShortlistEntry, ShortlistStatus, ShortlistStatusHistory
from sqlalchemy import select

@pytest.mark.asyncio
async def test_recruitment_velocity_analytics(client, db_session):
    """Verify that average time-in-stage transitions and overall velocity are calculated correctly from status history."""
    
    # 1. Create a job
    job = Job(title="QA Automation Engineer", company="KGI")
    db_session.add(job)
    await db_session.flush()

    # 2. Create Candidate 1 (Hired candidate with complete transition history)
    c1 = Candidate(
        name="Candidate One",
        phone="9876543100",
        source=CandidateSource.MANUAL,
    )
    db_session.add(c1)
    await db_session.flush()

    e1 = ShortlistEntry(
        candidate_id=c1.id,
        job_id=job.id,
        status=ShortlistStatus.HIRED,
    )
    db_session.add(e1)
    await db_session.flush()

    # Create dummy status history records with custom timestamps
    base_time = datetime.utcnow() - timedelta(days=20)
    
    # Shortlisted status
    db_session.add(ShortlistStatusHistory(
        shortlist_entry_id=e1.id,
        from_status=None,
        to_status=ShortlistStatus.SHORTLISTED,
        changed_at=base_time,  # Day 0
    ))
    # Contacted status after 2 days
    db_session.add(ShortlistStatusHistory(
        shortlist_entry_id=e1.id,
        from_status=ShortlistStatus.SHORTLISTED,
        to_status=ShortlistStatus.CONTACTED,
        changed_at=base_time + timedelta(days=2),  # Day 2
    ))
    # Interested status after 3 more days (Day 5 total)
    db_session.add(ShortlistStatusHistory(
        shortlist_entry_id=e1.id,
        from_status=ShortlistStatus.CONTACTED,
        to_status=ShortlistStatus.INTERESTED,
        changed_at=base_time + timedelta(days=5),  # Day 5
    ))
    # Scheduled status after 4 more days (Day 9 total)
    db_session.add(ShortlistStatusHistory(
        shortlist_entry_id=e1.id,
        from_status=ShortlistStatus.INTERESTED,
        to_status=ShortlistStatus.INTERVIEW_SCHEDULED,
        changed_at=base_time + timedelta(days=9),  # Day 9
    ))
    # Hired status after 5 more days (Day 14 total)
    db_session.add(ShortlistStatusHistory(
        shortlist_entry_id=e1.id,
        from_status=ShortlistStatus.INTERVIEW_SCHEDULED,
        to_status=ShortlistStatus.HIRED,
        changed_at=base_time + timedelta(days=14),  # Day 14
    ))

    # 3. Create Candidate 2 (Rejected candidate)
    c2 = Candidate(
        name="Candidate Two",
        phone="9876543101",
        source=CandidateSource.MANUAL,
    )
    db_session.add(c2)
    await db_session.flush()

    e2 = ShortlistEntry(
        candidate_id=c2.id,
        job_id=job.id,
        status=ShortlistStatus.REJECTED,
    )
    db_session.add(e2)
    await db_session.flush()

    # Shortlisted at base_time
    db_session.add(ShortlistStatusHistory(
        shortlist_entry_id=e2.id,
        from_status=None,
        to_status=ShortlistStatus.SHORTLISTED,
        changed_at=base_time,  # Day 0
    ))
    # Rejected after 6 days
    db_session.add(ShortlistStatusHistory(
        shortlist_entry_id=e2.id,
        from_status=ShortlistStatus.SHORTLISTED,
        to_status=ShortlistStatus.REJECTED,
        changed_at=base_time + timedelta(days=6),  # Day 6
    ))

    await db_session.commit()

    # 4. Request the API
    resp = await client.get("/api/v1/analytics/overview")
    assert resp.status_code == 200
    data = resp.json()
    assert "velocity" in data
    
    vel = data["velocity"]
    # Candidate 1: Shortlisted -> Contacted = 2 days
    assert vel["shortlist_to_contact_days"] == 2.0
    # Candidate 1: Contacted -> Interested = 3 days
    assert vel["contact_to_interest_days"] == 3.0
    # Candidate 1: Interested -> Scheduled = 4 days
    assert vel["interest_to_interview_days"] == 4.0
    # Candidate 1: Scheduled -> Hired = 5 days
    assert vel["interview_to_hire_days"] == 5.0
    
    # Candidate 1: Time to hire = 14 days
    assert vel["avg_time_to_hire_days"] == 14.0
    # Candidate 2: Time to reject = 6 days
    assert vel["avg_time_to_reject_days"] == 6.0
