"""Tests for the outreach service (dev-mode mock sending)."""
import pytest
import pytest_asyncio
from sqlalchemy import select
from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job
from app.models.outreach import OutreachChannel, OutreachStatus, OutreachType
from app.models.resume_doc import ResumeDoc
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.services.outreach import send_outreach


@pytest_asyncio.fixture
async def candidate(db_session):
    # A realistic, contactable candidate. NOT an example.com address — those are
    # reserved domains that send_outreach now blocks as synthetic/mock data
    # (see tests/test_outreach_safety.py), which is its own test.
    c = Candidate(
        name="Priya Sharma",
        email="priya.sharma.dev@gmail.com",
        phone="+919876543210",
        whatsapp="+919876543210",
        skills=["Python", "FastAPI"],
        experience_years=3.0,
        expected_salary=1_000_000,
        location="Bangalore",
        source=CandidateSource.MOCK,
    )
    db_session.add(c)
    await db_session.flush()
    return c


@pytest_asyncio.fixture
async def job(db_session):
    j = Job(
        title="Python Developer",
        company="Test Corp",
        skills=["Python", "FastAPI"],
        salary_min=800_000,
        salary_max=1_200_000,
        location="Bangalore",
    )
    db_session.add(j)
    await db_session.flush()
    return j


@pytest.mark.asyncio
async def test_initial_contact_email(candidate, job, db_session):
    log = await send_outreach(
        candidate=candidate,
        job=job,
        channel=OutreachChannel.EMAIL,
        outreach_type=OutreachType.INITIAL_CONTACT,
        db=db_session,
    )
    assert log.id is not None
    assert log.status == OutreachStatus.SENT
    assert log.subject is not None
    assert candidate.name in log.message


@pytest.mark.asyncio
async def test_direct_initial_contact_saves_resume_to_bank(candidate, job, db_session, monkeypatch):
    import app.services.resume_capture as resume_capture

    async def fake_download(url):
        assert url == "https://apna.co/resumes/priya.txt"
        return {
            "ok": True,
            "file_bytes": (
                "Priya Sharma\n"
                "Email: priya.sharma.dev@gmail.com\n"
                "Phone: +91 98765 43210\n"
                "Direct outreach resume capture.\n"
            ).encode("utf-8"),
            "filename": "priya.txt",
            "content_type": "text/plain",
        }

    monkeypatch.setattr(resume_capture, "_download_resume_url", fake_download)
    candidate.source = CandidateSource.APNA
    candidate.resume_url = "https://apna.co/resumes/priya.txt"
    await db_session.flush()

    log = await send_outreach(
        candidate=candidate,
        job=job,
        channel=OutreachChannel.EMAIL,
        outreach_type=OutreachType.INITIAL_CONTACT,
        db=db_session,
    )
    assert log.status == OutreachStatus.SENT
    assert log._resume_capture["ok"] is True

    doc = (await db_session.execute(select(ResumeDoc))).scalar_one()
    assert doc.candidate_id == candidate.id
    assert doc.source == "APNA"
    assert "Direct outreach resume capture" in doc.text


@pytest.mark.asyncio
async def test_whatsapp_outreach(candidate, job, db_session):
    log = await send_outreach(
        candidate=candidate,
        job=job,
        channel=OutreachChannel.WHATSAPP,
        outreach_type=OutreachType.INITIAL_CONTACT,
        db=db_session,
    )
    assert log.status == OutreachStatus.SENT
    assert log.channel == OutreachChannel.WHATSAPP


@pytest.mark.asyncio
async def test_direct_outreach_endpoint_marks_pipeline_contacted(client, db_session):
    job = Job(
        title="Reception Executive",
        company="KGL",
        skills=["Communication"],
        location="Surat",
    )
    candidate = Candidate(
        name="Riya Shah",
        email="riya.shah.hr@gmail.com",
        phone="+919876543211",
        whatsapp="+919876543211",
        skills=["Communication"],
        location="Surat",
        source=CandidateSource.APNA,
    )
    db_session.add_all([job, candidate])
    await db_session.flush()
    entry = ShortlistEntry(
        job_id=job.id,
        candidate_id=candidate.id,
        status=ShortlistStatus.PENDING,
        relationship_type="SOURCED",
    )
    db_session.add(entry)
    await db_session.flush()

    response = await client.post(
        f"/api/v1/outreach/send?candidate_id={candidate.id}"
        f"&job_id={job.id}&channel=WHATSAPP&outreach_type=INITIAL_CONTACT"
    )

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "SENT"
    assert entry.status == ShortlistStatus.CONTACTED


@pytest.mark.asyncio
async def test_outreach_no_contact_fails_gracefully():
    """Candidate with no email/phone should result in FAILED log, not an exception."""
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
    from app.database import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with Session() as db:
        c = Candidate(name="Ghost User", source=CandidateSource.MOCK)
        j = Job(title="Dev", company="Corp")
        db.add(c)
        db.add(j)
        await db.flush()
        log = await send_outreach(
            candidate=c,
            job=j,
            channel=OutreachChannel.EMAIL,
            outreach_type=OutreachType.INITIAL_CONTACT,
            db=db,
        )
        assert log.status == OutreachStatus.FAILED
        assert log.error_detail is not None

    await engine.dispose()


@pytest.mark.asyncio
async def test_sms_outreach(candidate, job, db_session):
    log = await send_outreach(
        candidate=candidate,
        job=job,
        channel=OutreachChannel.SMS,
        outreach_type=OutreachType.INITIAL_CONTACT,
        db=db_session,
    )
    assert log.status == OutreachStatus.SENT
