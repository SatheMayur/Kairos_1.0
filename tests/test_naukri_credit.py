"""Naukri credit protection: idempotency + audit trail (2026-07 credit-burn fix)."""
import base64
import time

import pytest
from sqlalchemy import select

from app.models.candidate import Candidate, CandidateSource
from app.models.naukri_credit_event import NaukriCreditEvent, CreditAction, CreditOutcome
from app.models.resume_doc import ResumeDoc
from app.models.source_usage_transaction import SourceUsageTransaction
from app.services.naukri_credit import parse_uid, find_known_candidate, log_credit_event


def test_parse_uid():
    assert parse_uid("naukri:abc123:key456") == "abc123"
    assert parse_uid("naukri:abc123:") == "abc123"
    assert parse_uid("apna:xyz") is None
    assert parse_uid("") is None
    assert parse_uid(None) is None
    assert parse_uid("naukri::key") is None


async def test_find_known_candidate_matches_uid_across_rotated_keys(db_session):
    """The contact key rotates per search — matching must use the stable uniqueId."""
    cand = Candidate(name="Known Person", phone="+919876543210",
                     source=CandidateSource.NAUKRI, source_ref="naukri:UID42:oldkey")
    db_session.add(cand)
    await db_session.flush()

    found = await find_known_candidate(db_session, "naukri:UID42:completely-new-key")
    assert found is not None and found.id == cand.id

    assert await find_known_candidate(db_session, "naukri:OTHER:k") is None


async def test_find_known_candidate_ignores_contactless_records(db_session):
    """A saved Naukri record with NO contact is not 'known' — unlocking it is
    the whole point, so the idempotency check must not block it."""
    db_session.add(Candidate(name="No Contact", email=None, phone=None, whatsapp=None,
                             source=CandidateSource.NAUKRI, source_ref="naukri:UID77:k"))
    await db_session.flush()
    assert await find_known_candidate(db_session, "naukri:UID77:k2") is None


async def test_log_credit_event_writes_row(db_session):
    await log_credit_event(db_session, source_ref="naukri:UID9:k",
                           action_type=CreditAction.CONTACT_UNLOCK,
                           outcome=CreditOutcome.UNLOCKED, job_id=None,
                           detail="test")
    rows = (await db_session.execute(select(NaukriCreditEvent))).scalars().all()
    assert len(rows) == 1
    assert rows[0].external_uid == "UID9"
    assert rows[0].action_type == "CONTACT_UNLOCK"
    assert rows[0].outcome == "UNLOCKED"
    txns = (await db_session.execute(select(SourceUsageTransaction))).scalars().all()
    assert len(txns) == 1
    assert txns[0].source == "NAUKRI"
    assert txns[0].source_candidate_id == "UID9"
    assert txns[0].action_type == "CONTACT_UNLOCK"
    assert txns[0].credit_consumed is True
    assert txns[0].import_status == "UNLOCKED"


async def test_contact_endpoint_answers_known_profile_without_credit(client, db_session):
    """POST /naukri-resdex/contact for an already-unlocked profile must return the
    stored contact and log SKIPPED_KNOWN — never touching Naukri."""
    cand = Candidate(name="Already Unlocked", phone="+919812345678", email="a@b.com",
                     source=CandidateSource.NAUKRI, source_ref="naukri:KNOWN1:old")
    db_session.add(cand)
    await db_session.flush()

    r = await client.post("/api/v1/sourcing/naukri-resdex/contact",
                          json={"source_ref": "naukri:KNOWN1:rotated-key"})
    assert r.status_code == 200
    body = r.json()
    assert body["already_known"] is True
    assert body["phone"] == "+919812345678"
    assert body["candidate_id"] == cand.id

    events = (await db_session.execute(select(NaukriCreditEvent))).scalars().all()
    assert any(e.outcome == CreditOutcome.SKIPPED_KNOWN for e in events)
    txns = (await db_session.execute(select(SourceUsageTransaction))).scalars().all()
    assert any(t.import_status == CreditOutcome.SKIPPED_KNOWN and t.credit_consumed is False for t in txns)


