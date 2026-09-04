"""CSV / batch import endpoint — feed Naukri & WorkIndia downloads into the pipeline.

POST /api/v1/import/csv
  - Upload a CSV file from Naukri or WorkIndia employer dashboard
  - System parses, deduplicates, scores, shortlists, and queues outreach automatically

POST /api/v1/import/batch
  - Submit a JSON array of candidate objects (for manual / scripted entry)

Both endpoints return a per-candidate summary: scored, shortlisted, outreach queued.
"""
import hmac
import json
from pathlib import Path
import re
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.base import RawCandidate
from app.adapters.naukri import NaukriCSVAdapter
from app.adapters.workindia import WorkIndiaCSVAdapter
from app.adapters.apna import ApnaCSVAdapter
from app.api.deps import get_db, get_current_user, require_role
from app.security import SessionUser
from app.config import get_settings
from app.models.candidate import CandidateSource
from app.models.outreach import OutreachChannel, OutreachType
from app.models.shortlist import ShortlistStatus
from app.services.outreach import send_outreach
from app.services.sourcing import _score_and_shortlist, _upsert_candidate
from app.utils.logging import get_logger

logger = get_logger(__name__)
settings = get_settings()
router = APIRouter(prefix="/import", tags=["import"])

_NAUKRI_ADAPTER = NaukriCSVAdapter()
_WORKINDIA_ADAPTER = WorkIndiaCSVAdapter()
_APNA_ADAPTER = ApnaCSVAdapter()


def _xlsx_to_csv(content: bytes) -> str:
    """Convert an uploaded Excel (.xlsx) file into CSV text so the existing
    CSV adapters can parse it. Reads the first/active sheet.

    Some exporters (e.g. Apna) write a wrong/missing sheet 'dimension', which
    makes openpyxl's fast read-only mode stop after one row. So we read in
    read-only mode first and, if that yields no data rows, fall back to the
    full (non-read-only) reader which scans every row regardless of dimension.
    """
    import csv as _csv
    import io as _io
    from openpyxl import load_workbook

    def _read(read_only: bool) -> list[list[str]]:
        wb = load_workbook(_io.BytesIO(content), read_only=read_only, data_only=True)
        ws = wb.active
        rows = [["" if c is None else str(c) for c in row]
                for row in ws.iter_rows(values_only=True)]
        wb.close()
        return rows

    rows = _read(True)
    if len(rows) < 2:                 # truncated by a bad dimension tag → full read
        rows = _read(False)

    out = _io.StringIO()
    writer = _csv.writer(out)
    for row in rows:
        writer.writerow(row)
    return out.getvalue()


class BatchCandidate(BaseModel):
    name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    skills: list[str] = []
    experience_years: Optional[float] = None
    current_salary: Optional[float] = None
    expected_salary: Optional[float] = None
    location: Optional[str] = None
    notice_period_days: Optional[int] = None
    current_employer: Optional[str] = None
    current_role: Optional[str] = None
    source: str = "MANUAL"


class ImportResult(BaseModel):
    total_parsed: int
    inserted: int
    duplicates_skipped: int
    skipped_no_contact: int = 0
    auto_shortlisted: int
    pending_review: int
    rejected: int
    outreach_queued: int
    details: list[dict]


