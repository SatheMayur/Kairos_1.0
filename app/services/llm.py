"""Unified LLM helper — one JSON-returning call that works with Gemini or Claude.

Picks the provider by which key is configured (Gemini preferred when both set).
Returns parsed JSON, or None when no provider is configured / the call fails —
callers then fall back to deterministic rule-based logic.

Gemini is called over its REST API with httpx (already a dependency), so no
extra package is needed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

# Per-attempt ceiling for any single LLM call. The app runs on a 60s serverless
# function; a provider that hangs (slow model, network stall, invalid-but-present
# key) must NEVER consume the whole budget — otherwise the orchestrator / daily
# coordinator returns a 504 instead of falling back to its deterministic plan.
# asyncio.wait_for guarantees we give up well before the function limit.
_LLM_HARD_TIMEOUT = 9         # seconds per attempt
_LLM_MAX_ATTEMPTS = 2         # primary: transient errors (503/429/timeout) get one retry
_LLM_RETRY_BACKOFF = 1.0      # seconds between attempts
# Worst case: primary (9+1+9) + backup single attempt (9) ≈ 28s — under the limit.


def _is_transient(exc: Exception) -> bool:
    """True for momentary provider errors worth retrying (503/429/5xx, timeouts,
    connection blips) — as opposed to a bad request or auth error, which won't
    improve on retry. Gemini's free tier 503s intermittently; one retry recovers
    most of those without falling back to the rule-based plan."""
    if isinstance(exc, (asyncio.TimeoutError, httpx.TimeoutException, httpx.TransportError)):
        return True
    status = getattr(exc, "status_code", None)
    if status is None:
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None)
    if isinstance(status, int):
        return status == 429 or 500 <= status < 600
    # Anthropic SDK error names / generic text fallback.
    name = type(exc).__name__.lower()
    return any(k in name for k in ("ratelimit", "overloaded", "apiconnection", "internalserver", "serviceunavailable"))


async def _call_provider(provider: str, prompt: str, max_tokens: int, s) -> str:
    coro = _call_gemini(prompt, max_tokens, s) if provider == "gemini" \
        else _call_claude(prompt, max_tokens, s)
    return await asyncio.wait_for(coro, timeout=_LLM_HARD_TIMEOUT)

# Runtime overrides loaded from app_settings (so an Anthropic key / provider choice
# pasted in the browser takes effect with no redeploy). Cached per process; the
# save endpoint calls invalidate_runtime() so instances pick it up.
_RUNTIME: dict = {"loaded": False, "anthropic_key": "", "provider": ""}


async def ensure_runtime() -> None:
    if _RUNTIME["loaded"]:
        return
    try:
        from app.database import AsyncSessionLocal
        from app.services.app_settings import get_setting
        async with AsyncSessionLocal() as db:
            _RUNTIME["anthropic_key"] = (await get_setting(db, "anthropic_api_key")) or ""
            _RUNTIME["provider"] = (await get_setting(db, "ai_provider")) or ""
    except Exception:
        pass
    _RUNTIME["loaded"] = True


def invalidate_runtime() -> None:
    _RUNTIME["loaded"] = False


def _eff_anthropic_key(s) -> str:
    return _RUNTIME.get("anthropic_key") or s.anthropic_api_key


def _eff_provider_pref(s) -> str:
    return (_RUNTIME.get("provider") or getattr(s, "ai_provider", "") or "auto").lower()


def llm_provider() -> str:
    """Which provider to use. 'auto' prefers Claude (Anthropic) when its key is set,
    else Gemini. An explicit ai_provider ('claude'/'gemini') forces the choice."""
    s = get_settings()
    pref = _eff_provider_pref(s)
    akey = _eff_anthropic_key(s)
    gkey = s.gemini_api_key
    if pref == "claude" and akey:
        return "claude"
    if pref == "gemini" and gkey:
        return "gemini"
    # auto: Anthropic-first (owner's preference), then Gemini.
    if akey:
        return "claude"
    if gkey:
        return "gemini"
    return "none"


def llm_model() -> str | None:
    s = get_settings()
    return s.claude_model if llm_provider() == "claude" else (
        s.gemini_model if llm_provider() == "gemini" else None)


def _extract_json(text: str) -> dict:
    text = (text or "").strip()
    if "```" in text:
        for part in text.split("```"):
            p = part[4:] if part.lstrip().startswith("json") else part
            p = p.strip()
            if p.startswith("{"):
                text = p
                break
    if not text.startswith("{"):
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if m:
            text = m.group(0)
    return json.loads(text)


async def _call_gemini(prompt: str, max_tokens: int, s) -> str:
    model = s.gemini_model or "gemini-2.5-flash"
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={s.gemini_api_key}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "maxOutputTokens": max_tokens,
            "temperature": 0.4,
            "responseMimeType": "application/json",
            # Disable "thinking" so the token budget goes to the answer (Gemini 2.5
            # otherwise spends tokens thinking and can truncate the JSON).
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.post(url, json=payload)
        r.raise_for_status()
        data = r.json()
        return data["candidates"][0]["content"]["parts"][0]["text"]


async def _call_claude(prompt: str, max_tokens: int, s) -> str:
    import anthropic
    # Without an explicit timeout the Anthropic SDK waits up to 600s — far past the
    # 60s function limit. Pin it so a slow Claude call fails fast and we fall back.
    client = anthropic.AsyncAnthropic(api_key=_eff_anthropic_key(s), timeout=20.0)
    msg = await client.messages.create(
        model=s.claude_model,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    return msg.content[0].text


async def llm_selftest() -> dict:
    """Live round-trip against the configured provider for the health endpoint.

    Unlike llm_json (which swallows errors and returns None so callers fall back),
    this surfaces the real provider error message so we can see WHY the AI is or
    isn't working. Never raises; never returns the API key."""
    await ensure_runtime()
    s = get_settings()
    provider = llm_provider()
    out = {"provider": provider, "model": llm_model(), "ok": False,
           "got_json": False, "error": None, "raw_sample": None}
    if provider == "none":
        out["error"] = "No AI key configured (set a Gemini or Anthropic key)."
        return out
    try:
        coro = _call_gemini(_SELFTEST_PROMPT, 100, s) if provider == "gemini" \
            else _call_claude(_SELFTEST_PROMPT, 100, s)
        text = await asyncio.wait_for(coro, timeout=_LLM_HARD_TIMEOUT)
        out["ok"] = True
        out["raw_sample"] = (text or "")[:200]
        try:
            _extract_json(text)
            out["got_json"] = True
        except Exception as je:
            out["error"] = f"Provider replied but JSON parse failed: {je}"
    except asyncio.TimeoutError:
        out["error"] = f"Timed out after {_LLM_HARD_TIMEOUT}s"
    except Exception as exc:
        # Trim provider error text and strip anything that looks like the key.
        msg = str(exc)
        akey = _eff_anthropic_key(s) or s.gemini_api_key
        if akey:
            msg = msg.replace(akey, "***")
        out["error"] = msg[:300]
    return out


