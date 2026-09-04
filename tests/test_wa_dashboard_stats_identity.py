"""wa_dashboard_stats(): "Candidates Replied" must exclude candidates whose
only inbound messages were confirmed business-account/bot/wrong-number
sender-identity checks (Track A) — the Rahul Srivastava / Nirmaya Care case
was being counted as a genuine reply before this fix.
"""
import pytest

from app.models.candidate import Candidate, CandidateSource
from app.models.conversation import Conversation
from app.models.job import Job
from app.models.sender_identity import SenderIdentityCheck


@pytest.mark.asyncio
async def test_business_account_reply_excluded_from_replied_count(client, db_session):
    job = Job(title="Sales Manager – Lithium Battery", company="KGL")
    db_session.add(job)
    await db_session.flush()

    # Candidate whose only inbound message was a confirmed business auto-reply.
    bad = Candidate(name="Rahul Srivastava", phone="9512881595", whatsapp="9512881595",
                    source=CandidateSource.APNA)
    db_session.add(bad)
    await db_session.flush()
    db_session.add(Conversation(
        candidate_id=bad.id, job_id=job.id, status="ACTIVE", collected={},
        history=[{"dir": "in", "text": "Welcome to Nirmaya Care"}],
    ))
    db_session.add(SenderIdentityCheck(
        candidate_id=bad.id, sender_type="AUTOMATED_BOT",
        identity_match_status="MISMATCH", automation_allowed=False,
    ))

    # A genuine candidate reply must still be counted.
    good = Candidate(name="Priya Shah", phone="9812349999", whatsapp="9812349999",
                     source=CandidateSource.MANUAL)
    db_session.add(good)
    await db_session.flush()
    db_session.add(Conversation(
        candidate_id=good.id, job_id=job.id, status="ACTIVE", collected={},
        history=[{"dir": "in", "text": "Yes I am interested"}],
    ))
    db_session.add(SenderIdentityCheck(
        candidate_id=good.id, sender_type="VERIFIED_CANDIDATE",
        identity_match_status="MATCHED", automation_allowed=True,
    ))
    await db_session.commit()

    resp = await client.get("/api/v1/wa/dashboard/stats")
    assert resp.status_code == 200
    data = resp.json()
    assert data["replied"] == 1
    assert data["automated_bot_replies"] == 1
    assert data["business_account_replies"] == 0


@pytest.mark.asyncio
async def test_conversation_with_no_identity_checks_still_counts(client, db_session):
    """Historical conversations that predate this feature have zero
    SenderIdentityCheck rows — they must not be excluded by that absence."""
    job = Job(title="Admin Executive", company="KGL")
    db_session.add(job)
    await db_session.flush()
    cand = Candidate(name="Old Conversation", phone="9812340000", whatsapp="9812340000",
                     source=CandidateSource.MANUAL)
    db_session.add(cand)
    await db_session.flush()
    db_session.add(Conversation(
        candidate_id=cand.id, job_id=job.id, status="ACTIVE", collected={},
        history=[{"dir": "in", "text": "Yes"}],
    ))
    await db_session.commit()

    resp = await client.get("/api/v1/wa/dashboard/stats")
    assert resp.status_code == 200
    assert resp.json()["replied"] == 1
