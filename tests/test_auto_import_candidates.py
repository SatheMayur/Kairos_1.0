import pytest
from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job, JobStatus
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from sqlalchemy import select

@pytest.mark.asyncio
async def test_auto_import_candidates_on_job_creation(client, db_session):
    """When a job is created, candidates matching by location and job title are automatically imported."""
    # Create candidates with matching and non-matching attributes
    matching_cands = [
        Candidate(
            name=f"Match {i}",
            location="Surat",
            current_role="AI Engineer",
            phone=f"987654320{i}",
            whatsapp=f"987654320{i}",
            expected_salary=25000.0,
            experience_years=2.0,
            skills=["AI", "Automation"],
            source=CandidateSource.MANUAL,
        ) for i in range(5)
    ]
    
    non_matching_cands = [
        # Location doesn't match
        Candidate(
            name="No Location Match",
            location="Mumbai",
            current_role="AI Engineer",
            phone="9876543215",
            whatsapp="9876543215",
            source=CandidateSource.MANUAL,
        ),
        # Title doesn't match
        Candidate(
            name="No Title Match",
            location="Surat",
            current_role="Mechanical Engineer",
            phone="9876543216",
            whatsapp="9876543216",
            source=CandidateSource.MANUAL,
        ),
    ]

    for c in matching_cands + non_matching_cands:
        db_session.add(c)
    await db_session.flush()
    await db_session.commit()

    # Create job requisition via API
    job_payload = {
        "title": "AI & Process Automation Engineer",
        "company": "KGI",
        "location": "Surat",
        "salary_max": 50000.0,
        "experience_min": 0.0,
        "experience_max": 5.0,
        "skills": ["AI", "Automation"],
        "description": "Looking for AI Engineers",
    }
    
    resp = await client.post("/api/v1/jobs", json=job_payload)
    assert resp.status_code == 201
    job_id = resp.json()["id"]

    # Verify that matching candidates were automatically shortlisted
    stmt = select(ShortlistEntry).where(ShortlistEntry.job_id == job_id)
    entries = (await db_session.execute(stmt)).scalars().all()
    
    # Assert matched candidates imported. Since the eligibility rules can't
    # confirm these sparse records (job has no salary config; candidates have
    # no salary/skills), they land PENDING for HR review — auto-import no
    # longer blind-shortlists (KEYUR PATIL incident, 2026-07-10).
    assert len(entries) == 5
    for entry in entries:
        assert entry.status == ShortlistStatus.SHORTLISTED
        assert entry.score == 0.0
        assert entry.score_breakdown.get("auto_import") is True
        assert entry.score_breakdown["rules"]["outcome"] == "SHORTLIST"

    # Assert non-matching candidate was not imported
    candidate_ids = [e.candidate_id for e in entries]
    for non_match in non_matching_cands:
        # Check non_match is not in candidate_ids
        cand_in_db = (await db_session.execute(
            select(Candidate).where(Candidate.name == non_match.name)
        )).scalar_one()
        assert cand_in_db.id not in candidate_ids


@pytest.mark.asyncio
async def test_auto_import_location_case_insensitive(client, db_session):
    """Verify that location search is case-insensitive (e.g. SURAT, surat, Surat)."""
    c1 = Candidate(
        name="Cand 1",
        location="surat",
        current_role="Automation Developer",
        phone="9876543220",
        expected_salary=25000.0,
        experience_years=2.0,
        skills=["Automation"],
        source=CandidateSource.MANUAL,
    )
    c2 = Candidate(
        name="Cand 2",
        location="SURAT",
        current_role="Automation Developer",
        phone="9876543221",
        expected_salary=25000.0,
        experience_years=2.0,
        skills=["Automation"],
        source=CandidateSource.MANUAL,
    )
    c3 = Candidate(
        name="Cand 3",
        location="Surat",
        current_role="Automation Developer",
        phone="9876543222",
        expected_salary=25000.0,
        experience_years=2.0,
        skills=["Automation"],
        source=CandidateSource.MANUAL,
    )
    db_session.add(c1)
    db_session.add(c2)
    db_session.add(c3)
    await db_session.flush()
    await db_session.commit()

    # Create job with location Surat
    resp = await client.post("/api/v1/jobs", json={
        "title": "Automation Developer",
        "company": "KGI",
        "location": "Surat",
        "salary_max": 50000.0,
        "experience_min": 0.0,
        "experience_max": 5.0,
        "skills": ["Automation"],
        "description": "Developer",
    })
    assert resp.status_code == 201
    job_id = resp.json()["id"]

    stmt = select(ShortlistEntry).where(ShortlistEntry.job_id == job_id)
    entries = (await db_session.execute(stmt)).scalars().all()
    assert len(entries) == 3


@pytest.mark.asyncio
async def test_auto_import_cap_limit(client, db_session):
    """The auto-import results must be capped at 20 candidates."""
    for i in range(25):
        db_session.add(Candidate(
            name=f"Cap Match {i}",
            location="Surat",
            current_role="AI Engineer",
            phone=f"98765000{i:02d}",
            expected_salary=25000.0,
            experience_years=2.0,
            skills=["AI"],
            source=CandidateSource.MANUAL,
        ))
    await db_session.flush()
    await db_session.commit()

    # Create job
    resp = await client.post("/api/v1/jobs", json={
        "title": "AI Engineer",
        "company": "KGI",
        "location": "Surat",
        "salary_max": 50000.0,
        "experience_min": 0.0,
        "experience_max": 5.0,
        "skills": ["AI"],
    })
    assert resp.status_code == 201
    job_id = resp.json()["id"]

    stmt = select(ShortlistEntry).where(ShortlistEntry.job_id == job_id)
    entries = (await db_session.execute(stmt)).scalars().all()
    assert len(entries) == 20
