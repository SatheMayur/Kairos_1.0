"""Cross-trigger run locks — audit CR-8 ("no cross-trigger scheduler lock").

The same logical routine (outreach sweep, follow-ups, watchdog, ...) can be
started from several triggers at once: the local APScheduler, the /cron/*
endpoints (Vercel cron / the daily routine / manual curl) and dashboard
buttons. Two overlapping runs each SELECT the same candidates before either
commits, so every overlap is a double-message risk.

These named in-process locks give every trigger the same rule: if the routine
is already running, SKIP and say so — never queue up behind it (a queued run
would immediately re-process the selection the first run just handled, from a
stale snapshot). asyncio locks are sufficient: the app runs as one local
process; on serverless the APScheduler is disabled and a Vercel cron never
overlaps itself.
"""
import asyncio
import functools
from contextlib import asynccontextmanager

from app.utils.logging import get_logger

logger = get_logger(__name__)

_locks: dict[str, asyncio.Lock] = {}


def _lock(name: str) -> asyncio.Lock:
    return _locks.setdefault(name, asyncio.Lock())


@asynccontextmanager
async def try_run(name: str):
    """Yield True with the lock held, or False when `name` is already running.

    The locked() check and the acquire have no await between them, so
    check-then-acquire is atomic on the event loop.
    """
    lock = _lock(name)
    if lock.locked():
        yield False
        return
    async with lock:
        yield True


def locked_job(name: str):
    """Decorator: skip the wrapped coroutine when `name` is already running.

    On skip it returns {"skipped": True, ...} — FastAPI endpoints surface that
    in the response (and /cron/daily records it per step); APScheduler jobs
    just ignore the return value. functools.wraps keeps the original signature
    visible so FastAPI dependency injection still works on decorated endpoints.
    """
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            async with try_run(name) as acquired:
                if not acquired:
                    logger.warning("[RUN-LOCK] '%s' already running — this trigger skipped", name)
                    return {"skipped": True,
                            "reason": f"'{name}' is already running via another trigger"}
                return await fn(*args, **kwargs)
        return wrapper
    return deco
