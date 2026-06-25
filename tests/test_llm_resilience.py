"""LLM resilience: transient errors get a quick retry, then fail over to a second
provider when its key is set, and never block past the per-attempt ceiling. The
deterministic rule-based plan in callers is the final net; these tests lock in
the layer above it."""
import asyncio
import httpx
import pytest

from app.services import llm
from app.config import get_settings


def _http_error(status: int):
    req = httpx.Request("POST", "http://x")
    return httpx.HTTPStatusError(str(status), request=req, response=httpx.Response(status, request=req))


@pytest.fixture(autouse=True)
def _fast_backoff(monkeypatch):
    monkeypatch.setattr(llm, "_LLM_RETRY_BACKOFF", 0.001)
    yield


@pytest.mark.asyncio
async def test_transient_retries_then_fails_over(monkeypatch):
    calls = {"gemini": 0, "claude": 0}

    async def fake(provider, prompt, mt, s):
        calls[provider] += 1
        if provider == "gemini":
            raise _http_error(503)
        return '{"ok": true}'

    monkeypatch.setattr(llm, "_call_provider", fake)
    monkeypatch.setattr(llm, "_RUNTIME", {"loaded": True, "anthropic_key": "sk", "provider": "gemini"})
    object.__setattr__(get_settings(), "gemini_api_key", "g")

    result = await llm.llm_json("hi")
    assert result == {"ok": True}
    assert calls["gemini"] == llm._LLM_MAX_ATTEMPTS  # primary retried
    assert calls["claude"] == 1                       # failed over once


@pytest.mark.asyncio
async def test_non_transient_not_retried(monkeypatch):
    calls = {"n": 0}

    async def fake(provider, prompt, mt, s):
        calls["n"] += 1
        raise _http_error(400)

    monkeypatch.setattr(llm, "_call_provider", fake)
    # No backup key → no failover.
    monkeypatch.setattr(llm, "_RUNTIME", {"loaded": True, "anthropic_key": "", "provider": "gemini"})
    object.__setattr__(get_settings(), "gemini_api_key", "g")

    result = await llm.llm_json("x")
    assert result is None
    assert calls["n"] == 1  # a 400 won't improve on retry


@pytest.mark.asyncio
async def test_no_provider_returns_none(monkeypatch):
    monkeypatch.setattr(llm, "_RUNTIME", {"loaded": True, "anthropic_key": "", "provider": ""})
    object.__setattr__(get_settings(), "gemini_api_key", "")
    assert await llm.llm_json("x") is None


def test_is_transient_classification():
    assert llm._is_transient(_http_error(503)) is True
    assert llm._is_transient(_http_error(429)) is True
    assert llm._is_transient(asyncio.TimeoutError()) is True
    assert llm._is_transient(_http_error(400)) is False
    assert llm._is_transient(_http_error(401)) is False
    assert llm._is_transient(ValueError("bad json")) is False
