"""The interview slot-proposal email must link to the real confirmation
route (/api/v1/interviews/confirm/{token}), not a path that 404s.

Found via live production data: multiple real candidates replied "the
confirm slot link is not working" after receiving this email, and — since
the WhatsApp agent had no interview context of its own at the time (see the
other interview-context fixes this session) — never got unstuck. Across the
4 active jobs, zero interviews were confirmed in the 10 days before this fix.
"""
from app.models.candidate import Candidate, CandidateSource
from app.models.job import Job
from app.services.outreach import _render_slot_proposal


def test_slot_proposal_confirm_url_matches_the_real_route():
    from app.config import get_settings

    candidate = Candidate(name="Test Candidate", email="t@example.com",
                          source=CandidateSource.MOCK)
    job = Job(title="Process Engineer", company="KGL")
    _, body = _render_slot_proposal(
        candidate, job, slots=["Monday, 20 July 2026 10:00 AM IST"], token="abc123",
    )
    base = get_settings().interview_confirmation_base_url_resolved
    assert f"{base}/api/v1/interviews/confirm/abc123" in body
    assert f"{base}/confirm/abc123" not in body
