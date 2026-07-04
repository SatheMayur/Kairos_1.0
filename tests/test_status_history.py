import pytest
from sqlalchemy import select
from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job
from app.models.shortlist import ShortlistEntry, ShortlistStatus, ShortlistStatusHistory


@pytest.mark.asyncio
async def test_shortlist_status_history_on_insert(db_session):
    # Setup candidate and job
    c = Candidate(name="Arjun Patel", email="arjun@example.com", phone="+919876543211", source=CandidateSource.MOCK)
    j = Job(title="Backend Developer", company="KGL")
    db_session.add_all([c, j])
    await db_session.flush()

    # Create shortlist entry
    entry = ShortlistEntry(
        candidate_id=c.id,
        job_id=j.id,
        status=ShortlistStatus.SHORTLISTED
    )
    db_session.add(entry)
    await db_session.commit()

    # Check history was recorded
    history_res = await db_session.execute(
        select(ShortlistStatusHistory)
        .where(ShortlistStatusHistory.shortlist_entry_id == entry.id)
    )
    history = history_res.scalars().all()
    assert len(history) == 1
    assert history[0].from_status is None
    assert history[0].to_status == ShortlistStatus.SHORTLISTED
    assert history[0].actor == "SYSTEM"
    assert history[0].reason == "Created entry"


@pytest.mark.asyncio
async def test_shortlist_status_history_on_update(db_session):
    # Setup candidate and job
    c = Candidate(name="Kavya Rao", email="kavya@example.com", phone="+919876543212", source=CandidateSource.MOCK)
    j = Job(title="Frontend Developer", company="KGL")
    db_session.add_all([c, j])
    await db_session.flush()

    # Create shortlist entry
    entry = ShortlistEntry(
        candidate_id=c.id,
        job_id=j.id,
        status=ShortlistStatus.PENDING
    )
    db_session.add(entry)
    await db_session.flush()

    # Perform update with custom reason & actor properties
    entry._change_actor = "Kirti"
    entry._change_reason = "Manual shortlist review"
    entry.status = ShortlistStatus.SHORTLISTED
    await db_session.commit()

    # Check history recorded
    history_res = await db_session.execute(
        select(ShortlistStatusHistory)
        .where(ShortlistStatusHistory.shortlist_entry_id == entry.id)
        .order_by(ShortlistStatusHistory.changed_at.asc())
    )
    history = history_res.scalars().all()
    # 1 from insert, 1 from update
    assert len(history) == 2
    assert history[0].from_status is None
    assert history[0].to_status == ShortlistStatus.PENDING

    assert history[1].from_status == ShortlistStatus.PENDING
    assert history[1].to_status == ShortlistStatus.SHORTLISTED
    assert history[1].actor == "Kirti"
    assert history[1].reason == "Manual shortlist review"


@pytest.mark.asyncio
async def test_status_history_api_endpoints(client, db_session):
    # Setup candidate and job
    c = Candidate(name="Rohan Shah", email="rohan@example.com", phone="+919876543213", source=CandidateSource.MOCK)
    j = Job(title="QA Engineer", company="KGL")
    db_session.add_all([c, j])
    await db_session.flush()

    # Create entry via API or direct
    entry = ShortlistEntry(
        candidate_id=c.id,
        job_id=j.id,
        status=ShortlistStatus.SHORTLISTED
    )
    db_session.add(entry)
    await db_session.commit()

    # Call update API endpoint
    payload = {
        "status": "CONTACTED",
        "change_reason": "Sent intro WhatsApp message"
    }
    r = await client.patch(f"/api/v1/shortlist/{entry.id}", json=payload)
    assert r.status_code == 200
    assert r.json()["status"] == "CONTACTED"

    # Call history API endpoint
    r_history = await client.get(f"/api/v1/shortlist/{entry.id}/history")
    assert r_history.status_code == 200
    history = r_history.json()
    assert len(history) == 2
    
    # Check insert history
    assert history[0]["from_status"] is None
    assert history[0]["to_status"] == "SHORTLISTED"
    
    # Check update history
    assert history[1]["from_status"] == "SHORTLISTED"
    assert history[1]["to_status"] == "CONTACTED"
    assert history[1]["reason"] == "Sent intro WhatsApp message"
