import pytest
from datetime import datetime, timedelta
from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.models.conversation import Conversation
from sqlalchemy import select


@pytest.mark.asyncio
async def test_whatsapp_inbox_sorting_and_live_update(client, db_session):
    """Verify that conversations are sorted by latest activity, and manually sending a message moves it to the top."""
    
    # 1. Create a job
    job = Job(title="Recruitment Coordinator", company="KGI")
    db_session.add(job)
    await db_session.flush()

    # 2. Create Candidate 1 (older activity)
    c1 = Candidate(
        name="Candidate One",
        phone="9876543201",
        whatsapp="9876543201",
        source=CandidateSource.MANUAL,
    )
    db_session.add(c1)
    await db_session.flush()

    e1 = ShortlistEntry(
        candidate_id=c1.id,
        job_id=job.id,
        status=ShortlistStatus.SHORTLISTED,
    )
    db_session.add(e1)
    await db_session.flush()

    # Conversation 1 (older)
    conv1 = Conversation(
        candidate_id=c1.id,
        job_id=job.id,
        history=[{"dir": "in", "text": "Hello there", "ts": (datetime.utcnow() - timedelta(hours=2)).isoformat()}],
        updated_at=datetime.utcnow() - timedelta(hours=2),
    )
    db_session.add(conv1)
    await db_session.flush()

    # 3. Create Candidate 2 (newer activity)
    c2 = Candidate(
        name="Candidate Two",
        phone="9876543202",
        whatsapp="9876543202",
        source=CandidateSource.MANUAL,
    )
    db_session.add(c2)
    await db_session.flush()

    e2 = ShortlistEntry(
        candidate_id=c2.id,
        job_id=job.id,
        status=ShortlistStatus.SHORTLISTED,
    )
    db_session.add(e2)
    await db_session.flush()

    # Conversation 2 (newer)
    conv2 = Conversation(
        candidate_id=c2.id,
        job_id=job.id,
        history=[{"dir": "in", "text": "Hi, interested!", "ts": (datetime.utcnow() - timedelta(minutes=10)).isoformat()}],
        updated_at=datetime.utcnow() - timedelta(minutes=10),
    )
    db_session.add(conv2)
    await db_session.flush()
    await db_session.commit()

    # 4. Check initial inbox order
    resp = await client.get("/api/v1/wa/dashboard/conversations")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) >= 2
    
    # Candidate Two (newer) must be at the top of the list
    assert data[0]["candidate_id"] == c2.id
    assert data[1]["candidate_id"] == c1.id

    # 5. Send a manual message to Candidate One (older)
    send_payload = {
        "phone": "9876543201",
        "message": "We have reviewed your profile and want to schedule an interview."
    }
    send_resp = await client.post("/api/v1/wa/dashboard/send", json=send_payload)
    assert send_resp.status_code == 200
    assert send_resp.json()["queued"] is True

    # 6. Check inbox order again after sending message
    resp_after = await client.get("/api/v1/wa/dashboard/conversations")
    assert resp_after.status_code == 200
    data_after = resp_after.json()
    
    # Candidate One must now be at the top of the list because of the manual message activity
    assert data_after[0]["candidate_id"] == c1.id
    # Preview and time should show the manually sent message info
    assert data_after[0]["message"] == "We have reviewed your profile and want to schedule an interview."
