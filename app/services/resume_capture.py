"""Best-effort automatic resume capture when a candidate is approached."""
from __future__ import annotations

import base64
import binascii
import ipaddress
from datetime import datetime
from typing import Optional
from urllib.parse import unquote, urlparse

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.candidate import Candidate
from app.models.resume_doc import ResumeDoc
from app.services.resume_bank import ingest_resume
from app.utils.logging import get_logger

logger = get_logger(__name__)

_MAX_RESUME_BYTES = 5 * 1024 * 1024
_RESUME_EXTS = {"pdf", "doc", "docx", "txt", "rtf"}


def _source_value(candidate: Candidate) -> str:
    source = getattr(candidate, "source", None)
    return (getattr(source, "value", source) or "").upper()


def _safe_filename(
    *,
    candidate_id: int,
    filename: Optional[str] = None,
    url: Optional[str] = None,
    content_type: Optional[str] = None,
    file_bytes: Optional[bytes] = None,
) -> str:
    name = (filename or "").strip()
    if not name and url:
        name = unquote(urlparse(url).path).rsplit("/", 1)[-1].strip()
    safe = "".join(ch if ch.isalnum() or ch in "._- " else "_" for ch in name).strip(" ._")
    if safe and "." in safe:
        return safe[:180]
    ext = _guess_ext(file_bytes=file_bytes, content_type=content_type, filename=safe, url=url)
    return f"resume_{candidate_id}.{ext}"


def _guess_ext(
    *,
    file_bytes: Optional[bytes],
    content_type: Optional[str],
    filename: Optional[str],
    url: Optional[str],
) -> str:
    for value in (filename, unquote(urlparse(url or "").path).rsplit("/", 1)[-1]):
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


