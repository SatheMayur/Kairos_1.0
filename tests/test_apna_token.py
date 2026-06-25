"""Apna tokens are short-lived JWTs. We detect expiry locally so a stale token
produces clear, plain-English recovery steps instead of a raw 401 dump, and the
host is configurable in case Apna moves the endpoint."""
import base64
import json
import time

from app.adapters.apna import (
    token_expiry, token_is_expired, expired_token_message, _clean_token,
)


def _jwt(exp: int | None) -> str:
    body = {"id": "1"}
    if exp is not None:
        body["exp"] = exp
    seg = base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
    return f"eyJhbGci.{seg}.sig"


def test_reads_expiry_from_jwt():
    assert token_expiry(_jwt(1782127550)) == 1782127550


def test_expired_token_detected():
    assert token_is_expired(_jwt(int(time.time()) - 60)) is True


def test_fresh_token_not_expired():
    assert token_is_expired(_jwt(int(time.time()) + 3600)) is False


def test_no_exp_claim_is_not_treated_as_expired():
    # If we can't read an expiry, don't block the call on a false assumption.
    assert token_is_expired(_jwt(None)) is False


def test_garbage_token_is_not_expired():
    assert token_expiry("not-a-jwt") is None
    assert token_is_expired("not-a-jwt") is False


def test_clean_token_strips_quotes_and_prefix():
    assert _clean_token('"Bearer eyJabc"') == "eyJabc"
    assert _clean_token("Token eyJxyz") == "eyJxyz"


def test_expired_message_is_plain_english_and_actionable():
    msg = expired_token_message(_jwt(1782127550))
    assert "expired" in msg.lower()
    assert "employer.apna.co" in msg
    assert "Connect Apna" in msg
    # No developer jargon a non-technical owner wouldn't understand. ("JWT" is
    # allowed only because it's part of the real on-screen field label we point
    # her to — "Apna JWT Token" — which helps her find the box.)
    for jargon in ("localStorage", "401", "HTTP ", "endpoint", "traceback"):
        assert jargon not in msg