async def _run_import_pipeline(
    raw_candidates: list[RawCandidate],
    job_id: int,
    auto_outreach: bool,
    db: AsyncSession,
    allow_when_disabled: bool = False,
) -> ImportResult:
    """Score every candidate, shortlist, and optionally queue outreach."""
    # Bulk CSV/batch/URL imports are turned off (low-value, no-contact uploads).
    # The Apna live path passes allow_when_disabled=True because the owner chose to
    # keep Apna — and its results still pass the no-contact gate below, so only
    # contactable (unlocked) Apna candidates ever get added.
    if not settings.imports_enabled and not allow_when_disabled:
        raise HTTPException(
            status_code=403,
            detail=("Candidate imports (CSV / batch) are turned off. "
                    "Candidates come in through sourcing, Apna live search, manual add, "
                    "or WhatsApp/email CVs instead. To re-enable bulk imports, set IMPORTS_ENABLED=true."),
        )

    from sqlalchemy import select
    from app.models.job import Job

    job_res = await db.execute(select(Job).where(Job.id == job_id))
    job = job_res.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

    inserted = 0
    duplicates = 0
    skipped_no_contact = 0
    auto_sl = 0
    pending = 0
    rejected = 0
    outreach_queued = 0
    details = []

    from app.services.data_quality import is_reachable_contact

    for raw in raw_candidates:
        # Data-quality gate: never add a candidate we have no way to contact.
        # No email AND no usable mobile (incl. locked Apna profiles whose number
        # is hidden) → skip entirely; don't create the record or a shortlist entry.
        if not is_reachable_contact(raw.email, raw.phone, raw.whatsapp):
            skipped_no_contact += 1
            details.append({"name": raw.name, "result": "SKIPPED_NO_CONTACT"})
            continue

        existing_before = True
        try:
            from sqlalchemy import select as sa_select
            from app.models.candidate import Candidate
            exists = False
            if raw.email:
                r = await db.execute(
                    sa_select(Candidate).where(Candidate.email == raw.email)
                )
                exists = r.scalar_one_or_none() is not None
            if not exists and raw.source_ref:
                r = await db.execute(
                    sa_select(Candidate).where(Candidate.source_ref == raw.source_ref)
                )
                exists = r.scalar_one_or_none() is not None
            if exists:
                duplicates += 1
                details.append({"name": raw.name, "result": "DUPLICATE_SKIPPED"})
                continue
            existing_before = False
        except Exception:
            pass

        candidate = await _upsert_candidate(raw, db)
        if not existing_before:
            inserted += 1

        entry = await _score_and_shortlist(candidate, job, db)
        if not entry:
            details.append({"name": raw.name, "result": "ALREADY_SCORED"})
            continue

        if entry.status == ShortlistStatus.SHORTLISTED:
            auto_sl += 1
            result_label = "AUTO_SHORTLISTED"
        elif entry.status == ShortlistStatus.PENDING:
            pending += 1
            result_label = "PENDING_REVIEW"
        else:
            rejected += 1
            result_label = "REJECTED"

        # Auto-WhatsApp every reachable candidate the moment they're imported —
        # shortlisted AND pending-review — as long as we can actually reach them
        # (a valid mobile or a real email). Phone-less ones (e.g. locked Apna
        # profiles) are skipped here and shown in candidate data-quality checks; you
        # can't message a hidden number.
        from app.services.data_quality import is_reachable
        if (auto_outreach
                and entry.status in (ShortlistStatus.SHORTLISTED, ShortlistStatus.PENDING)
                and is_reachable(candidate)):
            from app.models.shortlist import ShortlistEntry
            try:
                log = await send_outreach(
                    candidate=candidate,
                    job=job,
                    channel=OutreachChannel.WHATSAPP,
                    outreach_type=OutreachType.INITIAL_CONTACT,
                    db=db,
                )
                # Only count as contacted when a REAL channel delivered AND the
                # candidate is genuinely reachable. A PLATFORM_MESSAGE/UNREACHABLE
                # "send" (e.g. a phone-locked Apna candidate whose only address is
                # apna:<id>) logs SENT but reaches no one — marking it CONTACTED
                # would strand the candidate.
                if (log.status.value == "SENT"
                        and log.channel in (
                            OutreachChannel.WHATSAPP, OutreachChannel.EMAIL, OutreachChannel.SMS
                        )
                        and is_reachable(candidate)):
                    outreach_queued += 1
                    entry.status = ShortlistStatus.CONTACTED
            except Exception as exc:
                logger.warning("Outreach failed for %s: %s", candidate.name, exc)

        breakdown = entry.score_breakdown or {}
        details.append({
            "name": raw.name,
            "email": raw.email,
            "score": entry.score,
            "result": result_label,
            "candidate_id": candidate.id,
            "strengths": breakdown.get("ai_strengths", []),
            "concerns": breakdown.get("ai_concerns", []),
            "reasoning": breakdown.get("ai_reasoning", ""),
            "opener": breakdown.get("ai_opener", ""),
        })

    await db.commit()

    return ImportResult(
        total_parsed=len(raw_candidates),
        inserted=inserted,
        duplicates_skipped=duplicates,
        skipped_no_contact=skipped_no_contact,
        auto_shortlisted=auto_sl,
        pending_review=pending,
        rejected=rejected,
        outreach_queued=outreach_queued,
        details=details,
    )