def _remote_http_url(url: Optional[str]) -> bool:
    parsed = urlparse(url or "")
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    host = (parsed.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            return False
    except ValueError:
        pass
    return True


async def _existing_resume_doc(
    db: AsyncSession, candidate_id: int, resume_url: Optional[str] = None
) -> tuple[Optional[ResumeDoc], Optional[ResumeDoc]]:
    rows = (await db.execute(
        select(ResumeDoc)
        .where(ResumeDoc.candidate_id == candidate_id)
        .order_by(ResumeDoc.received_at.desc())
    )).scalars().all()
    stored = next(
        (d for d in rows if d.file_path and d.file_path.startswith("/static/resumes/")),
        None,
    )
    matching_link = next((d for d in rows if resume_url and d.file_path == resume_url), None)
    return stored, matching_link


async def _create_link_doc(
    db: AsyncSession,
    *,
    candidate: Candidate,
    resume_url: str,
    filename: Optional[str] = None,
) -> ResumeDoc:
    source = _source_value(candidate) or "PORTAL"
    doc = ResumeDoc(
        candidate_id=candidate.id,
        source=source,
        filename=_safe_filename(candidate_id=candidate.id, filename=filename, url=resume_url),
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
    return doc


async def _download_resume_url(url: str) -> dict:
    if not _remote_http_url(url):
        return {"ok": False, "reason": "unsupported_url"}
    try:
        import httpx

        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            resp = await client.get(
                url,
                headers={
                    "User-Agent": "Kairos Resume Bank/1.0",
                    "Accept": "application/pdf,application/msword,application/vnd.openxmlformats-officedocument.wordprocessingml.document,text/plain,*/*",
                },
            )
            if resp.status_code < 200 or resp.status_code >= 300:
                return {"ok": False, "reason": f"http_{resp.status_code}"}
            content = resp.content or b""
            if not content:
                return {"ok": False, "reason": "empty_file"}
            if len(content) > _MAX_RESUME_BYTES:
                return {"ok": False, "reason": f"too_large_{len(content)}"}
            ct = resp.headers.get("content-type", "")
            if "text/html" in ct.lower() and b"<html" in content[:500].lower():
                return {"ok": False, "reason": "html_response"}
            return {
                "ok": True,
                "file_bytes": content,
                "content_type": ct,
                "filename": _filename_from_response(url, dict(resp.headers)),
            }
    except Exception as exc:
        return {"ok": False, "reason": f"download_error: {str(exc)[:120]}"}


def _filename_from_response(url: str, headers: dict) -> str:
    cd = headers.get("content-disposition", "")
    if "filename=" in cd:
        part = cd.rsplit("filename=", 1)[-1].split(";", 1)[0].strip().strip('"')
        if part:
            return unquote(part)
    return unquote(urlparse(url).path).rsplit("/", 1)[-1]


async def _save_file_payload(
    db: AsyncSession,
    *,
    candidate: Candidate,
    file_bytes: bytes,
    filename: Optional[str],
    content_type: Optional[str],
    resume_url: Optional[str],
) -> dict:
    if not file_bytes or len(file_bytes) > _MAX_RESUME_BYTES:
        return {"ok": False, "reason": "invalid_file_size"}
    result = await ingest_resume(
        file_bytes=file_bytes,
        filename=_safe_filename(
            candidate_id=candidate.id,
            filename=filename,
            url=resume_url,
            content_type=content_type,
            file_bytes=file_bytes,
        ),
        source=_source_value(candidate) or "PORTAL",
        from_contact=candidate.email or candidate.phone or candidate.whatsapp,
        candidate_id=candidate.id,
        db=db,
    )
    if result.get("ok"):
        return {
            "ok": True,
            "resume_id": result.get("resume_id"),
            "resume_url": result.get("file_path") or resume_url,
            "duplicate": bool(result.get("duplicate")),
        }
    return {"ok": False, "reason": result.get("reason") or "ingest_failed"}


async def _capture_from_resume_url(db: AsyncSession, candidate: Candidate) -> dict:
    resume_url = (candidate.resume_url or "").strip()
    if not resume_url:
        return {"ok": False, "reason": "no_resume_url"}

    stored, link = await _existing_resume_doc(db, candidate.id, resume_url)
    if stored:
        return {"ok": True, "resume_id": stored.id, "already_had": True}

    if resume_url.startswith("/static/resumes/"):
        doc = link or await _create_link_doc(db, candidate=candidate, resume_url=resume_url)
        return {"ok": True, "resume_id": doc.id, "already_had": bool(link)}

    dl = await _download_resume_url(resume_url)
    if dl.get("ok"):
        saved = await _save_file_payload(
            db,
            candidate=candidate,
            file_bytes=dl["file_bytes"],
            filename=dl.get("filename"),
            content_type=dl.get("content_type"),
            resume_url=resume_url,
        )
        if saved.get("ok"):
            return saved

    doc = link or await _create_link_doc(db, candidate=candidate, resume_url=resume_url)
    return {
        "ok": bool(doc),
        "resume_id": doc.id if doc else None,
        "link_only": True,
        "reason": dl.get("reason"),
    }


async def _capture_naukri_via_relay(db: AsyncSession, candidate: Candidate) -> dict:
    ref = (candidate.source_ref or "").strip()
    parts = ref.split(":")
    if len(parts) < 3 or parts[0].lower() != "naukri" or not parts[2]:
        return {"ok": False, "reason": "missing_naukri_key"}

    try:
        import time as _time
        import app.api.sourcing as sourcing_api

        relay_alive = sourcing_api._last_relay_poll and (_time.time() - sourcing_api._last_relay_poll < 12)
        if not relay_alive:
            return {"ok": False, "reason": "naukri_relay_not_running"}

        result = await sourcing_api._queue_resume_and_wait(parts[2], 0, timeout=30.0)
    except Exception as exc:
        await _log_naukri_resume_event(
            db, candidate=candidate, source_ref=ref, outcome="TIMEOUT", detail=str(exc)[:400]
        )
        return {"ok": False, "reason": str(exc)[:120]}

    if result.get("error"):
        await _log_naukri_resume_event(
            db, candidate=candidate, source_ref=ref, outcome="FAILED", detail=str(result["error"])[:400]
        )
        return {"ok": False, "reason": str(result["error"])[:120]}

    file_bytes = None
    if result.get("file_base64"):
        try:
            file_bytes = base64.b64decode(result["file_base64"], validate=True)
        except (binascii.Error, ValueError):
            file_bytes = None

    resume_url = result.get("resume_url")
    if file_bytes:
        saved = await _save_file_payload(
            db,
            candidate=candidate,
            file_bytes=file_bytes,
            filename=result.get("filename"),
            content_type=result.get("content_type"),
            resume_url=resume_url,
        )
        if saved.get("ok"):
            await _log_naukri_resume_event(
                db, candidate=candidate, source_ref=ref, outcome="UNLOCKED",
                detail="auto-saved to Resume Bank during approach",
            )
            return saved

    if resume_url:
        candidate.resume_url = resume_url
        saved = await _capture_from_resume_url(db, candidate)
        await _log_naukri_resume_event(
            db, candidate=candidate, source_ref=ref, outcome="UNLOCKED",
            detail="auto-saved URL to Resume Bank during approach",
        )
        return saved

    await _log_naukri_resume_event(
        db, candidate=candidate, source_ref=ref, outcome="NO_CONTACT",
        detail="no resume attached / quota exhausted",
    )
    return {"ok": False, "reason": "no_resume"}


async def _capture_apna_via_unlock(db: AsyncSession, candidate: Candidate) -> dict:
    ref = (candidate.source_ref or "").strip()
    parts = ref.split(":")
    if len(parts) < 2 or parts[0].lower() != "apna" or not parts[1]:
        return {"ok": False, "reason": "missing_apna_id"}
    try:
        from app.adapters.apna import ApnaAdapter, extract_unlocked_contact, token_is_expired
        from app.services.app_settings import get_setting

        token = await get_setting(db, "apna_token")
        if not token or token_is_expired(token):
            return {"ok": False, "reason": "apna_token_missing_or_expired"}
        org_id = await get_setting(db, "apna_org_id")
        adapter = ApnaAdapter(token=token, org_id=org_id) if org_id else ApnaAdapter(token=token)
        contact = extract_unlocked_contact(await adapter.unlock_candidate(parts[1]))
        resume_url = contact.get("resume_link")
        if not resume_url:
            return {"ok": False, "reason": "apna_no_resume_link"}
        candidate.resume_url = resume_url
        return await _capture_from_resume_url(db, candidate)
    except Exception as exc:
        logger.info("Apna resume capture skipped for candidate %s: %s", candidate.id, exc)
        return {"ok": False, "reason": str(exc)[:120]}


async def _log_naukri_resume_event(
    db: AsyncSession,
    *,
    candidate: Candidate,
    source_ref: str,
    outcome: str,
    detail: Optional[str] = None,
) -> None:
    try:
        from app.models.naukri_credit_event import CreditAction
        from app.services.naukri_credit import log_credit_event

        await log_credit_event(
            db,
            source_ref=source_ref,
            action_type=CreditAction.RESUME_FETCH,
            outcome=outcome,
            candidate_id=candidate.id,
            detail=detail,
        )
    except Exception as exc:
        logger.warning("Naukri resume credit log failed: %s", exc)


async def capture_candidate_resume_for_bank(
    db: AsyncSession,
    candidate: Candidate,
    *,
    reason: str = "APPROACH",
) -> dict:
    """Try to save this candidate's source resume into Resume Bank.

    Never raises. Returns a small diagnostic dict for logging/counters.
    """
    try:
        stored, _link = await _existing_resume_doc(db, candidate.id, candidate.resume_url)
        if stored:
            return {"ok": True, "resume_id": stored.id, "already_had": True}

        if candidate.resume_url:
            result = await _capture_from_resume_url(db, candidate)
        elif _source_value(candidate) == "NAUKRI":
            result = await _capture_naukri_via_relay(db, candidate)
        elif _source_value(candidate) == "APNA":
            result = await _capture_apna_via_unlock(db, candidate)
        else:
            result = {"ok": False, "reason": "source_has_no_resume_fetch"}

        logger.info(
            "Resume capture after %s candidate=%s source=%s result=%s",
            reason, candidate.id, _source_value(candidate), result,
        )
        return result
    except Exception as exc:
        logger.warning("Resume capture failed for candidate %s: %s", candidate.id, exc)
        return {"ok": False, "reason": str(exc)[:120]}