_SELFTEST_PROMPT = 'Reply with ONLY this JSON and nothing else: {"ok": true}'


def _secondary_provider(s, primary: str) -> str | None:
    """The other provider to fail over to, if its key is configured."""
    if primary == "gemini" and _eff_anthropic_key(s):
        return "claude"
    if primary == "claude" and s.gemini_api_key:
        return "gemini"
    return None


async def _try_provider(provider: str, prompt: str, max_tokens: int, s,
                        *, max_attempts: int = _LLM_MAX_ATTEMPTS) -> dict | None:
    """One provider, with a short retry on transient errors. Returns parsed JSON,
    or None if it ultimately fails. Never raises."""
    for attempt in range(1, max_attempts + 1):
        try:
            text = await _call_provider(provider, prompt, max_tokens, s)
            return _extract_json(text)
        except Exception as exc:
            transient = _is_transient(exc)
            logger.warning("LLM (%s) attempt %d/%d failed%s: %s",
                           provider, attempt, max_attempts,
                           " [transient]" if transient else "", str(exc)[:160])
            if not transient or attempt == max_attempts:
                return None
            await asyncio.sleep(_LLM_RETRY_BACKOFF)
    return None


async def llm_json(prompt: str, max_tokens: int = 600) -> dict | None:
    """Send a prompt, return parsed JSON. None if no provider or on failure.

    Resilient by design: the primary provider gets a quick retry on transient
    errors (Gemini's free tier 503s now and then); if it still fails and a second
    provider's key is configured, we fail over to it once before giving up — so
    the AI brain keeps working through one provider's outage. The deterministic
    rule-based fallback in callers is the final safety net."""
    await ensure_runtime()
    s = get_settings()
    provider = llm_provider()
    if provider == "none":
        return None

    result = await _try_provider(provider, prompt, max_tokens, s)
    if result is not None:
        return result

    backup = _secondary_provider(s, provider)
    if backup:
        logger.warning("LLM: primary '%s' failed — failing over to '%s'", provider, backup)
        result = await _try_provider(backup, prompt, max_tokens, s, max_attempts=1)
        if result is not None:
            return result

    logger.warning("LLM: all providers failed — caller will use deterministic fallback")
    return None