@router.post("/csv", response_model=ImportResult)
async def import_csv(
    file: UploadFile = File(..., description="CSV or Excel (.xlsx) export from Naukri, Apna, or WorkIndia"),
    job_id: int = Form(..., description="Job ID to score candidates against"),
    source: str = Form("NAUKRI", description="Portal source: NAUKRI or WORKINDIA"),
    auto_outreach: bool = Form(True, description="Queue outreach for AUTO_SHORTLIST candidates"),
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Upload a Naukri or WorkIndia CSV export."""
    src = source.upper().strip()
    if src not in ("NAUKRI", "WORKINDIA", "APNA"):
        raise HTTPException(status_code=400, detail="source must be NAUKRI, WORKINDIA or APNA")

    content = await file.read()
    fname = (file.filename or "").lower()
    if fname.endswith(".xlsx") or content[:2] == b"PK":
        try:
            csv_text = _xlsx_to_csv(content)
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=("Could not read this Excel file. If it's an old .xls, open it and "
                        f"'Save As' .xlsx or .csv, then upload again. ({str(exc)[:100]})"),
            )
    else:
        try:
            csv_text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            csv_text = content.decode("latin-1")

    if src == "NAUKRI":
        raw_candidates = _NAUKRI_ADAPTER.parse_csv(csv_text)
    elif src == "APNA":
        raw_candidates = _APNA_ADAPTER.parse_csv(csv_text)
    else:
        raw_candidates = _WORKINDIA_ADAPTER.parse_csv(csv_text)

    if not raw_candidates:
        raise HTTPException(status_code=400, detail="No candidates found in the file — check the format")

    logger.info("CSV import: source=%s job=%d candidates=%d", src, job_id, len(raw_candidates))
    return await _run_import_pipeline(raw_candidates, job_id, auto_outreach, db)


@router.post("/apna", response_model=ImportResult)
async def import_apna(
    file: UploadFile = File(..., description="Apna 'Download Excel' export"),
    job_title: str = Form(..., description="The Apna job's title — matched to (or used to create) a role here"),
    company: str = Form("Bookends Hospitality", description="Company the Apna account hires for"),
    auto_outreach: bool = Form(True),
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Used by the local Apna Sync helper."""
    from sqlalchemy import select, func
    from app.models.job import Job, JobStatus

    title = (job_title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="job_title is required")

    # Match on normalized title (collapse inner whitespace, case-insensitive) AND
    # company, so "Sr. Graphic Designer" doesn't attach to another company's role
    # and "Sr Graphic Designer" / double-spaced variants don't spawn duplicate jobs.
    def _norm(s: str) -> str:
        return re.sub(r"\s+", " ", (s or "").strip()).lower()

    norm_title, norm_company = _norm(title), _norm(company)
    all_jobs = (await db.execute(select(Job))).scalars().all()
    job = next(
        (j for j in all_jobs
         if _norm(j.title) == norm_title and (not norm_company or _norm(j.company) == norm_company)),
        None,
    )
    if not job:
        job = Job(title=title, company=company or None, status=JobStatus.ACTIVE)
        db.add(job)
        await db.commit()
        await db.refresh(job)
        logger.info("import_apna: auto-created job '%s' (%s) (#%d)", title, company, job.id)

    content = await file.read()
    fname = (file.filename or "").lower()
    if fname.endswith(".xlsx") or content[:2] == b"PK":
        try:
            csv_text = _xlsx_to_csv(content)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not read this Excel file. ({str(exc)[:100]})")
    else:
        try:
            csv_text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            csv_text = content.decode("latin-1")

    raw_candidates = _APNA_ADAPTER.parse_csv(csv_text)
    if not raw_candidates:
        raise HTTPException(status_code=400, detail="No candidates found in the file — check the format")

    logger.info("Apna import: job='%s'(#%d) candidates=%d", title, job.id, len(raw_candidates))
    return await _run_import_pipeline(raw_candidates, job.id, auto_outreach, db)


@router.post("/batch", response_model=ImportResult)
async def import_batch(
    candidates: list[BatchCandidate],
    job_id: int,
    auto_outreach: bool = True,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Submit candidates as a JSON array."""
    raw: list[RawCandidate] = []
    for c in candidates:
        try:
            src = CandidateSource(c.source.upper())
        except ValueError:
            src = CandidateSource.MANUAL
        raw.append(
            RawCandidate(
                name=c.name,
                source=src,
                email=c.email,
                phone=c.phone,
                skills=c.skills,
                experience_years=c.experience_years,
                current_salary=c.current_salary,
                expected_salary=c.expected_salary,
                location=c.location,
                notice_period_days=c.notice_period_days,
                current_employer=c.current_employer,
                current_role=c.current_role,
                source_ref=f"{src.value.lower()}:{c.email or c.phone or c.name}",
            )
        )

    logger.info("Batch import: job=%d candidates=%d", job_id, len(raw))
    return await _run_import_pipeline(raw, job_id, auto_outreach, db)


# ── Smart URL import (ScrapeGraph-style) ──────────────────────────────────────

class URLImportRequest(BaseModel):
    url: str
    job_id: int
    source: str = "MANUAL"
    auto_outreach: bool = True


class BulkURLImportRequest(BaseModel):
    urls: list[str]
    job_id: int
    source: str = "MANUAL"
    auto_outreach: bool = True


@router.post("/url")
async def import_from_url(payload: URLImportRequest, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Scrape any candidate profile URL and import into the pipeline."""
    from app.adapters.smart_scrape import fetch_and_extract
    from app.models.candidate import CandidateSource as CS

    try:
        src = CS(payload.source.upper())
    except ValueError:
        src = CS.MANUAL

    raw = await fetch_and_extract(payload.url, source=src)
    if not raw:
        raise HTTPException(
            status_code=422,
            detail="Could not extract candidate data from that URL. "
                   "Check the URL is a public profile page and ANTHROPIC_API_KEY is set."
        )

    result = await _run_import_pipeline([raw], payload.job_id, payload.auto_outreach, db)
    return {
        "url": payload.url,
        "name": raw.name,
        "skills_found": len(raw.skills or []),
        **result.model_dump(),
    }


@router.post("/url/bulk")
async def import_from_urls(payload: BulkURLImportRequest, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Scrape multiple profile URLs concurrently and import all into the pipeline."""
    import asyncio
    from app.adapters.smart_scrape import fetch_and_extract
    from app.models.candidate import CandidateSource as CS

    if len(payload.urls) > 20:
        raise HTTPException(status_code=422, detail="Maximum 20 URLs per request")

    try:
        src = CS(payload.source.upper())
    except ValueError:
        src = CS.MANUAL

    tasks = [fetch_and_extract(url, source=src) for url in payload.urls]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    raw_candidates = []
    failed = []
    for url, res in zip(payload.urls, results):
        if isinstance(res, Exception) or res is None:
            failed.append(url)
        else:
            raw_candidates.append(res)

    if not raw_candidates:
        raise HTTPException(
            status_code=422,
            detail=f"Could not extract data from any of the {len(payload.urls)} URLs."
        )

    import_result = await _run_import_pipeline(
        raw_candidates, payload.job_id, payload.auto_outreach, db
    )
    return {
        "urls_attempted": len(payload.urls),
        "urls_extracted": len(raw_candidates),
        "urls_failed": failed,
        **import_result.model_dump(),
    }


@router.post("/enrich")
async def enrich_existing_candidates(
    job_id: int,
    limit: int = 20,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Re-scrape source_ref URLs for existing candidates to fill in missing skills/data."""
    import asyncio
    from sqlalchemy import select
    from app.adapters.smart_scrape import fetch_and_extract
    from app.models.candidate import Candidate
    from app.models.shortlist import ShortlistEntry

    sl_res = await db.execute(
        select(ShortlistEntry).where(ShortlistEntry.job_id == job_id)
    )
    entries = sl_res.scalars().all()
    cand_ids = [e.candidate_id for e in entries]

    if not cand_ids:
        return {"enriched": 0, "skipped": 0, "message": "No candidates for this job"}

    c_res = await db.execute(
        select(Candidate).where(Candidate.id.in_(cand_ids))
    )
    candidates = c_res.scalars().all()

    to_enrich = [
        c for c in candidates
        if c.source_ref
        and c.source_ref.startswith("http")
        and len(c.skills or []) < 3
    ][:limit]

    if not to_enrich:
        return {"enriched": 0, "skipped": len(candidates),
                "message": "No candidates need enrichment (all have skills or no URL)"}

    enriched = skipped = 0
    tasks = [fetch_and_extract(c.source_ref, source=c.source) for c in to_enrich]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    for candidate, raw in zip(to_enrich, results):
        if isinstance(raw, Exception) or raw is None:
            skipped += 1
            continue
        if raw.skills:
            candidate.skills = raw.skills
        if raw.experience_years and not candidate.experience_years:
            candidate.experience_years = raw.experience_years
        if raw.education and not candidate.education:
            candidate.education = raw.education
        if raw.current_role and not candidate.current_role:
            candidate.current_role = raw.current_role
        if raw.phone and not candidate.phone:
            candidate.phone = raw.phone
            candidate.whatsapp = raw.phone
        enriched += 1
        logger.info("Enriched candidate %d (%s) from %s", candidate.id, candidate.name, candidate.source_ref)

    return {"enriched": enriched, "skipped": skipped, "total_candidates": len(candidates)}




# ── Apna Hire live search endpoints ──────────────────────────────────────────

class ApnaSearchRequest(BaseModel):
    keywords: list[str]
    location: Optional[str] = None
    experience_min: Optional[float] = None
    experience_max: Optional[float] = None
    page: int = 1
    size: int = 20
    apna_token: Optional[str] = None
    org_id: str = "2012727"


class ApnaImportRequest(BaseModel):
    candidates: list[dict]
    job_id: int
    auto_outreach: bool = True
    # Apna search-session IDs — passed back from the browser so we can unlock any
    # candidates whose phone is still locked at import time (same flow the Source
    # button uses).
    search_id: str = ""
    base_query_id: str = ""
    sub_query_id: str = ""


class ApnaTokenRequest(BaseModel):
    token: str
    org_id: Optional[str] = None


def _apna_connector_key() -> str:
    key_path = Path(".apna_connector_key")
    if key_path.exists():
        return key_path.read_text(encoding="utf-8").strip()
    return ""


@router.post("/apna-token")
async def save_apna_token(payload: ApnaTokenRequest, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Save the Apna sign-in token on the server so automatic, behind-the-scenes
    candidate finding can use Apna too (not just the manual search box).

    The token itself is never sent back or logged.
    """
    from app.adapters.apna import _clean_token, token_is_expired, token_expiry
    from app.services.app_settings import set_setting

    token = _clean_token(payload.token)
    if not token:
        raise HTTPException(status_code=400, detail="Please paste your Apna token first.")

    await set_setting(db, "apna_token", token)
    if payload.org_id and payload.org_id.strip():
        await set_setting(db, "apna_org_id", payload.org_id.strip())
    await db.commit()
    logger.info("Apna token saved to server settings (org_id set=%s)", bool(payload.org_id))
    # Warn (but still save) if the token they pasted is already expired, so they
    # know to grab a fresh one before searching rather than hitting an error.
    expired = token_is_expired(token)
    resp = {"saved": True, "expired": expired}
    if expired:
        import datetime
        exp = token_expiry(token)
        resp["warning"] = (
            "Saved — but this token has already expired"
            + (f" (on {datetime.datetime.utcfromtimestamp(exp).strftime('%d %b %Y')})" if exp else "")
            + ". Please paste a fresh token from employer.apna.co before searching."
        )
    return resp


@router.post("/apna-token-extension")
async def save_apna_token_from_extension(
    payload: ApnaTokenRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Receive an Apna login token from the local Chrome connector extension.

    Public path (see security._EXACT_PUBLIC_PATHS) — the extension posts without
    a session cookie, so no role dependency here."""
    from app.adapters.apna import _clean_token, token_expiry, token_is_expired
    from app.services.app_settings import set_setting

    expected = _apna_connector_key()
    provided = request.headers.get("x-apna-connector-key", "")
    if not expected or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Apna connector is not paired with this app.")

    token = _clean_token(payload.token)
    if not token:
        raise HTTPException(status_code=400, detail="Apna token was not found.")

    await set_setting(db, "apna_token", token)
    if payload.org_id and payload.org_id.strip():
        await set_setting(db, "apna_org_id", payload.org_id.strip())
    await db.commit()
    logger.info("Apna token saved from Chrome connector")
    return {"saved": True, "expired": token_is_expired(token), "expires_at": token_expiry(token)}


@router.get("/apna-token")
async def get_apna_token_status(db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(get_current_user)):
    """Tell the page whether a server-side Apna token is saved — never the token itself."""
    from app.models.app_setting import AppSetting
    from app.services.app_settings import get_setting

    from app.adapters.apna import token_is_expired, token_expiry

    token = await get_setting(db, "apna_token")
    org_id = await get_setting(db, "apna_org_id")
    row = await db.get(AppSetting, "apna_token")
    expired = bool(token) and token_is_expired(token)
    exp_ts = token_expiry(token) if token else None
    return {
        "has_token": bool(token),
        "expired": expired,
        "expires_at": (__import__("datetime").datetime.utcfromtimestamp(exp_ts).isoformat() + "Z") if exp_ts else None,
        "org_id": org_id,
        "updated_at": row.updated_at.isoformat() + "Z" if row and row.updated_at else None,
    }


@router.post("/apna-search")
async def apna_search(payload: ApnaSearchRequest, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Search Apna Hire's white-collar DB server-side (no CORS) and return preview list."""
    import httpx
    from app.adapters.apna import (
        ApnaAdapter, _extract_live, _extract_total, to_preview,
        token_is_expired, expired_token_message, _clean_token,
    )
    from app.services.app_settings import get_setting

    # Use the token typed in the box; if that's empty OR expired, fall back to
    # the one saved on the server (e.g. captured by the Chrome extension) so
    # Kirti can just click and search without pasting anything.
    token = _clean_token(payload.apna_token or "")
    org_id = payload.org_id
    server_token = (await get_setting(db, "apna_token")) or ""
    server_org = (await get_setting(db, "apna_org_id")) or org_id
    if not token:
        token = server_token
        org_id = server_org
    elif token_is_expired(token) and server_token and not token_is_expired(server_token):
        token = server_token
        org_id = server_org
    if not token:
        raise HTTPException(status_code=401, detail=expired_token_message())

    if token_is_expired(token):
        raise HTTPException(status_code=401, detail=expired_token_message(token))

    adapter = ApnaAdapter(token=token, org_id=org_id)
    try:
        data = await adapter.search_raw(
            keywords=payload.keywords, location=payload.location,
            experience_min=payload.experience_min, experience_max=payload.experience_max,
            page=payload.page, size=payload.size,
        )
    except httpx.HTTPStatusError as exc:
        # Apna rejecting the token (401, or "invalid-token" in the body) almost
        # always means it expired — give the same friendly recovery steps.
        body = (exc.response.text or "").lower()
        if exc.response.status_code in (401, 403) or "invalid-token" in body:
            raise HTTPException(status_code=401, detail=expired_token_message(token))
        raise HTTPException(status_code=exc.response.status_code,
                            detail=f"Apna couldn't complete the search (error {exc.response.status_code}). "
                                   f"Please try again in a moment.")
    except Exception as exc:
        # Surface the REAL cause in the server log — the user-facing message stays
        # the same, but this line means a future failure shows what actually broke
        # (timeout, TLS, JSON decode, …) instead of us guessing "check your internet".
        logger.exception("Apna search failed (keywords=%s location=%s): %s",
                         payload.keywords, payload.location, exc)
        raise HTTPException(status_code=502,
                            detail="Couldn't reach Apna just now. Please check your internet and try again.")

    raw_list = _extract_live(data)
    total = _extract_total(data) or len(raw_list)
    inner = data.get("data", data) if isinstance(data, dict) else {}
    search_meta = {
        "search_id": inner.get("searchId") or inner.get("search_id") or data.get("searchId") or "",
        "base_query_id": inner.get("baseQueryId") or inner.get("base_query_id") or data.get("baseQueryId") or "",
        "sub_query_id": inner.get("subQueryId") or inner.get("sub_query_id") or data.get("subQueryId") or "",
    }
    return {"total": total, "page": payload.page, "size": payload.size,
            "candidates": [to_preview(c) for c in raw_list], **search_meta}


class ApnaUnlockRequest(BaseModel):
    user_ids: list[str]
    apna_token: Optional[str] = None
    org_id: str = "2012727"
    search_id: str = ""
    base_query_id: str = ""
    sub_query_id: str = ""


@router.post("/apna-unlock")
async def apna_unlock(payload: ApnaUnlockRequest, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Unlock candidate contact details (phone/email) on Apna. Costs Apna credits."""
    import httpx
    from app.adapters.apna import (
        ApnaAdapter, extract_unlocked_contact,
        token_is_expired, expired_token_message, _clean_token,
    )
    from app.services.app_settings import get_setting

    token = _clean_token(payload.apna_token or "")
    org_id = payload.org_id
    server_token = (await get_setting(db, "apna_token")) or ""
    server_org = (await get_setting(db, "apna_org_id")) or org_id
    if not token:
        token = server_token
        org_id = server_org
    elif token_is_expired(token) and server_token and not token_is_expired(server_token):
        token = server_token
        org_id = server_org
    if not token:
        raise HTTPException(status_code=401, detail=expired_token_message())
    if token_is_expired(token):
        raise HTTPException(status_code=401, detail=expired_token_message(token))

    adapter = ApnaAdapter(token=token, org_id=org_id)
    results = []
    for uid in payload.user_ids[:20]:
        try:
            data = await adapter.unlock_candidate(
                uid,
                search_id=payload.search_id,
                base_query_id=payload.base_query_id,
                sub_query_id=payload.sub_query_id,
            )
            contact = extract_unlocked_contact(data)
            results.append({"user_id": uid, "ok": True, **contact, "raw_response": data})
        except httpx.HTTPStatusError as exc:
            results.append({"user_id": uid, "ok": False,
                            "error": f"Apna returned {exc.response.status_code}"})
        except Exception as exc:
            results.append({"user_id": uid, "ok": False, "error": str(exc)})

    logger.info("Apna unlock: requested=%d succeeded=%d",
                len(payload.user_ids), sum(1 for r in results if r.get("ok")))
    return {"results": results}


@router.post("/apna-import", response_model=ImportResult)
async def apna_import(payload: ApnaImportRequest, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Import selected Apna candidates (raw dicts from /apna-search) into the pipeline.

    Before converting to RawCandidate, ANY candidate whose phone is still locked
    is unlocked via Apna's VIEW_PHONE_NUMBER endpoint — exact same flow the
    Source button uses — so manual import behaves consistently: unlock → import
    → auto-approach via WhatsApp/email.
    """
    from app.adapters.apna import (
        _live_to_raw, _live_id, ApnaAdapter, extract_all_unlocked_contacts,
        extract_unlocked_contact, token_is_expired,
    )
    from app.services.app_settings import get_setting

    if not payload.candidates:
        raise HTTPException(status_code=400, detail="No candidates provided")

    # ── Auto-unlock locked phones before import ────────────────────────────
    locked_pairs = []  # (apna_id, candidate_dict_index)
    for idx, c in enumerate(payload.candidates):
        has_phone = bool(c.get("phone") or c.get("phoneNumber") or c.get("mobile"))
        apna_id = _live_id(c)
        if apna_id and not has_phone:
            locked_pairs.append((apna_id, idx))

    if locked_pairs:
        token = await get_setting(db, "apna_token")
        org_id = await get_setting(db, "apna_org_id")
        if token and not token_is_expired(token):
            adapter = ApnaAdapter(token=token, org_id=org_id) if org_id else ApnaAdapter(token=token)
            locked_ids = [aid for aid, _ in locked_pairs[:15]]
            logger.info(
                "Apna manual import: auto-unlocking %d locked candidate(s) for job %d. IDs=%s",
                len(locked_ids), payload.job_id, locked_ids,
            )
            unlocked_map: dict[str, dict] = {}
            try:
                ud = await adapter.unlock_candidates_batch(
                    locked_ids,
                    search_id=payload.search_id,
                    base_query_id=payload.base_query_id,
                    sub_query_id=payload.sub_query_id,
                )
                unlocked_map = extract_all_unlocked_contacts(ud)
                logger.info(
                    "Apna manual import: batch-unlock parsed %d/%d contacts (job %d)",
                    len(unlocked_map), len(locked_ids), payload.job_id,
                )
                # FORCE per-candidate unlock for every ID still missing a phone —
                # Apna's batch endpoint only returns one new unlock per call.
                missing_ids = [aid for aid in locked_ids
                               if not (unlocked_map.get(aid) or {}).get("phone")]
                if missing_ids:
                    logger.info(
                        "Manual import FORCE-unlock: %d IDs still locked — single-unlock per ID",
                        len(missing_ids),
                    )
                    for aid in missing_ids:
                        try:
                            single = await adapter.unlock_candidate(
                                aid, search_id=payload.search_id,
                                base_query_id=payload.base_query_id,
                                sub_query_id=payload.sub_query_id,
                            )
                            c2 = extract_unlocked_contact(single)
                            if c2.get("phone") or c2.get("email"):
                                unlocked_map[aid] = c2
                                logger.info(
                                    "Manual import force-unlock id=%s got phone=%s",
                                    aid, c2.get("phone"),
                                )
                        except Exception as exc:
                            logger.warning("Per-candidate unlock failed for %s: %s", aid, exc)
            except Exception as exc:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                body = ""
                try:
                    body = exc.response.text[:300] if hasattr(exc, "response") else ""
                except Exception:
                    pass
                logger.error(
                    "Apna manual import unlock FAILED for job %d: %s (status=%s body=%s)",
                    payload.job_id, exc, status_code, body,
                )

            # Inject unlocked phone/email back into the candidate dicts
            for aid, idx in locked_pairs[:15]:
                info = unlocked_map.get(aid)
                if not info:
                    continue
                c = payload.candidates[idx]
                if info.get("phone") and not (c.get("phone") or c.get("phoneNumber") or c.get("mobile")):
                    c["phone"] = info["phone"]
                if info.get("email") and not c.get("email"):
                    c["email"] = info["email"]
        else:
            logger.warning(
                "Apna manual import: %d locked candidates but no usable token — skipping unlock",
                len(locked_pairs),
            )

    raw = [rc for rc in (_live_to_raw(c) for c in payload.candidates) if rc]
    if not raw:
        raise HTTPException(status_code=422, detail="Could not parse any candidate from the provided data")

    reachable = sum(1 for r in raw if r.phone or r.email)
    logger.info(
        "Apna live import: job=%d candidates=%d reachable=%d",
        payload.job_id, len(raw), reachable,
    )
    return await _run_import_pipeline(raw, payload.job_id, payload.auto_outreach, db,
                                      allow_when_disabled=True)

@router.post("/ai-screen/{job_id}")
async def ai_screen_pending(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Re-run AI screening on all PENDING (manual review) candidates for a job."""
    import asyncio
    from sqlalchemy import select
    from app.models.job import Job
    from app.models.candidate import Candidate
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.services.ai_scoring import ai_score_candidate
    from app.services.scoring import score_candidate

    job_res = await db.execute(select(Job).where(Job.id == job_id))
    job = job_res.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")

    sl_res = await db.execute(
        select(ShortlistEntry).where(
            ShortlistEntry.job_id == job_id,
            ShortlistEntry.status.in_([ShortlistStatus.PENDING, ShortlistStatus.SHORTLISTED]),
        )
    )
    entries = sl_res.scalars().all()
    if not entries:
        return {"screened": 0, "message": "No pending candidates to screen"}

    cand_ids = [e.candidate_id for e in entries]
    c_res = await db.execute(select(Candidate).where(Candidate.id.in_(cand_ids)))
    candidates = {c.id: c for c in c_res.scalars().all()}

    entry_map = {e.candidate_id: e for e in entries}

    sem = asyncio.Semaphore(5)
    results = []

    async def _screen_one(cid: int):
        async with sem:
            candidate = candidates.get(cid)
            entry = entry_map.get(cid)
            if not candidate or not entry:
                return
            ai_result = await ai_score_candidate(candidate, job)
            if not ai_result or "score" not in ai_result:
                results.append({
                    "name": candidate.name,
                    "score": entry.score,
                    "result": "UNCHANGED",
                    "strengths": [],
                    "concerns": [],
                    "reasoning": "AI scoring not available",
                })
                return

            ai_score_100 = ai_result["score"] * 10
            old_score = entry.score or 0
            blended = round(old_score * 0.4 + ai_score_100 * 0.6, 2)
            decision = "AUTO_SHORTLIST" if blended >= 65 else ("MANUAL_REVIEW" if blended >= 40 else "REJECT")

            entry.score = blended
            existing_breakdown = entry.score_breakdown or {}
            entry.score_breakdown = {
                **existing_breakdown,
                "ai_strengths": ai_result.get("strengths", []),
                "ai_concerns": ai_result.get("concerns", []),
                "ai_reasoning": ai_result.get("reasoning", ""),
                "ai_opener": ai_result.get("personalized_opener", ""),
            }

            status_map = {
                "AUTO_SHORTLIST": ShortlistStatus.SHORTLISTED,
                "MANUAL_REVIEW": ShortlistStatus.PENDING,
                "REJECT": ShortlistStatus.REJECTED,
            }
            # Never silently demote a candidate who has already advanced past
            # review (CONTACTED/INTERESTED/INTERVIEW/HIRED) or who already has
            # outreach logged — re-screening must only (re)classify PENDING ones.
            if decision in status_map and entry.status in (
                ShortlistStatus.PENDING, ShortlistStatus.SHORTLISTED
            ):
                new_status = status_map[decision]
                # Don't downgrade a SHORTLISTED entry to REJECTED automatically.
                if not (entry.status == ShortlistStatus.SHORTLISTED
                        and new_status == ShortlistStatus.REJECTED):
                    entry.status = new_status

            results.append({
                "name": candidate.name,
                "candidate_id": candidate.id,
                "score": blended,
                "result": decision,
                "strengths": ai_result.get("strengths", []),
                "concerns": ai_result.get("concerns", []),
                "reasoning": ai_result.get("reasoning", ""),
                "opener": ai_result.get("personalized_opener", ""),
            })

    await asyncio.gather(*[_screen_one(cid) for cid in cand_ids])
    await db.commit()

    promoted = sum(1 for r in results if r.get("result") == "AUTO_SHORTLIST")
    rejected  = sum(1 for r in results if r.get("result") == "REJECT")

    return {
        "screened": len(results),
        "promoted_to_shortlist": promoted,
        "rejected": rejected,
        "stayed_pending": len(results) - promoted - rejected,
        "details": results,
  }