async def test_credit_report_endpoint(client, db_session):
    await log_credit_event(db_session, source_ref="naukri:R1:k",
                           action_type=CreditAction.CONTACT_UNLOCK,
                           outcome=CreditOutcome.SKIPPED_KNOWN)
    await log_credit_event(db_session, source_ref="naukri:R1:k2",
                           action_type=CreditAction.CONTACT_UNLOCK,
                           outcome=CreditOutcome.UNLOCKED)
    r = await client.get("/api/v1/sourcing/naukri-resdex/credit-report")
    assert r.status_code == 200
    body = r.json()
    assert body["credits_saved_by_idempotency"] == 1
    assert body["events_by_action_outcome"]["CONTACT_UNLOCK:UNLOCKED"] == 1
    # R1 was attempted twice → shows up as a repeated access
    assert any(x["external_uid"] == "R1" for x in body["repeated_access_uids"])


async def test_resume_fetch_saves_downloaded_file_to_resume_bank(client, db_session, monkeypatch):
    import app.api.sourcing as sourcing_api

    cand = Candidate(
        name="Naukri Resume Candidate",
        source=CandidateSource.NAUKRI,
        source_ref="naukri:RESUME1:live-key",
    )
    db_session.add(cand)
    await db_session.flush()

    resume_text = (
        "Naukri Resume Candidate\n"
        "Email: resume.candidate@example.com\n"
        "Phone: +91 98765 43210\n"
        "Summary: Store this downloaded resume in the Resume Bank.\n"
    )

    async def fake_queue_resume(key, sid):
        assert key == "live-key"
        return {
            "resume_url": "https://resdex.naukri.com/resume/resume1.txt",
            "filename": "resume1.txt",
            "content_type": "text/plain",
            "file_base64": base64.b64encode(resume_text.encode("utf-8")).decode("ascii"),
            "size_bytes": len(resume_text.encode("utf-8")),
        }

    monkeypatch.setattr(sourcing_api, "_last_relay_poll", time.time())
    monkeypatch.setattr(sourcing_api, "_queue_resume_and_wait", fake_queue_resume)

    resp = await client.post(
        "/api/v1/sourcing/naukri-resdex/get-resume",
        json={"candidate_id": cand.id},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["saved_to_resume_bank"] is True
    assert body["resume_id"]
    assert body["resume_url"].startswith("/static/resumes/")

    doc = (await db_session.execute(
        select(ResumeDoc).where(ResumeDoc.id == body["resume_id"])
    )).scalar_one()
    assert doc.candidate_id == cand.id
    assert doc.source == "NAUKRI"
    assert "Store this downloaded resume" in doc.text
    assert doc.file_path.startswith("/static/resumes/")

    await db_session.refresh(cand)
    assert cand.resume_url == doc.file_path


async def test_resume_fetch_url_only_still_creates_resume_bank_row(client, db_session, monkeypatch):
    import app.api.sourcing as sourcing_api

    cand = Candidate(
        name="URL Only Candidate",
        source=CandidateSource.NAUKRI,
        source_ref="naukri:RESUME2:rotated-key",
        raw_profile="URL Only Candidate profile from Naukri",
    )
    db_session.add(cand)
    await db_session.flush()

    async def fake_queue_resume(key, sid):
        assert key == "rotated-key"
        return {"resume_url": "https://resdex.naukri.com/resume/resume2.pdf"}

    monkeypatch.setattr(sourcing_api, "_last_relay_poll", time.time())
    monkeypatch.setattr(sourcing_api, "_queue_resume_and_wait", fake_queue_resume)

    resp = await client.post(
        "/api/v1/sourcing/naukri-resdex/get-resume",
        json={"candidate_id": cand.id},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["saved_to_resume_bank"] is True
    assert body["resume_url"] == "https://resdex.naukri.com/resume/resume2.pdf"

    doc = (await db_session.execute(
        select(ResumeDoc).where(ResumeDoc.id == body["resume_id"])
    )).scalar_one()
    assert doc.candidate_id == cand.id
    assert doc.source == "NAUKRI"
    assert doc.file_path == "https://resdex.naukri.com/resume/resume2.pdf"
    assert doc.size_bytes == 0

    await db_session.refresh(cand)
    assert cand.resume_url == doc.file_path
