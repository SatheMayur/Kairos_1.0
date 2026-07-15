"""Application-wide leak fixes (2026-07-15 audit): message gating, FK cleanup,
status-transition guard, input validation, credential redaction."""
import pytest
from sqlalchemy import select

from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job, JobStatus
from app.models.shortlist import (
    ShortlistEntry, ShortlistStatus, validate_status_transition,
)
from app.models.outreach import OutreachChannel, OutreachLog, OutreachType, OutreachStatus
from app.models.wa_queue import WAQueue
from app.models.resume_doc import ResumeDoc
from app.models.naukri_credit_event import NaukriCreditEvent


# ── Status-transition guard ───────────────────────────────────────────────────

def test_transition_blocks_leap_to_hire():
    assert validate_status_transition(ShortlistStatus.PENDING, ShortlistStatus.HIRED)
    assert validate_status_transition(ShortlistStatus.SHORTLISTED, ShortlistStatus.OFFER_SENT)
    assert validate_status_transition(ShortlistStatus.CONTACTED, ShortlistStatus.SELECTED)


def test_transition_allows_normal_hr_moves():
    # Advance, reject, re-open — all fine.
    assert validate_status_transition(ShortlistStatus.PENDING, ShortlistStatus.SHORTLISTED) is None
    assert validate_status_transition(ShortlistStatus.SHORTLISTED, ShortlistStatus.CONTACTED) is None
    assert validate_status_transition(ShortlistStatus.CONTACTED, ShortlistStatus.REJECTED) is None
    assert validate_status_transition(ShortlistStatus.REJECTED, ShortlistStatus.SHORTLISTED) is None
    # Offer/hire AFTER an interview stage is allowed.
    assert validate_status_transition(ShortlistStatus.INTERVIEW_COMPLETED, ShortlistStatus.SELECTED) is None
    assert validate_status_transition(ShortlistStatus.SELECTED, ShortlistStatus.HIRED) is None


async def test_patch_shortlist_rejects_illegal_jump(client, db_session):
    job = Job(title="Design Engineer", location="Surat", salary_max=30000)
    cand = Candidate(name="Jump Test", phone="+919812360001", source=CandidateSource.MANUAL)
    db_session.add_all([job, cand]); await db_session.flush()
    e = ShortlistEntry(job_id=job.id, candidate_id=cand.id, score=50,
                       status=ShortlistStatus.PENDING, relationship_type="SOURCED")
    db_session.add(e); await db_session.flush(); await db_session.commit()

    r = await client.patch(f"/api/v1/shortlist/{e.id}", json={"status": "HIRED"})
    assert r.status_code == 422
    assert "interview" in r.json()["detail"].lower()

    # A legal advance still works.
    r2 = await client.patch(f"/api/v1/shortlist/{e.id}", json={"status": "SHORTLISTED"})
    assert r2.status_code == 200


# ── FK cleanup on delete/merge ────────────────────────────────────────────────

async def _candidate_with_all_fks(db, name="FK Test", phone="+919812360010"):
    cand = Candidate(name=name, phone=phone, source=CandidateSource.NAUKRI,
                     source_ref="naukri:FK1:k")
    job = Job(title="Design Engineer", location="Surat", salary_max=30000)
    db.add_all([cand, job]); await db.flush()
    db.add_all([
        ShortlistEntry(candidate_id=cand.id, job_id=job.id, score=0,
                       status=ShortlistStatus.PENDING, relationship_type="SOURCED"),
        OutreachLog(candidate_id=cand.id, job_id=job.id, channel=OutreachChannel.WHATSAPP,
                    outreach_type=OutreachType.INITIAL_CONTACT, message="hi",
                    status=OutreachStatus.SENT),
        WAQueue(phone=phone, message="hi", candidate_id=cand.id, job_id=job.id),
        ResumeDoc(candidate_id=cand.id, job_id=job.id, source="UPLOAD",
                  filename="cv.pdf", text="x", text_hash="h1", size_bytes=1),
        NaukriCreditEvent(candidate_id=cand.id, job_id=job.id,
                          action_type="CONTACT_UNLOCK", outcome="UNLOCKED"),
    ])
    await db.flush()
    return cand, job


