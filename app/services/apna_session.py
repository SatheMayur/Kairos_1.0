"""Server-side Apna session manager — keeps the Apna JWT fresh automatically.

The Apna employer token expires every ~7 days. Rather than making Kirti paste a
new one each week, the server drives a persistent Chromium profile
(.apna_login_profile) that stays logged into Apna:

  • refresh_headless()  — silent, scheduled every 12h; renews the JWT with no
                          human interaction as long as the Apna session is alive.
  • start_login()       — opens a VISIBLE window for the one-time OTP login that
                          seeds (or re-seeds) the profile. Returns immediately.

Both shell out to apna_token_refresh.py so Playwright never runs inside the
uvicorn event loop. A single lock guarantees only one Chromium ever touches the
profile at a time (two would clash on the profile lock).
"""
import asyncio
import json
import sys
from pathlib import Path

from app.utils.logging import get_logger

logger = get_logger(__name__)

# repo root = .../app/services/apna_session.py → parents[2]
BASE = Path(__file__).resolve().parents[2]
SCRIPT = BASE / "apna_token_refresh.py"

_lock = asyncio.Lock()      # serialize Chromium access to the profile
_login_active = False       # a visible login window is currently open


def _python() -> str:
    """The interpreter running the server (the project .venv python)."""
    return sys.executable or "python"


def _parse_result(out: bytes) -> dict:
    for line in (out or b"").decode(errors="replace").splitlines():
        if line.startswith("RESULT "):
            try:
                return json.loads(line[len("RESULT "):])
            except Exception:
                pass
    return {"ok": False, "reason": "no_result"}


def is_busy() -> bool:
    return _lock.locked() or _login_active


async def refresh_headless(timeout: float = 120) -> dict:
    """Silently renew the token from the logged-in profile. Waits for the result."""
    if is_busy():
        return {"ok": False, "reason": "busy",
                "message": "An Apna refresh or login is already running."}
    async with _lock:
        try:
            proc = await asyncio.create_subprocess_exec(
                _python(), str(SCRIPT), cwd=str(BASE),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except Exception as exc:
            logger.error("Apna refresh could not start: %s", exc)
            return {"ok": False, "reason": "spawn_failed", "message": str(exc)}
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return {"ok": False, "reason": "timeout"}
        result = _parse_result(out)
        if not result.get("ok"):
            logger.info("Apna headless refresh: %s | stderr=%s",
                        result, (err or b"")[:300].decode(errors="replace"))
        else:
            logger.info("Apna token refreshed (expires_at=%s)", result.get("expires_at"))
        return result


async def start_login() -> dict:
    """Open a visible Apna login window (fire-and-forget). Returns immediately.

    The window stays open up to 20 min waiting for the OTP login; once a fresh
    token appears it is saved and the window closes on its own. The UI polls
    session status to know when it's done.
    """
    global _login_active
    if is_busy():
        return {"started": False, "reason": "busy",
                "message": "A login window or refresh is already running."}
    _login_active = True

    async def _runner():
        global _login_active
        async with _lock:
            try:
                proc = await asyncio.create_subprocess_exec(
                    _python(), str(SCRIPT), "--login", cwd=str(BASE),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                out, err = await proc.communicate()
                logger.info("Apna login window finished: %s", _parse_result(out))
            except Exception as exc:
                logger.error("Apna login window failed: %s", exc)
            finally:
                _login_active = False

    asyncio.create_task(_runner())
    return {"started": True}
