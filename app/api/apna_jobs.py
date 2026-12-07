"""Apna posted-jobs endpoint — the 'All Jobs' feed from the Apna employer dashboard.

GET /api/v1/apna/posted-jobs
  - Lists every job we've POSTED on Apna (title, status, applicants, DB matches),
    mirroring employer.apna.co → Jobs.

Read-only. Uses the same server-side Apna token + org id as live candidate search
(saved on the Import page). No Apna credits are spent — this is a plain GET.
"""
import datetime
import json
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, get_current_user, require_role
from app.security import SessionUser
from app.utils.logging import get_logger

logger = get_logger(__name__)
router = APIRouter(prefix="/apna", tags=["apna"])

# Last-known snapshot of the posted-jobs feed. Written on every successful live
# fetch; served (flagged stale) when the token is missing/expired so the
# dashboard still shows the real jobs instead of an empty page.
_CACHE_PATH = Path(__file__).resolve().parents[2] / "apna_jobs_cache.json"
# Per-job applicants snapshot: {job_id: {synced_at, total, applicants:[...]}}.
_APPLICANTS_CACHE_PATH = Path(__file__).resolve().parents[2] / "apna_applicants_cache.json"


def _read_cache() -> dict | None:
    try:
        if _CACHE_PATH.exists():
            return json.loads(_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Could not read Apna jobs cache: %s", exc)
    return None


def _write_cache(summary: dict, jobs: list) -> str:
    synced_at = datetime.datetime.utcnow().isoformat() + "Z"
    try:
        _CACHE_PATH.write_text(
            json.dumps({"synced_at": synced_at, "summary": summary, "jobs": jobs},
                       ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.warning("Could not write Apna jobs cache: %s", exc)
    return synced_at


def _stale_response(reason: str, message: str) -> dict:
    """When live fetch isn't possible, serve the cached snapshot if we have one."""
    cached = _read_cache()
    if cached and cached.get("jobs"):
        return {
            "ok": True, "stale": True, "reason": reason,
            "synced_at": cached.get("synced_at"),
            "message": message,
            "summary": cached.get("summary", {}),
            "jobs": cached.get("jobs", []),
        }
    return {"ok": False, "reason": reason, "message": message, "summary": {}, "jobs": []}


@router.get("/posted-jobs", summary="List jobs we posted on Apna (All Jobs feed)")
async def posted_jobs(
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    """Return the Apna employer 'All Jobs' list: summary counts + normalized cards.

    Response: {ok, summary:{total,active,under_review,expired,payment_pending,...},
               jobs:[{title,status_label,location,posted_on,recruiter,
                      applied_count,matched_count,...}]}

    Never raises on a missing/expired token — returns {ok:false, reason} so the UI
    can show a friendly 'reconnect Apna' message instead of a 500.
    """
    from app.services.app_settings import get_setting
    from app.adapters.apna import ApnaAdapter, token_is_expired, expired_token_message

    try:
        token = await get_setting(db, "apna_token")
        org_id = await get_setting(db, "apna_org_id") or "2012727"
    except Exception as exc:
        logger.warning("Could not read Apna token for posted-jobs: %s", exc)
        return {"ok": False, "reason": "token_read_error", "message": str(exc),
                "summary": {}, "jobs": []}

    if not token:
        return _stale_response("no_token",
            "No live Apna login yet — showing the last synced jobs. "
            "Click Connect Apna for live data.")

    if token_is_expired(token):
        return _stale_response("expired_token", expired_token_message(token))

    adapter = ApnaAdapter(token=token, org_id=org_id)
    try:
        data = await adapter.list_all_jobs()
    except Exception as exc:
        logger.error("Apna posted-jobs fetch failed: %s", exc)
        # 401/403 from Apna almost always means the token went stale mid-flight.
        msg = str(exc)
        reason = "expired_token" if ("401" in msg or "403" in msg) else "fetch_error"
        message = (expired_token_message(token) if reason == "expired_token"
                   else f"Could not load live Apna jobs ({msg}) — showing last synced.")
        return _stale_response(reason, message)

    # Live fetch succeeded — refresh the cache so it can be served when the token
    # later expires.
    synced_at = _write_cache(data["summary"], data["jobs"])
    return {"ok": True, "stale": False, "synced_at": synced_at,
            "summary": data["summary"], "jobs": data["jobs"]}


def _read_applicants_cache(job_id: str) -> dict | None:
    try:
        if _APPLICANTS_CACHE_PATH.exists():
            allc = json.loads(_APPLICANTS_CACHE_PATH.read_text(encoding="utf-8"))
            return allc.get(str(job_id))
    except Exception as exc:
        logger.warning("Could not read applicants cache: %s", exc)
    return None


def _write_applicants_cache(job_id: str, total: int, applicants: list) -> str:
    synced_at = datetime.datetime.utcnow().isoformat() + "Z"
    try:
        allc = {}
        if _APPLICANTS_CACHE_PATH.exists():
            allc = json.loads(_APPLICANTS_CACHE_PATH.read_text(encoding="utf-8"))
        allc[str(job_id)] = {"synced_at": synced_at, "total": total, "applicants": applicants}
        _APPLICANTS_CACHE_PATH.write_text(json.dumps(allc, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        logger.warning("Could not write applicants cache: %s", exc)
    return synced_at


def _job_title(job_id: str) -> str | None:
    """Look up the job's title from the posted-jobs cache (for the detail header)."""
    cached = _read_cache()
    if cached:
        for j in cached.get("jobs", []):
            if str(j.get("id")) == str(job_id):
                return j.get("title")
    return None


@router.get("/jobs/{job_id}/applicants", summary="Applicants who applied to an Apna job")
async def job_applicants(
    job_id: str,
    page: int = 1,
    tab: str = "allCandidates",
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    """Return the people who applied to one Apna job (the 'applied' tab).

    Live when the token is valid; otherwise serves the last cached snapshot so the
    detail page still shows the real applicants."""
    from app.services.app_settings import get_setting
    from app.adapters.apna import ApnaAdapter, token_is_expired

    title = _job_title(job_id)

    def stale(reason, message):
        c = _read_applicants_cache(job_id)
        if c and c.get("applicants") is not None:
            return {"ok": True, "stale": True, "reason": reason, "job_id": job_id,
                    "job_title": title, "synced_at": c.get("synced_at"),
                    "total": c.get("total", len(c.get("applicants", []))),
                    "applicants": c.get("applicants", []), "message": message}
        return {"ok": False, "reason": reason, "message": message, "job_id": job_id,
                "job_title": title, "total": 0, "applicants": []}

    try:
        token = await get_setting(db, "apna_token")
        org_id = await get_setting(db, "apna_org_id") or "2012727"
    except Exception as exc:
        return stale("token_read_error", str(exc))

    if not token or token_is_expired(token):
        return stale("expired_token",
                     "Showing last synced applicants — Connect Apna for live data.")

    adapter = ApnaAdapter(token=token, org_id=org_id)
    try:
        data = await adapter.list_all_applications(job_id, tab=tab)
    except Exception as exc:
        logger.error("Apna applicants fetch failed for job %s: %s", job_id, exc)
        return stale("fetch_error", f"Could not load live applicants ({exc}) — showing last synced.")

    synced_at = _write_applicants_cache(job_id, data["total"], data["applicants"])
    return {"ok": True, "stale": False, "job_id": job_id, "job_title": title,
            "synced_at": synced_at, "total": data["total"], "applicants": data["applicants"]}


def _update_cached_phone(job_id: str, application_id: str, phone: str) -> None:
    """Persist a revealed phone into the applicants cache so it survives refreshes."""
    try:
        if not _APPLICANTS_CACHE_PATH.exists():
            return
        allc = json.loads(_APPLICANTS_CACHE_PATH.read_text(encoding="utf-8"))
        entry = allc.get(str(job_id))
        if not entry:
            return
        for a in entry.get("applicants", []):
            if str(a.get("application_id")) == str(application_id):
                a["phone"] = phone
                a["connection_status"] = "connected"
                a["number_shared"] = "shared"
                break
        _APPLICANTS_CACHE_PATH.write_text(json.dumps(allc, ensure_ascii=False), encoding="utf-8")
    except Exception as exc:
        logger.warning("Could not cache revealed phone: %s", exc)


@router.post("/jobs/{job_id}/applicants/{application_id}/reveal",
             summary="View an applicant's phone number (marks them connected)")
async def reveal_applicant_number(
    job_id: str,
    application_id: str,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role(
        "ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Reveal one applicant's phone via Apna's connect action. Needs a live token."""
    from app.services.app_settings import get_setting
    from app.adapters.apna import ApnaAdapter, token_is_expired, expired_token_message

    token = await get_setting(db, "apna_token")
    org_id = await get_setting(db, "apna_org_id") or "2012727"
    if not token or token_is_expired(token):
        return {"ok": False, "reason": "expired_token", "message": expired_token_message(token or "")}

    adapter = ApnaAdapter(token=token, org_id=org_id)
    try:
        res = await adapter.reveal_number(application_id)
    except Exception as exc:
        logger.error("Apna reveal_number failed (job %s, app %s): %s", job_id, application_id, exc)
        return {"ok": False, "reason": "reveal_failed", "message": f"Could not get number: {exc}"}

    phone = res.get("phone")
    if phone:
        _update_cached_phone(job_id, application_id, phone)
    return {"ok": bool(phone), "application_id": application_id, "phone": phone,
            "connection_status": res.get("connection_status"),
            "message": None if phone else "Apna did not return a number for this applicant."}


def _applicant_to_raw(a: dict):
    """Convert a cached Apna applicant card into a RawCandidate for the pipeline."""
    from app.adapters.base import RawCandidate
    from app.adapters.apna import _apna_experience
    from app.adapters.naukri import _parse_salary, _parse_notice
    from app.models.candidate import CandidateSource

    phone = a.get("phone")
    return RawCandidate(
        name=a.get("name") or "Unknown",
        source=CandidateSource.APNA,
        phone=phone,
        whatsapp=phone,
        email=a.get("email"),
        skills=[],  # Apna applicant feed has no skills list; role/exp drive scoring
        experience_years=_apna_experience(a.get("experience") or ""),
        current_salary=_parse_salary(a.get("salary") or ""),
        expected_salary=_parse_salary(a.get("salary") or ""),
        location=a.get("location"),
        notice_period_days=_parse_notice(a.get("notice_period") or ""),
        education=a.get("education"),
        current_role=a.get("role"),
        current_employer=a.get("company"),
        resume_url=a.get("resume_url"),
        source_ref=f"apna_applicant:{a.get('id')}" if a.get("id") else None,
    )


class ApnaImportRequest(BaseModel):
    target_job_id: int
    application_ids: Optional[list[str]] = None   # None → all revealed applicants
    auto_outreach: bool = False


@router.post("/jobs/{apna_job_id}/import", summary="Import revealed applicants into a pipeline job")
async def import_applicants(
    apna_job_id: str,
    payload: ApnaImportRequest,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role(
        "ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Add applicants whose numbers we've revealed to a Kairos job's pipeline.

    Only revealed (has-phone) applicants can be imported — the pipeline needs a
    reachable contact. Reuses the standard import path (score → shortlist →
    optional outreach). Reads the applicants snapshot cached on this job."""
    cache = _read_applicants_cache(apna_job_id)
    if not cache or not cache.get("applicants"):
        return {"ok": False, "reason": "no_applicants",
                "message": "No applicants loaded for this job yet — open it once, then import."}

    wanted = set(str(x) for x in payload.application_ids) if payload.application_ids else None
    picked, no_number = [], 0
    for a in cache["applicants"]:
        if wanted is not None and str(a.get("application_id")) not in wanted:
            continue
        if not a.get("phone"):
            no_number += 1
            continue
        picked.append(a)

    if not picked:
        return {"ok": False, "reason": "no_revealed",
                "message": "No revealed numbers to import. Click Get Number first, then import.",
                "skipped_no_number": no_number}

    raws = [_applicant_to_raw(a) for a in picked]
    from app.api.import_csv import _run_import_pipeline
    result = await _run_import_pipeline(
        raws, payload.target_job_id, payload.auto_outreach, db, allow_when_disabled=True)

    return {"ok": True, "requested": len(picked), "skipped_no_number": no_number,
            "result": result.model_dump() if hasattr(result, "model_dump") else result}


@router.get("/session-status", summary="Is the Apna login connected / fresh?")
async def session_status(
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    """Report whether a usable Apna token is saved, when it expires, and whether a
    login/refresh is currently running — so the UI can drive the Connect flow."""
    import datetime
    from app.services.app_settings import get_setting
    from app.adapters.apna import token_is_expired, token_expiry
    from app.services.apna_session import is_busy

    token = await get_setting(db, "apna_token")
    exp_ts = token_expiry(token) if token else None
    expired = bool(token) and token_is_expired(token)
    return {
        "connected": bool(token) and not expired,
        "has_token": bool(token),
        "expired": expired,
        "expires_at": (datetime.datetime.utcfromtimestamp(exp_ts).isoformat() + "Z") if exp_ts else None,
        "busy": is_busy(),
    }


@router.post("/connect", summary="Open a one-time Apna login window (server-side)")
async def connect(_user: SessionUser = Depends(require_role(
        "ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Launch a visible Apna login window on the server machine. Returns at once;
    after the OTP login the token is saved automatically and stays auto-refreshed."""
    from app.services.apna_session import start_login
    return await start_login()


@router.post("/refresh", summary="Silently refresh the Apna token now")
async def refresh(_user: SessionUser = Depends(require_role(
        "ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Renew the token from the already-logged-in profile without any window.
    Used by the 'Refresh token' button and the 12-hourly scheduler job."""
    from app.services.apna_session import refresh_headless
    return await refresh_headless()
