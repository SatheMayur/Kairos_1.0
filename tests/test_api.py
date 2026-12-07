"""End-to-end API tests."""
import pytest


@pytest.mark.asyncio
async def test_health(client):
    r = await client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_create_and_get_job(client):
    payload = {
        "title": "Python Developer",
        "company": "Test Corp",
        "skills": ["Python", "FastAPI"],
        "experience_min": 2.0,
        "experience_max": 5.0,
        "salary_min": 800000,
        "salary_max": 1200000,
        "location": "Bangalore",
        "description": "Build APIs for recruitment workflows.",
        "raw_jd": "Python Developer\nBuild APIs for recruitment workflows.",
    }
    r = await client.post("/api/v1/jobs", json=payload)
    assert r.status_code == 201
    job = r.json()
    assert job["title"] == "Python Developer"
    job_id = job["id"]

    r2 = await client.get(f"/api/v1/jobs/{job_id}")
    assert r2.status_code == 200
    assert r2.json()["id"] == job_id
    assert r2.json()["raw_jd"].startswith("Python Developer")
    assert r2.json()["description"] == "Build APIs for recruitment workflows."


@pytest.mark.asyncio
async def test_update_job_edits_jd_and_clears_optional_fields(client):
    create = await client.post("/api/v1/jobs", json={
        "title": "Automation Engineer",
        "company": "KGL",
        "location": "Surat",
        "skills": ["RPA"],
        "salary_min": 500000,
        "description": "Old JD",
        "raw_jd": "Old raw JD",
    })
    assert create.status_code == 201
    job_id = create.json()["id"]

    update = await client.patch(f"/api/v1/jobs/{job_id}", json={
        "title": "AI & Process Automation Engineer",
        "location": None,
        "salary_min": None,
        "skills": ["Python", "RPA"],
        "description": "Updated JD text",
        "raw_jd": "Updated JD text",
    })
    assert update.status_code == 200
    data = update.json()
    assert data["title"] == "AI & Process Automation Engineer"
    assert data["location"] is None
    assert data["salary_min"] is None
    assert data["skills"] == ["Python", "RPA"]
    assert data["description"] == "Updated JD text"

    detail = await client.get(f"/api/v1/jobs/{job_id}")
    assert detail.status_code == 200
    assert detail.json()["raw_jd"] == "Updated JD text"


@pytest.mark.asyncio
async def test_create_job_from_jd(client):
    jd = "Senior Python Developer\nRequirements: 3-5 years Python, FastAPI, SQL\nSalary: ₹15-20 LPA\nLocation: Bangalore\n"
    r = await client.post("/api/v1/jobs/from-jd", params={"raw_jd": jd})
    assert r.status_code == 201
    job = r.json()
    assert job["id"] is not None


@pytest.mark.asyncio
async def test_analyze_jd_endpoint(client):
    jd = "Software Engineer\n3-6 years experience\nPython, Docker, AWS\nSalary: ₹12-18 LPA"
    r = await client.post("/api/v1/jobs/analyze-jd", params={"raw_jd": jd})
    assert r.status_code == 200
    data = r.json()
    assert "Python" in [s for s in data["skills"]]


