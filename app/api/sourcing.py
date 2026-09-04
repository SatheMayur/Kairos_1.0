"""Sourcing API — Apify-powered LinkedIn search + Naukri Resdex live search."""
import asyncio
import base64
import binascii
import uuid as _uuid
from collections import deque
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.api.deps import get_db, get_current_user, require_role
from app.security import SessionUser
from app.models.job import Job
from app.services.sourcing import source_candidates_for_job
from app.config import get_settings
from app.utils.logging import get_logger

router = APIRouter(prefix="/sourcing", tags=["sourcing"])
logger = get_logger(__name__)
settings = get_settings()

# ── Browser-proxied search queue ──────────────────────────────────────────────
# When direct server→Naukri calls are CAPTCHA-blocked, we queue the search here.
# The Chrome extension polls GET /pending-search, makes the fetch from Chrome
# (which has a real browser TLS fingerprint), and POSTs results back.

_pending_queue: deque = deque(maxlen=20)   # dicts: {id, keywords, location, ...}
_search_results: dict = {}                 # id → list[dict] candidate tuples
_last_relay_poll: float = 0.0              # epoch of the last /pending-search poll (relay heartbeat)

# Auto-load persisted cookies on module import (survives server restarts)
_COOKIE_FILE = Path(__file__).parent.parent.parent / ".naukri_cookies.txt"
if _COOKIE_FILE.exists() and not settings.naukri_resdex_cookies:
    try:
        _saved = _COOKIE_FILE.read_text(encoding="utf-8").strip()
        if _saved and "UNPC=" in _saved:
            settings.naukri_resdex_cookies = _saved
            logger.info("Naukri cookies auto-loaded from .naukri_cookies.txt")
    except Exception:
        pass


# ── Naukri Resdex live search ─────────────────────────────────────────────────
# IMPORTANT: these specific routes must come BEFORE the generic /{job_id} route

class NaukriSearchRequest(BaseModel):
    keywords: list[str]
    location: Optional[str] = None
    experience_min: Optional[float] = None
    experience_max: Optional[float] = None
    limit: int = 40
    cookies: Optional[str] = None          # paste fresh cookies; falls back to env var
    job_id: Optional[int] = None           # if set, score + shortlist against this job
    save_candidates: bool = False          # True → persist to DB; False → preview only