async def test_delete_candidate_leaves_no_dangling_rows(client, db_session):
    cand, job = await _candidate_with_all_fks(db_session)
    cid = cand.id
    await db_session.commit()

    r = await client.delete(f"/api/v1/candidates/{cid}")
    assert r.status_code == 204

    # Dependent rows gone…
    for Model in (ShortlistEntry, OutreachLog, WAQueue, ResumeDoc):
        rows = (await db_session.execute(
            select(Model).where(Model.candidate_id == cid))).scalars().all()
        assert rows == [], f"{Model.__name__} left dangling rows"
    # …but the credit audit survives, detached.
    ev = (await db_session.execute(select(NaukriCreditEvent))).scalars().all()
    assert len(ev) == 1 and ev[0].candidate_id is None


async def test_merge_candidate_repoints_all_fks(client, db_session):
    keep, job = await _candidate_with_all_fks(db_session, "Keep", "+919812360020")
    dupe = Candidate(name="Dupe", phone="+919812360021", source=CandidateSource.NAUKRI,
                     source_ref="naukri:FK2:k")
    db_session.add(dupe); await db_session.flush()
    db_session.add_all([
        WAQueue(phone="+919812360021", message="hi", candidate_id=dupe.id, job_id=job.id),
        ResumeDoc(candidate_id=dupe.id, source="UPLOAD", filename="d.pdf",
                  text="y", text_hash="h2", size_bytes=1),
        NaukriCreditEvent(candidate_id=dupe.id, action_type="CONTACT_UNLOCK", outcome="UNLOCKED"),
    ])
    await db_session.flush()
    dupe_id, keep_id = dupe.id, keep.id
    await db_session.commit()

    r = await client.post(f"/api/v1/candidates/{keep_id}/merge?duplicate_id={dupe_id}")
    assert r.status_code == 200
    for Model in (WAQueue, ResumeDoc, NaukriCreditEvent):
        assert (await db_session.execute(
            select(Model).where(Model.candidate_id == dupe_id))).scalars().all() == []


async def test_delete_job_detaches_resume_and_audit(client, db_session):
    cand, job = await _candidate_with_all_fks(db_session, "JobDel", "+919812360030")
    jid = job.id
    await db_session.commit()

    r = await client.delete(f"/api/v1/jobs/{jid}?force=true")
    assert r.status_code in (200, 204)
    # wa_queue for the dead job is gone…
    assert (await db_session.execute(
        select(WAQueue).where(WAQueue.job_id == jid))).scalars().all() == []
    # …resume + credit audit survive with job_id detached.
    rd = (await db_session.execute(select(ResumeDoc))).scalars().all()
    assert rd and all(r.job_id is None for r in rd)
    ev = (await db_session.execute(select(NaukriCreditEvent))).scalars().all()
    assert ev and all(e.job_id is None for e in ev)


# ── Input validation ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("bad", [
    {"name": "Neg Sal", "phone": "+919812360040", "expected_salary": -5000},
    {"name": "Huge Sal", "phone": "+919812360041", "expected_salary": 2_600_000_000},
    {"name": "Neg Exp", "phone": "+919812360042", "experience_years": -5},
    {"name": "Ancient", "phone": "+919812360043", "experience_years": 500},
    {"name": "Neg Notice", "phone": "+919812360044", "notice_period_days": -30},
])
async def test_candidate_numeric_bounds_rejected(client, bad):
    r = await client.post("/api/v1/candidates", json=bad)
    assert r.status_code == 422


async def test_valid_candidate_still_accepted(client):
    r = await client.post("/api/v1/candidates", json={
        "name": "Good One", "phone": "+919812360050",
        "expected_salary": 25000, "experience_years": 2.5, "notice_period_days": 30,
    })
    assert r.status_code == 201


def test_phone_garbage_rejected_at_model():
    c = Candidate(name="Junk Phone", phone="abcdefghij", source=CandidateSource.MANUAL)
    assert c.phone is None       # not enough digits → stored as nothing
    c2 = Candidate(name="Real Phone", phone="98765 43210", source=CandidateSource.MANUAL)
    assert c2.phone == "+919876543210"


# ── Credential redaction ──────────────────────────────────────────────────────

async def test_session_debug_never_echoes_cookie_bytes(client):
    r = await client.get("/api/v1/sourcing/naukri-resdex/session")
    assert r.status_code == 200
    body = r.json()
    assert "cookie_preview" not in body
    assert "cookie_names" in body   # names only, no values