@pytest.mark.asyncio
async def test_analyze_jd_file_returns_raw_text_for_review_create(client):
    jd = "Sales Manager\nRequired Skills:\nNegotiation\nPresentation\nExperience: 2-4 years\nLocation: Surat"
    r = await client.post(
        "/api/v1/jobs/analyze-jd-file",
        files={"file": ("sales.txt", jd.encode("utf-8"), "text/plain")},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["title"] == "Sales Manager"
    assert data["raw_jd"] == jd


@pytest.mark.asyncio
async def test_create_and_list_candidates(client):
    payload = {
        "name": "Priya Sharma",
        "email": "priya.test@example.com",
        "skills": ["Python", "SQL"],
        "experience_years": 3.0,
        "expected_salary": 1000000,
        "location": "Bangalore",
    }
    r = await client.post("/api/v1/candidates", json=payload)
    assert r.status_code == 201
    c = r.json()
    assert c["name"] == "Priya Sharma"

    r2 = await client.get("/api/v1/candidates")
    assert r2.status_code == 200
    assert len(r2.json()) >= 1


@pytest.mark.asyncio
async def test_score_candidate_for_job(client):
    # Create job
    job_r = await client.post("/api/v1/jobs", json={
        "title": "Python Dev",
        "skills": ["Python"],
        "experience_min": 2.0,
        "experience_max": 5.0,
        "salary_min": 800000,
        "salary_max": 1200000,
        "location": "Bangalore",
    })
    job_id = job_r.json()["id"]

    # Create candidate
    cand_r = await client.post("/api/v1/candidates", json={
        "name": "Test Candidate",
        "email": "test.cand@example.com",
        "skills": ["Python", "FastAPI"],
        "experience_years": 3.0,
        "expected_salary": 1000000,
        "location": "Bangalore",
    })
    cand_id = cand_r.json()["id"]

    # Score
    r = await client.post(f"/api/v1/shortlist/score/{job_id}/{cand_id}")
    assert r.status_code == 200
    entry = r.json()
    assert 0 <= entry["score"] <= 100
    assert entry["score_breakdown"] is not None


@pytest.mark.asyncio
async def test_trigger_sourcing(client, db_session, monkeypatch):
    """POST /jobs/{id}/source imports live Apna candidates and auto-sends WhatsApp."""
    from app.services.app_settings import set_setting
    from sqlalchemy import select
    from app.models.outreach import OutreachChannel, OutreachLog, OutreachStatus
    from app.models.shortlist import ShortlistEntry, ShortlistStatus

    # The endpoint fast-fails without a saved Apna token.
    await set_setting(db_session, "apna_token", "eyJtoken")

    async def fake_search_raw(self, **kwargs):
        return {
            "data": {
                "users": [{
                    "candidateId": "live-py-1",
                    "fullName": "Python Live Candidate",
                    "phone": "9876500001",
                    "email": "python.live@gmail.com",
                    "skills": ["Python"],
                    "location": {"cityName": "Bangalore"},
                    "currentExperience": {"jobTitle": "Python Developer"},
                    "totalExperienceInYears": 3.0,
                    "currentSalary": 30000,
                }],
                "count": 1,
            }
        }

    monkeypatch.setattr("app.adapters.apna.ApnaAdapter.search_raw", fake_search_raw)

    # Keep the test hermetic: no portal registry.
    from app.adapters import registry as reg
    monkeypatch.setattr(reg, "_registry", {})

    job_r = await client.post("/api/v1/jobs", json={
        "title": "Python Dev",
        "skills": ["Python"],
        "experience_min": 2.0,
        "experience_max": 5.0,
        "salary_min": 20000.0,
        "location": "Bangalore",
        "salary_max": 50000.0,
    })
    job_id = job_r.json()["id"]
    r = await client.post(f"/api/v1/jobs/{job_id}/source")
    assert r.status_code == 200
    data = r.json()
    assert "sourced" in data
    assert data["sourced"] > 0
    assert data["approached"] == 1
    assert data["channel"] == "WHATSAPP"
    assert "sent WhatsApp outreach to 1" in data["message"]

    entry = (await db_session.execute(select(ShortlistEntry))).scalar_one()
    assert entry.status == ShortlistStatus.CONTACTED

    log = (await db_session.execute(select(OutreachLog))).scalar_one()
    assert log.channel == OutreachChannel.WHATSAPP
    assert log.status == OutreachStatus.SENT


@pytest.mark.asyncio
async def test_list_shortlist_with_filter(client):
    r = await client.get("/api/v1/shortlist?min_score=50")
    assert r.status_code == 200
    assert isinstance(r.json(), list)


@pytest.mark.asyncio
async def test_create_shortlist_rejects_invalid_score(client):
    r = await client.post("/api/v1/shortlist", json={
        "job_id": 1,
        "candidate_id": 1,
        "score": 101,
        "status": "PENDING",
    })
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_list_shortlist_computed_score_for_auto_import(client, db_session):
    from app.models.candidate import Candidate, CandidateSource
    from app.models.job import Job, JobStatus
    from app.models.shortlist import ShortlistEntry, ShortlistStatus

    job = Job(
        title="Guest Relationship Executive",
        company="Bookends Hospitality",
        location="Surat",
        status=JobStatus.ACTIVE,
        experience_min=0.0,
        experience_max=2.0,
        salary_max=21000.0,
        fresher_allowed=True,
        skills=["guest handling", "customer service"],
    )
    db_session.add(job)
    await db_session.flush()

    candidate = Candidate(
        name="GRE Candidate",
        source=CandidateSource.APNA,
        current_role="Guest Service Associate",
        skills=["Guest handling", "Customer service"],
        experience_years=1.0,
        expected_salary=18000.0,
        location="Surat",
    )
    db_session.add(candidate)
    await db_session.flush()
    db_session.add(ShortlistEntry(
        job_id=job.id,
        candidate_id=candidate.id,
        score=0.0,
        score_breakdown={"auto_import": True, "rules": {"outcome": "SHORTLIST"}},
        status=ShortlistStatus.PENDING,
        relationship_type="SOURCED",
    ))
    await db_session.flush()

    r = await client.get(f"/api/v1/shortlist?job_id={job.id}&limit=20")
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 1
    assert rows[0]["score"] == 0.0
    assert rows[0]["computed_score"] is not None
    assert rows[0]["computed_score"] > 0

    r = await client.get(f"/api/v1/jobs/{job.id}/candidates?limit=20")
    assert r.status_code == 200
    candidate_rows = r.json()["candidates"]
    assert len(candidate_rows) == 1
    assert candidate_rows[0]["score"] >= 80
    assert candidate_rows[0]["band"] == "strong"

    r = await client.get(f"/api/v1/candidates/{candidate.id}/profile")
    assert r.status_code == 200
    profile_rows = r.json()["shortlist"]
    assert len(profile_rows) == 1
    assert profile_rows[0]["score"] >= 80
    assert profile_rows[0]["stored_score"] == 0.0
    assert profile_rows[0]["computed_score"] >= 80


@pytest.mark.asyncio
async def test_shortlist_reachable_flag_and_filter(client, db_session):
    """GET /shortlist tags each entry with `reachable`, and ?reachable_only=true
    hides candidates with no valid email or mobile while keeping contactable ones."""
    from app.models.candidate import Candidate, CandidateSource
    from app.models.job import Job, JobStatus
    from app.models.shortlist import ShortlistEntry, ShortlistStatus

    job = Job(title="Design Engineer", company="KGI", location="Surat", status=JobStatus.ACTIVE)
    db_session.add(job)
    await db_session.flush()

    # Reachable: valid Indian mobile, no email.
    reachable = Candidate(name="Tirth B.", phone="9876543210", source=CandidateSource.NAUKRI)
    # Reachable: valid email, no phone.
    by_email = Candidate(name="Email Only", email="cand@example.com", source=CandidateSource.NAUKRI)
    # Not reachable: junk phone, no email (e.g. locked Apna profile).
    no_contact = Candidate(name="No Contact", phone="NA", source=CandidateSource.APNA)
    db_session.add_all([reachable, by_email, no_contact])
    await db_session.flush()

    for c, score in ((reachable, 80), (by_email, 70), (no_contact, 60)):
        db_session.add(ShortlistEntry(
            job_id=job.id, candidate_id=c.id, score=score, status=ShortlistStatus.SHORTLISTED
        ))
    await db_session.flush()

    # Default: all entries returned, each carrying a `reachable` boolean.
    r = await client.get(f"/api/v1/shortlist?job_id={job.id}")
    assert r.status_code == 200
    entries = {e["candidate_id"]: e for e in r.json()}
    assert len(entries) == 3
    assert all("reachable" in e for e in entries.values())
    assert entries[reachable.id]["reachable"] is True
    assert entries[by_email.id]["reachable"] is True
    assert entries[no_contact.id]["reachable"] is False

    # reachable_only=true: the no-contact candidate is excluded.
    r2 = await client.get(f"/api/v1/shortlist?job_id={job.id}&reachable_only=true")
    assert r2.status_code == 200
    ids = {e["candidate_id"] for e in r2.json()}
    assert reachable.id in ids
    assert by_email.id in ids
    assert no_contact.id not in ids


@pytest.mark.asyncio
async def test_candidate_conversation_still_returns(client, db_session):
    """Conversation endpoint must keep returning successfully (timeline preview /
    failure_reason additions live in the profile timeline, not here)."""
    from app.models.candidate import Candidate, CandidateSource

    c = Candidate(name="Conv Person", phone="9876500000", source=CandidateSource.NAUKRI)
    db_session.add(c)
    await db_session.flush()

    r = await client.get(f"/api/v1/candidates/{c.id}/conversation")
    assert r.status_code == 200
    assert r.json()["exists"] is False


@pytest.mark.asyncio
async def test_candidate_profile_timeline_outreach_fields(client, db_session):
    """A failed outreach surfaces failure_reason + preview on its timeline item."""
    from app.models.candidate import Candidate, CandidateSource
    from app.models.job import Job, JobStatus
    from app.models.outreach import OutreachLog, OutreachChannel, OutreachStatus, OutreachType

    job = Job(title="HR Executive", company="KGI", location="Surat", status=JobStatus.ACTIVE)
    db_session.add(job)
    await db_session.flush()
    c = Candidate(name="Outreach Person", email="o@example.com", source=CandidateSource.NAUKRI)
    db_session.add(c)
    await db_session.flush()
    db_session.add(OutreachLog(
        candidate_id=c.id, job_id=job.id, channel=OutreachChannel.EMAIL,
        outreach_type=OutreachType.INITIAL_CONTACT, status=OutreachStatus.FAILED,
        message="Hi, we would love to chat about the HR Executive role at KGI.",
        error_detail="Mailbox does not exist",
    ))
    await db_session.flush()

    r = await client.get(f"/api/v1/candidates/{c.id}/profile")
    assert r.status_code == 200
    outreach_items = [t for t in r.json()["timeline"] if t["type"] == "outreach"]
    assert outreach_items
    item = outreach_items[0]
    assert item["failure_reason"] == "Mailbox does not exist"
    assert item["preview"] and item["preview"].startswith("Hi, we would love")


@pytest.mark.asyncio
async def test_list_interviews(client):
    r = await client.get("/api/v1/interviews")
    assert r.status_code == 200
    assert isinstance(r.json(), list)


@pytest.mark.asyncio
async def test_list_outreach(client):
    r = await client.get("/api/v1/outreach")
    assert r.status_code == 200
    assert isinstance(r.json(), list)


@pytest.mark.asyncio
async def test_merge_reassigns_conversation(db_session):
    """Merging a duplicate that has a WhatsApp conversation must move the
    conversation to the kept record — otherwise deleting the duplicate hits a
    foreign-key violation in Postgres (500) or orphans the row in SQLite."""
    from sqlalchemy import select
    from app.models.candidate import Candidate, CandidateSource
    from app.models.conversation import Conversation
    from app.api.candidates import merge_candidate

    keep = Candidate(name="Ravi Shah", phone="9000011111", source=CandidateSource.NAUKRI)
    dupe = Candidate(name="Ravi S.", phone="9000011111", source=CandidateSource.NAUKRI)
    db_session.add_all([keep, dupe])
    await db_session.flush()

    db_session.add(Conversation(
        candidate_id=dupe.id, job_id=1, collected={}, history=[], status="ACTIVE"
    ))
    await db_session.flush()

    res = await merge_candidate(keep.id, dupe.id, db_session)
    assert res["ok"] is True

    convs = (await db_session.execute(select(Conversation))).scalars().all()
    assert len(convs) == 1
    assert convs[0].candidate_id == keep.id  # reassigned, not orphaned

    cands = (await db_session.execute(select(Candidate))).scalars().all()
    assert len(cands) == 1 and cands[0].id == keep.id


@pytest.mark.asyncio
async def test_delete_candidate_with_history(db_session):
    """Deleting a candidate with dependent rows must clear them too, not crash
    on the foreign keys or leave orphans behind."""
    from sqlalchemy import select
    from app.models.candidate import Candidate, CandidateSource
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.models.conversation import Conversation
    from app.api.candidates import delete_candidate

    c = Candidate(name="Temp Person", phone="9111122223", source=CandidateSource.NAUKRI)
    db_session.add(c)
    await db_session.flush()
    db_session.add(ShortlistEntry(job_id=1, candidate_id=c.id, score=50, status=ShortlistStatus.PENDING))
    db_session.add(Conversation(candidate_id=c.id, job_id=1, collected={}, history=[], status="ACTIVE"))
    await db_session.flush()

    await delete_candidate(c.id, db_session)

    assert (await db_session.execute(select(Candidate))).scalars().all() == []
    assert (await db_session.execute(select(ShortlistEntry))).scalars().all() == []
    assert (await db_session.execute(select(Conversation))).scalars().all() == []


@pytest.mark.asyncio
async def test_inbound_auto_reply_is_processed_inline(monkeypatch):
    """An inbound candidate reply must produce a queued auto-reply synchronously.

    Regression guard: the handler used to run as a detached asyncio task and
    returned immediately, so on serverless (frozen after response) the auto-reply
    was never sent. inbound_message must AWAIT the handler.
    """
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession as _AS
    from app.database import Base
    from app.models.candidate import Candidate, CandidateSource
    from app.models.job import Job, JobStatus
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.models.wa_queue import WAQueue
    import app.api.webhook as webhook
    from app.api.wa_bridge import inbound_message
    from pathlib import Path
    from uuid import uuid4

    tmp_dir = Path(".pytest-run2")
    tmp_dir.mkdir(exist_ok=True)
    db_file = tmp_dir / f"inbound-{uuid4().hex}.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=_AS, expire_on_commit=False)

    async with Session() as s:
        job = Job(title="Sr. Graphic Designer", company="Facets", location="Surat", status=JobStatus.ACTIVE)
        s.add(job); await s.flush()
        cand = Candidate(name="Kavya Rao", phone="9753124680", whatsapp="9753124680",
                         source=CandidateSource.NAUKRI)
        s.add(cand); await s.flush()
        s.add(ShortlistEntry(job_id=job.id, candidate_id=cand.id, score=72,
                             status=ShortlistStatus.CONTACTED))
        await s.commit()

    # The handler opens its own session via AsyncSessionLocal — point it at our DB.
    monkeypatch.setattr(webhook, "AsyncSessionLocal", Session)

    result = await inbound_message(
        {"from": "919753124680@c.us", "body": "what is the salary?", "session": "default"}
    )
    assert result["status"] == "processed"

    # An auto-reply must have been queued by the time the call returned.
    async with Session() as s:
        queued = (await s.execute(select(WAQueue))).scalars().all()
    assert len(queued) >= 1
    assert "9753124680" in queued[0].phone


@pytest.mark.asyncio
async def test_create_job_with_auto_source(client, db_session):
    from app.models.candidate import Candidate, CandidateSource
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from sqlalchemy import select

    # Seed candidates
    c1 = Candidate(
        name="Candidate One",
        email="c1@example.com",
        phone="9876543210",
        whatsapp="9876543210",
        skills=["Python", "FastAPI"],
        experience_years=3.0,
        expected_salary=100000.0,
        location="Surat",
        current_role="Python Dev",
        source=CandidateSource.MANUAL,
    )
    c2 = Candidate(
        name="Candidate Two",
        email="c2@example.com",
        phone="9876543211",
        whatsapp="9876543211",
        skills=["python", "django"],
        experience_years=4.0,
        expected_salary=120000.0,
        location="surat",  # lowercase location for case-insensitivity test
        current_role="python developer",  # lowercase role for case-insensitivity test
        source=CandidateSource.MANUAL,
    )
    c3 = Candidate(
        name="Candidate Three",
        email="c3@example.com",
        phone="9876543212",
        whatsapp="9876543212",
        skills=["Java"],
        experience_years=2.0,
        expected_salary=90000.0,
        location="Mumbai",
        current_role="Java Developer",
        source=CandidateSource.MANUAL,
    )
    db_session.add_all([c1, c2, c3])
    await db_session.flush()

    # Job create payload
    payload = {
        "title": "Python Developer",
        "company": "K. Girdharlal",
        "skills": ["Python"],
        "experience_min": 2.0,
        "experience_max": 5.0,
        "salary_min": 800000,
        "salary_max": 1500000,
        "location": "Surat",
        "description": "Python Developer role in Surat",
        "raw_jd": "Python Developer role in Surat",
    }

    # Call endpoint
    r = await client.post("/api/v1/jobs/create-with-auto-source", json=payload)
    assert r.status_code == 201
    
    data = r.json()
    assert "job" in data
    assert data["job"]["title"] == "Python Developer"
    assert data["total_shortlisted"] == 2
    
    candidates = data["shortlisted_candidates"]
    assert len(candidates) == 2
    assert all(c["score"] == 0.0 for c in candidates)
    
    # Assert they are candidate 1 and 2
    cand_ids = {c["candidate_id"] for c in candidates}
    assert c1.id in cand_ids
    assert c2.id in cand_ids
    assert c3.id not in cand_ids

    # Assert ShortlistEntry records exist in DB
    result = await db_session.execute(select(ShortlistEntry).where(ShortlistEntry.job_id == data["job"]["id"]))
    entries = result.scalars().all()
    assert len(entries) == 2
    for e in entries:
        assert e.status == ShortlistStatus.SHORTLISTED
        assert e.score == 0.0
        assert e.score_breakdown["auto_import"] is True


@pytest.mark.asyncio
async def test_create_job_auto_imports_related_titles_case_insensitive_location(client, db_session):
    from app.models.candidate import Candidate, CandidateSource
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from sqlalchemy import select

    matched = [
        Candidate(name="AI Engineer", location="Surat", current_role="AI Engineer", source=CandidateSource.MANUAL),
        Candidate(name="AI Developer", location="surat", current_role="AI Developer", source=CandidateSource.MANUAL),
        Candidate(name="Automation Engineer", location="SURAT", current_role="Automation Engineer", source=CandidateSource.MANUAL),
        Candidate(name="ML Engineer", location="Surat, Gujarat", current_role="Machine Learning Engineer", source=CandidateSource.MANUAL),
    ]
    non_matches = [
        Candidate(name="Wrong City", location="Mumbai", current_role="AI Engineer", source=CandidateSource.MANUAL),
        Candidate(name="Wrong Role", location="Surat", current_role="Java Developer", source=CandidateSource.MANUAL),
    ]
    db_session.add_all([*matched, *non_matches])
    await db_session.flush()

    payload = {
        "title": "AI & Process Automation Engineer",
        "company": "K. Girdharlal",
        "location": "Surat",
        "description": "AI automation role in Surat",
        "raw_jd": "AI automation role in Surat",
    }

    response = await client.post("/api/v1/jobs", json=payload)
    assert response.status_code == 201
    job_id = response.json()["id"]

    result = await db_session.execute(
        select(ShortlistEntry).where(ShortlistEntry.job_id == job_id)
    )
    entries = result.scalars().all()
    imported_ids = {entry.candidate_id for entry in entries}

    assert imported_ids == {candidate.id for candidate in matched}
    # Sparse records (no salary/skills, job unconfigured) can't pass the
    # eligibility rules → PENDING for HR review, never blind-SHORTLISTED.
    assert all(entry.status == ShortlistStatus.PENDING for entry in entries)
    assert all(entry.score == 0.0 for entry in entries)
    assert all(entry.score_breakdown["rules"]["outcome"] in
               ("NEEDS_REVIEW", "JOB_CONFIG_INCOMPLETE") for entry in entries)


@pytest.mark.asyncio
async def test_create_job_auto_import_limit_is_twenty(client, db_session):
    from app.models.candidate import Candidate, CandidateSource
    from app.models.shortlist import ShortlistEntry
    from sqlalchemy import select

    candidates = [
        Candidate(
            name=f"Candidate {index}",
            location="Surat",
            current_role="Python Developer",
            source=CandidateSource.MANUAL,
        )
        for index in range(25)
    ]
    db_session.add_all(candidates)
    await db_session.flush()

    payload = {
        "title": "Python Developer",
        "company": "K. Girdharlal",
        "location": "Surat",
        "description": "Python Developer role in Surat",
        "raw_jd": "Python Developer role in Surat",
    }

    response = await client.post("/api/v1/jobs/create-with-auto-source", json=payload)
    assert response.status_code == 201
    data = response.json()
    assert data["total_shortlisted"] == 20

    result = await db_session.execute(
        select(ShortlistEntry).where(ShortlistEntry.job_id == data["job"]["id"])
    )
    assert len(result.scalars().all()) == 20


@pytest.mark.asyncio
async def test_job_source_imports_locked_live_portal_candidates(client, db_session, monkeypatch):
    from app.adapters.base import RawCandidate
    from app.models.candidate import Candidate, CandidateSource
    from app.models.job import Job
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.services.app_settings import set_setting
    from sqlalchemy import select

    job = Job(
        title="AI & Process Automation Engineer",
        company="K. Girdharlal",
        location="Surat",
    )
    db_session.add(job)
    await db_session.flush()
    await set_setting(db_session, "apna_token", "eyJtoken")

    # A LOCKED live-portal profile: search returns them with NO phone/email,
    # and the unlock calls yield nothing — they must still import.
    async def fake_search_raw(self, **kwargs):
        return {
            "data": {
                "users": [{
                    "candidateId": "locked-1",
                    "fullName": "Locked Apna Candidate",
                    "currentExperience": {"jobTitle": "AI Automation Engineer"},
                    "location": {"cityName": "Surat"},
                }],
                "count": 1,
                "searchId": "s1", "baseQueryId": "b1", "subQueryId": "q1",
            }
        }

    async def fake_unlock(self, *args, **kwargs):
        return {}

    monkeypatch.setattr("app.adapters.apna.ApnaAdapter.search_raw", fake_search_raw)
    monkeypatch.setattr("app.adapters.apna.ApnaAdapter.unlock_candidates_batch", fake_unlock)
    monkeypatch.setattr("app.adapters.apna.ApnaAdapter.unlock_candidate", fake_unlock)

    # Hermetic: no portal registry, no auto-approach after import.
    from app.adapters import registry as reg
    monkeypatch.setattr(reg, "_registry", {})

    async def fake_contact(*args, **kwargs):
        return {"sent": 0, "contacted": 0}

    monkeypatch.setattr("app.services.auto_outreach.contact_job_entries", fake_contact)

    response = await client.post(f"/api/v1/jobs/{job.id}/source")
    assert response.status_code == 200
    assert response.json()["sourced"] == 1

    candidates = (await db_session.execute(select(Candidate))).scalars().all()
    assert [candidate.name for candidate in candidates] == ["Locked Apna Candidate"]

    entries = (await db_session.execute(
        select(ShortlistEntry).where(ShortlistEntry.job_id == job.id)
    )).scalars().all()
    assert len(entries) == 1
    # A locked (contact-hidden) import can't pass eligibility rules → PENDING
    # for HR review; the import itself still lands and stays visible.
    assert entries[0].status == ShortlistStatus.PENDING
    assert entries[0].score == 0.0
    assert entries[0].score_breakdown["source"] == "live_portal"
    assert entries[0].score_breakdown["rules"]["outcome"] in (
        "NEEDS_REVIEW", "JOB_CONFIG_INCOMPLETE", "NOT_ELIGIBLE")
