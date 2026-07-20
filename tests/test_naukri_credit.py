"""Naukri credit protection: idempotency + audit trail (2026-07 credit-burn fix)."""
import pytest
from sqlalchemy import select

from app.models.candidate import Candidate, CandidateSource
from app.models.naukri_credit_event import NaukriCreditEvent, CreditAction, CreditOutcome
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