@router.post("/naukri-resdex")
async def search_naukri_resdex(
    payload: NaukriSearchRequest,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Live Naukri Resdex candidate search.

    Cookies can be:
    - Pasted in the request body (``cookies`` field) — takes precedence
    - Set in the ``NAUKRI_RESDEX_COOKIES`` environment variable
    - Updated via ``POST /sourcing/naukri-resdex/update-cookies``

    If ``job_id`` is given and ``save_candidates=true``, candidates are scored
    against that job and shortlisted.  Otherwise returns a preview list.
    """
    from app.adapters.naukri_resdex import NaukriResdexAdapter

    cookies = (payload.cookies or "").strip() or settings.naukri_resdex_cookies
    if not cookies:
        raise HTTPException(
            status_code=422,
            detail=(
                "No Naukri Resdex cookies provided. "
                "Paste the cookie string from Chrome DevTools → Network → "
                "any resdex.naukri.com request → Request Headers → Cookie. "
                "Or set NAUKRI_RESDEX_COOKIES in your .env file."
            ),
        )

    adapter = NaukriResdexAdapter(cookies)
    if not adapter.company_id:
        raise HTTPException(
            status_code=422,
            detail=(
                "Cookie string does not contain UNPC (company ID). "
                "Make sure you copied the full cookie header from a resdex.naukri.com request."
            ),
        )

    logger.info(
        "Naukri Resdex search: keywords=%s location=%s exp=%s-%s limit=%d",
        payload.keywords, payload.location,
        payload.experience_min, payload.experience_max, payload.limit,
    )

    candidates = None
    via_browser = False
    _relay_sid = 0

    # Relay-FIRST: the Playwright relay drives the real Naukri search form. We DON'T
    # auto-unlock phone/email (skip_contacts=True) — that spends Naukri view quota.
    # Contacts load only when the user clicks "Get contact" on a row (per-row endpoint).
    try:
        result = await _queue_browser_search_and_wait(
            keywords=payload.keywords,
            location=payload.location,
            experience_min=payload.experience_min,
            experience_max=payload.experience_max,
            limit=payload.limit,
            active_in=[7, 15],     # merge last-7-day (freshest) + last-15-day candidates
            skip_contacts=True,
        )
        if result.get("error"):
            raise HTTPException(status_code=503, detail=f"Relay search failed: {result['error']}")
        raw_tuples = result.get("tuples") or []
        _relay_sid = result.get("sid") or 0   # needed for later per-row contact unlock
        candidates = [adapter._to_raw(t) for t in raw_tuples]
        # DO NOT surface phone/email here. Contacts are fetched ONLY on explicit click
        # (per-row "Get contact" -> /naukri-resdex/contact). We deliberately ignore any
        # _phone/_email that may ride along on a tuple (e.g. an already-viewed candidate
        # or a stale relay result) so search results NEVER auto-reveal contacts.
        for cand, t in zip(candidates, raw_tuples):
            cand.phone = None
            cand.whatsapp = None
            cand.email = None
            # Recency the relay tagged during the 7/15-day merge (7 = active in last 7
            # days, 15 = active in 8-15 days). Surfaced in the UI, no filter needed.
            cand.recency_days = t.get("_recency_days")
        via_browser = True
        _rc = sum(1 for c in candidates if getattr(c, "recency_days", None))
        logger.info("Relay returned %d candidates (contacts NOT surfaced; %d recency-tagged)",
                    len(candidates), _rc)
    except TimeoutError:
        # No relay serving — fall back to a direct Python search (contacts unavailable).
        logger.info("No relay serving; falling back to direct Python search (no contacts)")
        try:
            candidates = await adapter.search(
                keywords=payload.keywords,
                location=payload.location,
                experience_min=payload.experience_min,
                experience_max=payload.experience_max,
                limit=payload.limit,
            )
        except RuntimeError as exc:
            if "captcha" not in str(exc):
                raise
            raise HTTPException(
                status_code=503,
                detail=(
                    "⚠️ Naukri needs the relay. Start it (double-click relay_service.bat "
                    "or it auto-starts at login), keep resdex.naukri.com logged in, then retry."
                ),
            )

    if not candidates:
        return {
            "total": 0,
            "saved": 0,
            "candidates": [],
            "message": "No candidates found. Try broader keywords or a different location.",
        }

    if not payload.save_candidates:
        return {
            "total": len(candidates),
            "saved": 0,
            "preview": True,
            "via_browser": via_browser,
            "sid": _relay_sid or getattr(adapter, "_last_sid", 0),
            "candidates": [
                {
                    "name": c.name,
                    "current_role": c.current_role,
                    "current_employer": c.current_employer,
                    "experience_years": c.experience_years,
                    "location": c.location,
                    "skills": c.skills[:10],
                    "expected_salary": c.expected_salary,
                    "notice_period_days": c.notice_period_days,
                    "education": c.education,
                    "source_ref": c.source_ref,
                    "resume_url": c.resume_url,
                    "phone": c.phone or c.whatsapp or "",
                    "email": c.email or "",
                    "recency_days": getattr(c, "recency_days", None),
                }
                for c in candidates
            ],
        }

    from app.services.sourcing import ingest_raw_candidates
    job = await db.get(Job, payload.job_id) if payload.job_id else None

    entries = await ingest_raw_candidates(candidates, job=job, db=db)
    await db.commit()

    shortlisted = [e for e in entries if e.status.value == "SHORTLISTED"]
    review = [e for e in entries if e.status.value == "PENDING"]
    rejected = [e for e in entries if e.status.value == "REJECTED"]

    return {
        "total": len(candidates),
        "saved": len(entries),
        "shortlisted": len(shortlisted),
        "manual_review": len(review),
        "rejected": len(rejected),
        "message": (
            f"Saved {len(entries)} Naukri candidates. "
            f"{len(shortlisted)} shortlisted, {len(review)} pending review."
        ),
    }


# ── Browser-proxy queue endpoints (used by Chrome extension) ─────────────────

@router.get("/naukri-resdex/pending-search")
async def get_pending_search():
    """Relay/extension polls this every 2s. Returns the next pending search or null.
    Each poll updates the relay heartbeat used by /relay-status."""
    global _last_relay_poll
    import time as _t
    _last_relay_poll = _t.time()
    if not _pending_queue:
        return {"pending": None}
    return {"pending": _pending_queue[0]}


@router.get("/naukri-resdex/relay-status")
async def relay_status():
    """Is a Naukri relay (Playwright scout --relay) currently running?
    True if it polled pending-search within the last 10 seconds."""
    import time as _t
    ago = _t.time() - _last_relay_poll if _last_relay_poll else 1e9
    return {"alive": ago < 10, "seconds_ago": round(ago, 1) if _last_relay_poll else None}


class BrowserSearchResult(BaseModel):
    search_id: str
    tuples: list[dict] = []   # raw Naukri tuples from advSearch response
    total: int = 0
    sid: int = 0              # Naukri search session id — needed for later contact unlock
    via: str = ""             # "relay" = Playwright scout (authoritative, does recency merge)
    error: Optional[str] = None


@router.post("/naukri-resdex/search-done")
async def search_done(payload: BrowserSearchResult, _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Relay/extension calls this after it executes the search from the browser.

    The old Chrome extension ALSO polls /pending-search and posts here, but it does a
    plain search (no 7/15-day recency merge) and usually posts FIRST. When a Playwright
    relay is running (the authoritative source), we IGNORE non-relay posts so the tagged,
    recency-merged result wins instead of the extension's untagged one."""
    import time as _t
    relay_alive = _last_relay_poll and (_t.time() - _last_relay_poll < 12)
    if relay_alive and payload.via != "relay":
        logger.info("Ignoring non-relay search-done for id=%s (relay is authoritative)", payload.search_id)
        return {"ok": True, "ignored": "relay_authoritative"}

    # Remove from queue
    if _pending_queue and _pending_queue[0].get("id") == payload.search_id:
        _pending_queue.popleft()
    _search_results[payload.search_id] = {
        "tuples": payload.tuples,
        "total": payload.total,
        "sid": payload.sid,
        "error": payload.error,
    }
    logger.info(
        "Search relay done: id=%s tuples=%d total=%d via=%s",
        payload.search_id, len(payload.tuples), payload.total, payload.via or "?",
    )
    return {"ok": True}


# ── Browser-relay CONTACT queue (single-candidate unlock on explicit click) ────
# Same pattern as the search queue: the /contact endpoint queues a contact request,
# the relay (which has the live browser session) does the contactdetails fetch, and
# posts the result back. This is the only reliable path — direct Python get_contact
# returns INVALID_DEVICE.
_pending_contact: "deque" = deque(maxlen=50)
_contact_results: dict = {}


@router.get("/naukri-resdex/pending-contact")
async def get_pending_contact():
    """Relay polls this. Returns the next queued single-contact request or null."""
    global _last_relay_poll
    import time as _t
    _last_relay_poll = _t.time()
    if not _pending_contact:
        return {"pending": None}
    return {"pending": _pending_contact[0]}


class BrowserContactResult(BaseModel):
    contact_id: str
    phone: Optional[str] = None
    email: Optional[str] = None
    error: Optional[str] = None


@router.post("/naukri-resdex/contact-done")
async def contact_done(payload: BrowserContactResult, _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Relay posts a single-contact result here."""
    if _pending_contact and _pending_contact[0].get("id") == payload.contact_id:
        _pending_contact.popleft()
    _contact_results[payload.contact_id] = {
        "phone": payload.phone, "email": payload.email, "error": payload.error,
    }
    return {"ok": True}


async def _queue_contact_and_wait(key: str, sid: int, timeout: float = 60.0) -> dict:
    """Queue a single-contact unlock for the relay; wait up to `timeout`s for the result."""
    cid = _uuid.uuid4().hex[:12]
    _pending_contact.append({"id": cid, "key": key, "sid": sid or 0})
    logger.info("Queued relay contact id=%s key=%s... sid=%s", cid, key[:16], sid)
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.5)
        if cid in _contact_results:
            return _contact_results.pop(cid)
    try:
        _pending_contact.remove(next(x for x in _pending_contact if x.get("id") == cid))
    except (StopIteration, ValueError):
        pass
    raise TimeoutError("contact relay timed out — is the relay running?")


# ── Browser-relay RESUME queue (on-demand CV fetch on explicit click) ──────────
# Same relay pattern as contact-unlock. Fetching a Naukri resume/CV costs a real
# view credit, so it only ever runs when HR explicitly clicks "Get Resume" for a
# candidate — never automatically during search.
_pending_resume: "deque" = deque(maxlen=50)
_resume_results: dict = {}


@router.get("/naukri-resdex/pending-resume")
async def get_pending_resume():
    """Relay polls this. Returns the next queued resume-fetch request or null."""
    global _last_relay_poll
    import time as _t
    _last_relay_poll = _t.time()
    if not _pending_resume:
        return {"pending": None}
    return {"pending": _pending_resume[0]}


class BrowserResumeResult(BaseModel):
    resume_id: str
    resume_url: Optional[str] = None
    filename: Optional[str] = None
    content_type: Optional[str] = None
    file_base64: Optional[str] = None
    size_bytes: Optional[int] = None
    error: Optional[str] = None


@router.post("/naukri-resdex/resume-done")
async def resume_done(payload: BrowserResumeResult, _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Relay posts a resume-fetch result here."""
    if _pending_resume and _pending_resume[0].get("id") == payload.resume_id:
        _pending_resume.popleft()
    _resume_results[payload.resume_id] = {
        "resume_url": payload.resume_url,
        "filename": payload.filename,
        "content_type": payload.content_type,
        "file_base64": payload.file_base64,
        "size_bytes": payload.size_bytes,
        "error": payload.error,
    }
    return {"ok": True}


async def _queue_resume_and_wait(key: str, sid: int, timeout: float = 90.0) -> dict:
    """Queue a single resume-fetch for the relay; wait up to `timeout`s for the result."""
    rid = _uuid.uuid4().hex[:12]
    _pending_resume.append({"id": rid, "key": key, "sid": sid or 0})
    logger.info("Queued relay resume id=%s key=%s... sid=%s", rid, key[:16], sid)
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(0.5)
        if rid in _resume_results:
            return _resume_results.pop(rid)
    try:
        _pending_resume.remove(next(x for x in _pending_resume if x.get("id") == rid))
    except (StopIteration, ValueError):
        pass
    raise TimeoutError("resume relay timed out — is the relay running?")


_MAX_NAUKRI_RESUME_BYTES = 5 * 1024 * 1024
_RESUME_EXTS = {"pdf", "doc", "docx", "txt", "rtf"}


def _resume_ext_from_payload(
    file_bytes: bytes | None,
    filename: Optional[str],
    content_type: Optional[str],
    resume_url: Optional[str],
) -> str:
    """Best-effort file extension for Naukri CV downloads."""
    for value in (filename, unquote(urlparse(resume_url or "").path).rsplit("/", 1)[-1]):
        if value and "." in value:
            ext = value.rsplit(".", 1)[-1].strip().lower()
            if ext in _RESUME_EXTS:
                return ext
    if file_bytes:
        if file_bytes.startswith(b"%PDF"):
            return "pdf"
        if file_bytes.startswith(b"PK\x03\x04"):
            return "docx"
        if file_bytes[:4] == b"\xd0\xcf\x11\xe0":
            return "doc"
    ct = (content_type or "").lower()
    if "pdf" in ct:
        return "pdf"
    if "wordprocessingml" in ct:
        return "docx"
    if "msword" in ct:
        return "doc"
    if "text/" in ct or "html" in ct:
        return "txt"
    return "txt"


def _safe_resume_filename(
    *,
    candidate_id: int,
    file_bytes: bytes | None = None,
    filename: Optional[str] = None,
    content_type: Optional[str] = None,
    resume_url: Optional[str] = None,
) -> str:
    name = (filename or "").strip()
    if not name and resume_url:
        name = unquote(urlparse(resume_url).path).rsplit("/", 1)[-1].strip()
    safe = "".join(ch if ch.isalnum() or ch in "._- " else "_" for ch in name).strip(" ._")
    if not safe or "." not in safe:
        ext = _resume_ext_from_payload(file_bytes, safe, content_type, resume_url)
        safe = f"naukri_resume_{candidate_id}.{ext}"
    return safe[:180]


async def _ensure_naukri_resume_link_doc(
    db: AsyncSession,
    *,
    candidate,
    resume_url: str,
    filename: Optional[str] = None,
) -> Optional[int]:
    """Create a Resume Bank row for older relay responses that only return a URL."""
    if not resume_url:
        return None
    from datetime import datetime
    from app.models.resume_doc import ResumeDoc

    existing = (await db.execute(
        select(ResumeDoc)
        .where(ResumeDoc.candidate_id == candidate.id, ResumeDoc.file_path == resume_url)
        .order_by(ResumeDoc.received_at.desc())
    )).scalars().first()
    if existing:
        return existing.id

    doc = ResumeDoc(
        candidate_id=candidate.id,
        source="NAUKRI",
        filename=_safe_resume_filename(candidate_id=candidate.id, filename=filename, resume_url=resume_url),
        content_type=None,
        from_contact=candidate.email or candidate.phone or candidate.whatsapp,
        text=candidate.raw_profile or "",
        text_hash=None,
        size_bytes=0,
        received_at=datetime.utcnow(),
        file_path=resume_url,
    )
    db.add(doc)
    await db.flush()
    return doc.id


class ResumeFetchRequest(BaseModel):
    candidate_id: int
    sid: Optional[int] = 0


@router.post("/naukri-resdex/get-resume")
async def naukri_get_resume(
    payload: ResumeFetchRequest,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """On-demand: fetch ONE Naukri candidate's resume and store it on their record.

    Costs 1 Naukri CV view from quota — only invoked on an explicit HR click.
    Requires a running relay (the live browser session). The candidate must be a
    Naukri record whose source_ref is 'naukri:{uniqueId}:{key}'.
    """
    from app.models.candidate import Candidate

    cand = (await db.execute(
        select(Candidate).where(Candidate.id == payload.candidate_id)
    )).scalar_one_or_none()
    if not cand:
        raise HTTPException(status_code=404, detail="Candidate not found.")
    if cand.resume_url:
        resume_id = await _ensure_naukri_resume_link_doc(
            db, candidate=cand, resume_url=cand.resume_url
        )
        await db.commit()
        return {
            "ok": True,
            "resume_url": cand.resume_url,
            "resume_id": resume_id,
            "saved_to_resume_bank": bool(resume_id),
            "already_had": True,
        }

    ref = (cand.source_ref or "").strip()
    parts = ref.split(":")
    if not ref.lower().startswith("naukri:") or len(parts) < 3 or not parts[2]:
        raise HTTPException(
            status_code=422,
            detail=("This candidate isn't a Naukri-sourced profile with a usable key. "
                    "Re-run the Naukri search to refresh keys, then try again."),
        )
    candidate_key = parts[2]

    import time as _t
    relay_alive = _last_relay_poll and (_t.time() - _last_relay_poll < 12)
    if not relay_alive:
        raise HTTPException(
            status_code=503,
            detail=("The Naukri relay isn't running. Start it (relay_service.bat) and keep "
                    "resdex.naukri.com logged in, then click Get Resume again."),
        )

    from app.services.naukri_credit import log_credit_event
    from app.models.naukri_credit_event import CreditAction, CreditOutcome

    try:
        r = await _queue_resume_and_wait(candidate_key, payload.sid or 0)
    except TimeoutError as exc:
        await log_credit_event(db, source_ref=ref, action_type=CreditAction.RESUME_FETCH,
                               outcome=CreditOutcome.TIMEOUT, candidate_id=cand.id)
        raise HTTPException(status_code=504, detail=str(exc))
    if r.get("error"):
        await log_credit_event(db, source_ref=ref, action_type=CreditAction.RESUME_FETCH,
                               outcome=CreditOutcome.FAILED, candidate_id=cand.id,
                               detail=str(r["error"])[:400])
        raise HTTPException(status_code=502, detail=f"Naukri resume fetch failed: {r['error']}")

    resume_url = r.get("resume_url")
    file_bytes = None
    file_b64 = r.get("file_base64")
    if file_b64:
        try:
            file_bytes = base64.b64decode(file_b64, validate=True)
        except (binascii.Error, ValueError):
            file_bytes = None

    if file_bytes and len(file_bytes) <= _MAX_NAUKRI_RESUME_BYTES:
        from app.services.resume_bank import ingest_resume

        filename = _safe_resume_filename(
            candidate_id=cand.id,
            file_bytes=file_bytes,
            filename=r.get("filename"),
            content_type=r.get("content_type"),
            resume_url=resume_url,
        )
        ingest_result = await ingest_resume(
            file_bytes=file_bytes,
            filename=filename,
            source="NAUKRI",
            from_contact=cand.email or cand.phone or cand.whatsapp,
            candidate_id=cand.id,
            db=db,
        )
        if ingest_result.get("ok"):
            saved_url = ingest_result.get("file_path") or resume_url
            await log_credit_event(db, source_ref=ref, action_type=CreditAction.RESUME_FETCH,
                                   outcome=CreditOutcome.UNLOCKED, candidate_id=cand.id,
                                   detail="saved to Resume Bank")
            await db.commit()
            return {
                "ok": True,
                "resume_url": saved_url,
                "resume_id": ingest_result.get("resume_id"),
                "saved_to_resume_bank": True,
                "duplicate": bool(ingest_result.get("duplicate")),
            }
        logger.warning(
            "Naukri resume bytes could not be ingested for candidate %s: %s",
            cand.id, ingest_result.get("reason"),
        )

    if not resume_url:
        await log_credit_event(db, source_ref=ref, action_type=CreditAction.RESUME_FETCH,
                               outcome=CreditOutcome.NO_CONTACT, candidate_id=cand.id,
                               detail="no resume attached / quota exhausted")
        return {"ok": False, "resume_url": None,
                "detail": "No resume is attached to this candidate on Naukri (or the view quota is exhausted)."}

    # Persist onto the candidate and create a link-only Resume Bank row. This keeps
    # older relay versions useful until they are restarted with file-byte support.
    cand.resume_url = resume_url
    resume_id = await _ensure_naukri_resume_link_doc(
        db, candidate=cand, resume_url=resume_url, filename=r.get("filename")
    )
    await log_credit_event(db, source_ref=ref, action_type=CreditAction.RESUME_FETCH,
                           outcome=CreditOutcome.UNLOCKED, candidate_id=cand.id,
                           detail="saved URL to Resume Bank")
    await db.flush()
    await db.commit()
    return {
        "ok": True,
        "resume_url": resume_url,
        "resume_id": resume_id,
        "saved_to_resume_bank": bool(resume_id),
    }


@router.get("/naukri-resdex/search-result/{search_id}")
async def get_search_result(search_id: str):
    """UI polls this after queuing a browser search."""
    if search_id not in _search_results:
        return {"status": "pending"}
    return {"status": "done", "result": _search_results.pop(search_id)}


async def _queue_browser_search_and_wait(
    keywords: list[str],
    location,
    experience_min,
    experience_max,
    limit: int,
    timeout: float = 65.0,
    active_in: "int | list | None" = None,
    skip_contacts: bool = False,
) -> list[dict]:
    """Queue a search for the relay, wait up to `timeout` seconds for result.
    active_in=7 (or [7,15]) => narrow to last N days (a list merges windows, freshest
    first); skip_contacts=True => don't unlock phone/email."""
    import time as _t
    now = _t.time()
    # Prune abandoned pending searches (their waiter already timed out) so the relay
    # serves THIS fresh request promptly instead of churning through stale ones —
    # each serve takes ~30s, so a couple of stale items would push us past the timeout.
    while _pending_queue and (now - _pending_queue[0].get("queued_at", 0)) > 130:
        stale = _pending_queue.popleft()
        logger.info("Pruned stale pending search id=%s", stale.get("id"))
    # Cap the results cache so it can't grow unbounded across many searches.
    if len(_search_results) > 40:
        for old in list(_search_results.keys())[:-20]:
            _search_results.pop(old, None)

    sid = _uuid.uuid4().hex[:12]
    _pending_queue.append({
        "id": sid,
        "keywords": keywords,
        "location": location,
        "experience_min": experience_min,
        "experience_max": experience_max,
        "limit": limit,
        "active_in": active_in,
        "skip_contacts": skip_contacts,
        "queued_at": now,
    })
    logger.info("Queued browser-proxy search id=%s kw=%s active_in=%s skip_contacts=%s",
                sid, keywords, active_in, skip_contacts)

    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        await asyncio.sleep(1.0)
        if sid in _search_results:
            return _search_results.pop(sid)

    # Timed out — remove from queue
    try:
        _pending_queue.remove(next(x for x in _pending_queue if x.get("id") == sid))
    except (StopIteration, ValueError):
        pass
    raise TimeoutError(f"Browser search {sid} timed out after {timeout}s — is the extension active on a Naukri tab?")


class CookieUpdateRequest(BaseModel):
    cookies: str


@router.post("/naukri-resdex/update-cookies")
async def update_naukri_cookies(payload: CookieUpdateRequest, _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Update Naukri Resdex cookies in memory and persist to .naukri_cookies.txt."""
    from app.adapters.registry import reset_registry
    from app.adapters.naukri_resdex import _extract_account

    cookies = payload.cookies.strip()
    if not cookies:
        raise HTTPException(status_code=422, detail="Cookie string is empty")

    company_id, user_id, email = _extract_account(cookies)
    if not company_id:
        raise HTTPException(
            status_code=422,
            detail="Cookie string missing UNPC — copy the full Cookie header from a resdex.naukri.com request.",
        )

    settings.naukri_resdex_cookies = cookies
    reset_registry()

    # Persist to file so server restarts don't lose the session
    try:
        _COOKIE_FILE.write_text(cookies, encoding="utf-8")
    except Exception as e:
        logger.warning("Could not persist cookies to file: %s", e)

    logger.info(
        "Naukri Resdex cookies updated: company_id=%d user=%s email=%s",
        company_id, user_id, email,
    )
    return {
        "status": "updated",
        "company_id": company_id,
        "user_id": user_id,
        "email": email,
        # Confirm a cookie was saved by length only — never echo cookie content
        # (even a 60-char prefix can leak a live session token).
        "cookie_len": len(cookies),
    }


class ContactRequest(BaseModel):
    source_ref: str         # full source_ref: "naukri:{uniqueId}:{key}"
    sid: Optional[int] = None      # search session ID (improves API accuracy)
    cookies: Optional[str] = None


@router.post("/naukri-resdex/contact")
async def naukri_get_contact(payload: ContactRequest, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Fetch phone + email for one Naukri candidate. Costs 1 view from quota."""
    from app.adapters.naukri_resdex import NaukriResdexAdapter
    from app.services.naukri_credit import find_known_candidate, log_credit_event
    from app.models.naukri_credit_event import CreditAction, CreditOutcome

    # Idempotency: if we already hold this profile's contact, answer from the DB
    # and spend NOTHING. (The key part of source_ref rotates per search; matching
    # is on the stable uniqueId.)
    known = await find_known_candidate(db, payload.source_ref)
    if known:
        await log_credit_event(db, source_ref=payload.source_ref,
                               action_type=CreditAction.CONTACT_UNLOCK,
                               outcome=CreditOutcome.SKIPPED_KNOWN,
                               candidate_id=known.id,
                               detail="answered from existing candidate — no credit spent")
        return {"phone": known.phone or known.whatsapp, "email": known.email,
                "already_known": True, "candidate_id": known.id}

    cookies = (payload.cookies or "").strip() or settings.naukri_resdex_cookies
    if not cookies:
        raise HTTPException(status_code=422, detail="No cookies — update session first")

    adapter = NaukriResdexAdapter(cookies)
    if not adapter.company_id:
        raise HTTPException(status_code=422, detail="Cookie missing UNPC — session may be expired")

    # source_ref format: "naukri:{uniqueId}:{candidate_key}"
    ref = payload.source_ref.strip()
    parts = ref.split(":")
    if len(parts) < 3 or not parts[2]:
        raise HTTPException(
            status_code=422,
            detail="source_ref must be 'naukri:{uniqueId}:{key}' — re-run the search to get updated keys",
        )
    candidate_key = parts[2]
    sid = payload.sid or 0

    # Relay-FIRST: the browser relay has the live session; direct Python get_contact
    # returns INVALID_DEVICE. If a relay is running, route the single unlock through it.
    import time as _t
    relay_alive = _last_relay_poll and (_t.time() - _last_relay_poll < 12)
    if relay_alive:
        logger.info("Naukri get_contact via RELAY: key=%s... sid=%s", candidate_key[:16], sid)
        try:
            r = await _queue_contact_and_wait(candidate_key, sid)
            if r.get("error"):
                await log_credit_event(db, source_ref=ref, action_type=CreditAction.CONTACT_UNLOCK,
                                       outcome=CreditOutcome.FAILED, detail=str(r["error"])[:400])
                raise HTTPException(status_code=502, detail=f"Relay contact failed: {r['error']}")
            if not r.get("phone") and not r.get("email"):
                await log_credit_event(db, source_ref=ref, action_type=CreditAction.CONTACT_UNLOCK,
                                       outcome=CreditOutcome.NO_CONTACT)
                return {"phone": None, "email": None,
                        "detail": "No contact available for this candidate (or Naukri view quota exhausted)."}
            await log_credit_event(db, source_ref=ref, action_type=CreditAction.CONTACT_UNLOCK,
                                   outcome=CreditOutcome.UNLOCKED)
            return {"phone": r.get("phone"), "email": r.get("email")}
        except TimeoutError:
            await log_credit_event(db, source_ref=ref, action_type=CreditAction.CONTACT_UNLOCK,
                                   outcome=CreditOutcome.TIMEOUT, detail="relay timed out")
            logger.warning("Relay contact timed out; falling back to direct Python get_contact")

    # Fallback: direct Python (usually INVALID_DEVICE unless already unlocked)
    logger.info("Naukri get_contact (Python fallback): key=%s... sid=%s", candidate_key[:16], sid)
    result = await adapter.get_contact(candidate_key, sid=sid)
    await log_credit_event(
        db, source_ref=ref, action_type=CreditAction.CONTACT_UNLOCK,
        outcome=CreditOutcome.FAILED if "error" in result else CreditOutcome.UNLOCKED,
        detail=str(result.get("error") or "python fallback")[:400])

    if "error" in result:
        err = result["error"]
        if err == "session_expired":
            raise HTTPException(status_code=401, detail=result.get("detail", "session expired — start the relay"))
        if err == "quota_exhausted":
            raise HTTPException(status_code=402, detail=result["detail"])
        return result

    return result


@router.get("/naukri-resdex/credit-report")
async def naukri_credit_report(
    days: int = 30,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    """Read-only Naukri Credit Reconciliation summary.

    Reconciles audit events (naukri_credit_events, populated from 2026-07-15
    onward) against saved Naukri candidates. Changes nothing, spends nothing.
    """
    from datetime import datetime, timedelta
    from sqlalchemy import func as sfunc
    from app.models.naukri_credit_event import NaukriCreditEvent
    from app.models.candidate import Candidate

    since = datetime.utcnow() - timedelta(days=max(1, min(days, 365)))

    by_outcome = {
        f"{r[0]}:{r[1]}": r[2]
        for r in (await db.execute(
            select(NaukriCreditEvent.action_type, NaukriCreditEvent.outcome,
                   sfunc.count(NaukriCreditEvent.id))
            .where(NaukriCreditEvent.created_at >= since)
            .group_by(NaukriCreditEvent.action_type, NaukriCreditEvent.outcome)
        )).all()
    }
    repeats = [
        {"external_uid": r[0], "attempts": r[1]}
        for r in (await db.execute(
            select(NaukriCreditEvent.external_uid, sfunc.count(NaukriCreditEvent.id))
            .where(NaukriCreditEvent.created_at >= since,
                   NaukriCreditEvent.external_uid.isnot(None))
            .group_by(NaukriCreditEvent.external_uid)
            .having(sfunc.count(NaukriCreditEvent.id) > 1)
            .order_by(sfunc.count(NaukriCreditEvent.id).desc())
        )).all()
    ][:50]

    naukri_all = (await db.execute(
        select(sfunc.count(Candidate.id)).where(Candidate.source == "NAUKRI"))).scalar()
    naukri_contactable = (await db.execute(
        select(sfunc.count(Candidate.id)).where(
            Candidate.source == "NAUKRI",
            (Candidate.phone.isnot(None) & (Candidate.phone != ""))
            | (Candidate.whatsapp.isnot(None) & (Candidate.whatsapp != ""))
            | (Candidate.email.isnot(None) & (Candidate.email != ""))))).scalar()

    recent = [
        {"at": e.created_at.isoformat() if e.created_at else None,
         "action": e.action_type, "outcome": e.outcome,
         "external_uid": e.external_uid, "candidate_id": e.candidate_id,
         "job_id": e.job_id, "detail": e.detail}
        for e in (await db.execute(
            select(NaukriCreditEvent).where(NaukriCreditEvent.created_at >= since)
            .order_by(NaukriCreditEvent.created_at.desc()).limit(200)
        )).scalars().all()
    ]

    return {
        "since": since.isoformat(),
        "events_by_action_outcome": by_outcome,
        "credits_saved_by_idempotency": sum(
            v for k, v in by_outcome.items() if k.endswith(":SKIPPED_KNOWN")),
        "repeated_access_uids": repeats,
        "naukri_candidates_total": naukri_all,
        "naukri_candidates_contactable": naukri_contactable,
        "naukri_candidates_hidden_by_no_contact_filter": (naukri_all or 0) - (naukri_contactable or 0),
        "recent_events": recent,
        "note": ("Audit coverage starts 2026-07-15; earlier credit usage is not in this table. "
                 "Cross-check totals against the Naukri RMS usage report."),
    }


class CapturedCall(BaseModel):
    url: str
    method: str
    postData: Optional[str] = None
    requestHeaders: Optional[dict] = None
    status: Optional[int] = None
    responseBody: Optional[str] = None
    timestamp: Optional[str] = None
    source: Optional[str] = None       # "cdp", "fetch", "xhr", "webRequest"
    durationMs: Optional[int] = None

_captured_calls: list[dict] = []   # in-memory ring buffer, last 500 calls

# Header names whose VALUE carries the live Naukri session (Cookie) or any other
# credential. The captured-call buffer is a debug aid only — these values are never
# used server-side — so we keep the header NAME (useful) but drop the value, so a
# live session cookie can never sit in memory or be served to a dashboard viewer.
_SENSITIVE_HEADER_MARKERS = (
    "cookie", "authorization", "auth", "token", "secret",
    "session", "appid", "apikey", "api-key", "x-api-key", "csrf",
)


def _redact_headers(headers: Optional[dict]) -> Optional[dict]:
    if not headers:
        return headers
    return {
        k: ("[redacted]" if any(m in k.lower() for m in _SENSITIVE_HEADER_MARKERS) else v)
        for k, v in headers.items()
    }


@router.post("/naukri-resdex/captured-call")
async def receive_captured_call(payload: CapturedCall, _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Receive a captured API call from the Chrome extension (CDP / fetch hook / XHR hook)."""
    import json as _json
    call = payload.model_dump()
    # Strip credential-bearing header values BEFORE they enter the buffer.
    if call.get("requestHeaders"):
        call["requestHeaders"] = _redact_headers(call["requestHeaders"])
    _captured_calls.append(call)
    if len(_captured_calls) > 500:
        _captured_calls.pop(0)

    url_lower = payload.url.lower()
    is_contact = any(k in url_lower for k in ("contact", "phone", "email", "viewprofile"))
    is_advsearch = "advSearch" in payload.url or "advSrch" in payload.url
    if is_contact or is_advsearch:
        try:
            body_preview = _json.loads(payload.responseBody or "")
        except Exception:
            body_preview = (payload.responseBody or "")[:300]
        level = logger.warning if is_contact else logger.info
        hdrs_preview = ""
        if payload.requestHeaders:
            hdrs_preview = f" | req-headers: {list(payload.requestHeaders.keys())}"
        level(
            "%s [%s] %d %s%s | body: %s",
            "*** CONTACT ***" if is_contact else "advSearch",
            payload.method, payload.status or 0,
            payload.url[:120], hdrs_preview, str(body_preview)[:300],
        )
    return {"stored": True, "total": len(_captured_calls)}


@router.get("/naukri-resdex/captured-calls")
async def list_captured_calls(fmt: Optional[str] = None, _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Return captured API calls — ?fmt=html for a readable browser view.

    Role-gated to match the capture POST — the buffer can hold live Naukri request
    metadata, so a READ_ONLY session must not be able to read it."""
    from fastapi.responses import HTMLResponse

    if fmt != "html":
        return {"calls": _captured_calls, "total": len(_captured_calls)}

    # ── HTML viewer ───────────────────────────────────────────────────────────
    rows = []
    for c in reversed(_captured_calls[-200:]):
        url = c.get("url", "")
        method = c.get("method", "?")
        status = c.get("status") or "—"
        ts = (c.get("timestamp") or "")[:19]
        src = c.get("source") or "?"
        postData = (c.get("postData") or "")[:500]
        respBody = (c.get("responseBody") or "")[:800]
        is_contact = any(k in url.lower() for k in ("contact","phone","email","viewprofile"))
        row_style = "background:#fff7ed" if is_contact else ""
        rows.append(f"""
<tr style="{row_style}">
  <td><span class="badge {method}">{method}</span></td>
  <td style="word-break:break-all;font-size:11px"><a href="{url}" target="_blank">{url}</a></td>
  <td>{status}</td>
  <td>{src}</td>
  <td>{ts}</td>
</tr>
{"<tr style='background:#fff3cd'><td colspan=5><details><summary>📞 CONTACT CALL — click to expand</summary>"
  + f"<b>POST body:</b><pre>{postData}</pre><b>Response:</b><pre>{respBody}</pre></details></td></tr>"
  if is_contact else ""}
""")

    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<link rel="icon" type="image/png" href="/static/kg-logo.png">
<title>Kairos — Captured Naukri Calls ({len(_captured_calls)})</title>
<style>
  body{{font-family:-apple-system,sans-serif;font-size:12px;margin:0;background:#f9f9f9}}
  h2{{padding:14px 20px;background:#16a34a;color:#fff;margin:0;font-size:15px}}
  .sub{{background:#e8f5e9;padding:8px 20px;font-size:11px;color:#155724;border-bottom:1px solid #c3e6cb}}
  table{{width:100%;border-collapse:collapse;font-size:11px}}
  th{{background:#f0f0f0;padding:6px 8px;text-align:left;border-bottom:2px solid #ddd;position:sticky;top:0}}
  td{{padding:5px 8px;border-bottom:1px solid #eee;vertical-align:top;max-width:420px}}
  tr:hover{{background:#f5f5f5}}
  .badge{{padding:2px 6px;border-radius:3px;font-weight:700;font-size:10px}}
  .GET{{background:#dbeafe;color:#1d4ed8}}
  .POST{{background:#fce7f3;color:#be185d}}
  pre{{background:#f4f4f4;padding:6px;border-radius:4px;white-space:pre-wrap;word-break:break-all;margin:4px 0;font-size:10px}}
  .meta{{padding:8px 20px;color:#666;font-size:11px}}
  #filter{{padding:6px 20px;background:#fff;border-bottom:1px solid #e0e0e0}}
  #filter input{{padding:5px 10px;border:1px solid #ccc;border-radius:4px;width:300px}}
</style>
<script>
function filterRows(){{
  const q=(document.getElementById('q').value||'').toLowerCase();
  document.querySelectorAll('tbody tr').forEach(r=>{{
    r.style.display=r.textContent.toLowerCase().includes(q)?'':'none';
  }});
}}
</script>
</head><body>
<h2>🔍 Kairos Naukri Spy — Captured Calls</h2>
<div class="sub">Total: {len(_captured_calls)} calls captured &nbsp;|&nbsp;
  Orange rows = contact/phone/email endpoints &nbsp;|&nbsp;
  <a href="?fmt=html" style="color:#155724">↺ Refresh</a> &nbsp;|&nbsp;
  <a href="?" style="color:#155724">JSON</a>
</div>
<div id="filter"><input id="q" oninput="filterRows()" placeholder="Filter by URL, method, status…"></div>
<div style="overflow:auto;height:calc(100vh - 110px)">
<table>
<thead><tr><th>Method</th><th>URL</th><th>Status</th><th>Source</th><th>Time</th></tr></thead>
<tbody>{"".join(rows) if rows else "<tr><td colspan=5 style='padding:20px;color:#888;text-align:center'>No calls captured yet. Open Naukri Resdex and interact with it.</td></tr>"}</tbody>
</table></div></body></html>"""
    return HTMLResponse(html)


@router.get("/naukri-resdex/session")
async def naukri_session_debug():
    """Debug: show what session the server currently has (company_id, cookie presence)."""
    from app.adapters.naukri_resdex import NaukriResdexAdapter, _extract_account
    cookies = settings.naukri_resdex_cookies or ""
    company_id, user_id, email = _extract_account(cookies)
    return {
        "has_cookies": bool(cookies),
        "has_unpc": "UNPC=" in cookies,
        "company_id": company_id,
        "user_id": user_id,
        "email": email,
        "cookie_len": len(cookies),
        # Never echo cookie bytes — a live Resdex session token in a response
        # body is a credential leak, even behind login. Names only.
        "cookie_names": sorted({c.split("=", 1)[0].strip()
                                for c in cookies.split(";") if "=" in c})[:20],
    }


@router.get("/naukri-resdex/quota")
async def naukri_resdex_quota():
    """Check remaining view/email quota for the active Naukri Resdex session."""
    from app.adapters.naukri_resdex import NaukriResdexAdapter

    cookies = settings.naukri_resdex_cookies
    if not cookies:
        raise HTTPException(
            status_code=422,
            detail="NAUKRI_RESDEX_COOKIES not configured. Update cookies first.",
        )
    adapter = NaukriResdexAdapter(cookies)
    quota = await adapter.get_quota()
    if not quota:
        raise HTTPException(
            status_code=401,
            detail="Naukri session may be expired. Please update cookies.",
        )
    return quota


# ── Apify / generic job sourcing ──────────────────────────────────────────────
# MUST be last — /{job_id} catches everything above if declared first

@router.post("/{job_id}")
async def run_sourcing(job_id: int, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Trigger Apify sourcing for a job — searches LinkedIn + Naukri, scores and stores candidates."""
    if not settings.apify_api_token:
        raise HTTPException(
            status_code=503,
            detail=(
                "APIFY_API_TOKEN not configured. "
                "Get your token from apify.com/account/integrations, then:\n"
                "  vercel env add APIFY_API_TOKEN production\n"
                "Also ensure USE_MOCK_ADAPTERS=false is set."
            ),
        )

    result = await db.execute(select(Job).where(Job.id == job_id))
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    logger.info("Starting Apify sourcing for job %d (%s)", job_id, job.title)

    from app.adapters.registry import reset_registry
    reset_registry()

    entries = await source_candidates_for_job(job, db)
    await db.commit()

    shortlisted = [e for e in entries if e.status.value == "SHORTLISTED"]
    review = [e for e in entries if e.status.value == "PENDING"]
    rejected = [e for e in entries if e.status.value == "REJECTED"]

    location_label = f" in {job.location}" if job.location else ""
    return {
        "job_id": job_id,
        "job_title": job.title,
        "job_location": job.location,
        "total_sourced": len(entries),
        "shortlisted": len(shortlisted),
        "manual_review": len(review),
        "rejected": len(rejected),
        "message": (
            f"Sourced {len(entries)} candidates via LinkedIn{location_label}. "
            f"{len(shortlisted)} auto-shortlisted, {len(review)} need manual review."
        ),
    }
