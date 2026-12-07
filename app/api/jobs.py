"""Jobs API — CRUD + JD analysis + trigger sourcing."""
import re
from datetime import datetime
from typing import Optional
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, UploadFile, File, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import and_, func, or_, select
from app.api.deps import get_db, get_current_user, require_role
from app.security import SessionUser
from app.models.job import Job, JobStatus
from app.schemas.job import JobCreate, JobRead, JobDetailRead, JobUpdate, JDAnalysisResult, ToggleActiveRequest
from app.services.jd_analyzer import analyze_jd
from app.services.sourcing import (
    source_candidates_for_job,
    source_candidates_for_job_live_import,
    source_candidates_for_job_live_import_with_retry,
    source_candidates_mixed_portals,
    source_recent_top_candidates,
    preview_grouped_candidates,
    ingest_raw_candidates,
)
from app.utils.logging import get_logger
from app.utils.run_lock import locked_job

router = APIRouter(prefix="/jobs", tags=["jobs"])
logger = get_logger(__name__)


async def _bank_jd(db: AsyncSession, *, title, raw_text, source, job_id=None) -> None:
    """Save a JD into the JD Bank. Non-fatal — never blocks job creation."""
    try:
        if raw_text and raw_text.strip():
            from app.api.resumes import store_jd
            await store_jd(db, title, raw_text, source, job_id=job_id)
    except Exception as exc:
        logger.warning("Could not save JD to the JD Bank: %s", exc)


_TITLE_STOP_WORDS = {
    "and", "or", "the", "for", "with", "role", "job", "sr", "jr", "senior", "junior",
}

_GENERIC_ROLE_WORDS = {
    "engineer", "developer", "dev", "manager", "lead", "executive", "specialist",
    "associate", "officer",
}

_TITLE_SYNONYMS = {
    "ai": ["artificial intelligence", "machine learning", "ml"],
    "automation": ["process automation", "ai automation", "rpa"],
    "ml": ["machine learning", "ai", "artificial intelligence"],
}


def _title_search_terms(title: str | None) -> list[str]:
    """Build broad-but-relevant role terms from a job title."""
    normalized = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    if not normalized:
        return []

    tokens = [
        token for token in normalized.split()
        if len(token) > 1 and token not in _TITLE_STOP_WORDS
    ]
    terms: list[str] = []

    def add(term: str) -> None:
        term = re.sub(r"\s+", " ", term.strip().lower())
        if term and term not in terms:
            terms.append(term)

    # Prefer phrase windows before broad single-token fallbacks.
    for size in (3, 2):
        for index in range(0, max(len(tokens) - size + 1, 0)):
            add(" ".join(tokens[index:index + size]))

    specific_tokens = [token for token in tokens if token not in _GENERIC_ROLE_WORDS]
    for token in specific_tokens or tokens:
        add(token)
        for synonym in _TITLE_SYNONYMS.get(token, []):
            add(synonym)

    return terms


def _location_search_terms(location: str | None) -> list[str]:
    normalized = (location or "").lower()
    parts = [part.strip() for part in normalized.split(",") if part.strip()]
    whole = re.sub(r"\s+", " ", normalized).strip()
    terms = []
    for term in [whole, *parts]:
        if term and term not in terms:
            terms.append(term)
    return terms


async def _auto_import_candidates_for_job(
    job: Job,
    db: AsyncSession,
    *,
    limit: int = 20,
) -> list[dict]:
    """Import local candidates using only location and job-title matching."""
    from app.models.candidate import Candidate
    from app.models.shortlist import ADVANCED_STATUSES, ShortlistEntry, ShortlistStatus
    from app.services.data_quality import is_reachable

    conditions = []

    location_terms = _location_search_terms(job.location)
    if location_terms:
        location_expr = func.lower(Candidate.location)
        conditions.append(or_(*[
            location_expr.contains(term)
            for term in location_terms
        ]))

    title_terms = _title_search_terms(job.title)
    if title_terms:
        role_expr = func.lower(Candidate.current_role)
        conditions.append(or_(*[
            role_expr.contains(term)
            for term in title_terms
        ]))

    if not conditions:
        return []

    stmt = select(Candidate).order_by(Candidate.id).limit(limit)
    stmt = stmt.where(and_(*conditions))

    result = await db.execute(stmt)
    candidates = result.scalars().all()

    from app.services.shortlist_rules import evaluate_candidate_for_job

    imported: list[dict] = []
    for candidate in candidates:
        # Deterministic rules decide the landing status — a location/title match
        # alone never auto-shortlists anymore. Clear failures and unreachable
        # candidates are skipped; reachable review cases land PENDING.
        rules = evaluate_candidate_for_job(candidate, job)
        if not is_reachable(candidate) or rules.outcome in {"NOT_ELIGIBLE", "JOB_CONFIG_INCOMPLETE"}:
            continue
        breakdown = {
            "auto_import": True,
            "match_type": "location_title",
            "matched_location_terms": location_terms,
            "matched_title_terms": title_terms,
            "rules": rules.as_dict(),
        }
        import_status = (
            ShortlistStatus.SHORTLISTED if rules.outcome == "SHORTLIST"
            else ShortlistStatus.PENDING
        )
        existing_result = await db.execute(
            select(ShortlistEntry).where(
                ShortlistEntry.job_id == job.id,
                ShortlistEntry.candidate_id == candidate.id,
            )
        )
        entry = existing_result.scalar_one_or_none()
        if entry is None:
            entry = ShortlistEntry(
                job_id=job.id,
                candidate_id=candidate.id,
                score=0.0,
                score_breakdown=breakdown,
                status=import_status,
                # System matched them by location/title — a suggestion, not an
                # application or a deliberate HR assignment.
                relationship_type="AI_RECOMMENDED",
            )
            db.add(entry)
            await db.flush()
        elif entry.status not in ADVANCED_STATUSES:
            entry.score = 0.0
            entry.score_breakdown = breakdown
            entry.status = import_status

        imported.append({
            "candidate_id": candidate.id,
            "name": candidate.name,
            "score": entry.score,
            "status": entry.status.value,
            "location": candidate.location,
            "skills": candidate.skills,
            "current_role": candidate.current_role,
        })

    return imported


async def _bg_auto_source_job(job_id: int) -> None:
    """Background task: run live Apna sourcing for a newly-created job."""
    import os
    if os.getenv("PYTEST_CURRENT_TEST"):
        # This task runs on AsyncSessionLocal — the REAL database — while tests
        # use an isolated in-memory one. Under pytest the job_id points at the
        # test DB, so looking it up here hits an unrelated LIVE job (that exact
        # collision once sourced 120 mock candidates into the real HR Executive
        # pipeline and mailed 40 of them). Never run during tests.
        return
    from app.database import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        try:
            job = await db.get(Job, job_id)
            if not job:
                return
            # Apna-only. Start with the job city, then allow the shared retry
            # strategy to widen location; the import rule still rejects clear
            # outstation mismatches before they enter the pipeline.
            entries, diagnostic = await source_candidates_for_job_live_import_with_retry(
                job, db, max_attempts=4, portals={"APNA"}, broaden_location=True,
            )
            await db.commit()
            logger.info(
                "Auto-source on job creation: %d candidates for job %d | %s",
                len(entries), job_id, diagnostic.get("detail", ""),
            )
        except Exception as exc:
            logger.warning("Auto-source background task failed for job %d: %s", job_id, exc)


@router.post("", response_model=JobRead, status_code=status.HTTP_201_CREATED)
async def create_job(payload: JobCreate, background_tasks: BackgroundTasks, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Create a job requisition. Immediately imports local matches; then kicks off
    a background Apna live search so candidates populate within seconds."""
    job = Job(**payload.model_dump())
    db.add(job)
    await db.flush()
    await _bank_jd(db, title=job.title, raw_text=job.raw_jd, source="PASTE", job_id=job.id)
    await _auto_import_candidates_for_job(job, db)
    background_tasks.add_task(_bg_auto_source_job, job.id)
    return job


@router.post("/analyze-jd", response_model=JDAnalysisResult)
async def analyze_jd_text(raw_jd: str, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Parse a JD string and return extracted fields (rules-based; does not save)."""
    parsed = analyze_jd(raw_jd)
    await _bank_jd(db, title=parsed.title, raw_text=raw_jd, source="PASTE")
    return parsed


@router.post("/analyze-jd-file", response_model=JDAnalysisResult)
async def analyze_jd_file(file: UploadFile = File(...), db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Upload a JD file (PDF / DOC / DOCX / TXT), extract its text, and return the
    parsed job fields for the recruiter to review (does NOT create the job)."""
    import io

    filename = (file.filename or "").lower()
    ext = filename.rsplit(".", 1)[-1] if "." in filename else ""
    if ext not in ("pdf", "doc", "docx", "txt"):
        raise HTTPException(status_code=400,
                            detail="Unsupported file type. Please upload a PDF, DOC, DOCX or TXT file.")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="That file is empty — please choose a file with the job description in it.")
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="That file is too large (over 5 MB). Please upload a smaller file.")

    # A "something.docx" that is really an old binary Word file (OLE magic bytes
    # instead of a zip) is common — Word's "Save As" dialog and WhatsApp forwards
    # both produce them. Route it down the .doc path instead of failing.
    if ext == "docx" and content[:4] == b"\xd0\xcf\x11\xe0":
        ext = "doc"

    text = ""
    try:
        if ext == "txt":
            text = content.decode("utf-8", errors="ignore")
        elif ext == "pdf":
            from pypdf import PdfReader
            reader = PdfReader(io.BytesIO(content))
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
        elif ext == "docx":
            import docx
            doc = docx.Document(io.BytesIO(content))
            parts = [p.text for p in doc.paragraphs]
            # JDs are very often laid out in tables — read those too.
            for table in doc.tables:
                for row in table.rows:
                    parts.append("\t".join(cell.text for cell in row.cells))
            text = "\n".join(parts)
        elif ext == "doc":
            # Old binary .doc — no reliable pure-Python parser; best-effort, else ask for PDF/DOCX.
            text = "".join(ch for ch in content.decode("latin-1", errors="ignore") if ch.isprintable() or ch in "\n\r\t ")
    except ImportError as exc:
        logger.error("JD file extraction missing library (%s): %s", ext, exc)
        raise HTTPException(status_code=500,
                            detail="The server is missing its document-reading library — please tell the administrator (pip install -r requirements.txt).")
    except Exception as exc:
        logger.warning("JD file extraction failed (%s): %s", ext, exc)
        raise HTTPException(status_code=422,
                            detail="Couldn't read text from this file — it may be corrupt or password-protected. Try re-saving it as a PDF or DOCX.")

    if len((text or "").strip()) < 20:
        raise HTTPException(status_code=422,
                            detail=("Couldn't find readable text in this file."
                                    + (" Old .doc files often don't read well — please save it as PDF or DOCX and try again." if ext == "doc" else "")))

    parsed = analyze_jd(text)
    parsed.raw_jd = text
    await _bank_jd(db, title=parsed.title, raw_text=text, source="UPLOAD")
    return parsed


@router.post("/from-jd", response_model=JobRead, status_code=status.HTTP_201_CREATED)
async def create_job_from_jd(raw_jd: str, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Analyze JD text and immediately create + save a job record."""
    parsed = analyze_jd(raw_jd)
    job = Job(
        title=parsed.title or "Untitled Role",
        raw_jd=raw_jd,
        skills=parsed.skills,
        experience_min=parsed.experience_min,
        experience_max=parsed.experience_max,
        salary_min=parsed.salary_min,
        salary_max=parsed.salary_max,
        location=parsed.location,
        notice_period_days=parsed.notice_period_days,
        education=parsed.education,
        job_type=parsed.job_type,
        description=parsed.description,
        fresher_allowed=parsed.fresher_allowed,
    )
    db.add(job)
    await db.flush()
    await _bank_jd(db, title=job.title, raw_text=raw_jd, source="PASTE", job_id=job.id)
    await _auto_import_candidates_for_job(job, db)
    return job


@router.post("/create-with-auto-source", status_code=status.HTTP_201_CREATED)
async def create_job_with_auto_source(payload: JobCreate, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Create a job, then automatically import matching local candidates.
    
    Uses only location and job-title matching. No scoring module is used.
    """
    job = Job(**payload.model_dump())
    db.add(job)
    await db.flush()
    await _bank_jd(db, title=job.title, raw_text=job.raw_jd, source="PASTE", job_id=job.id)
    shortlisted_candidates = await _auto_import_candidates_for_job(job, db)

    return {
        "job": {
            "id": job.id,
            "title": job.title,
            "company": job.company,
            "skills": job.skills,
            "experience_min": job.experience_min,
            "experience_max": job.experience_max,
            "salary_min": job.salary_min,
            "salary_max": job.salary_max,
            "location": job.location,
            "description": job.description,
            "status": job.status.value if hasattr(job.status, "value") else job.status,
        },
        "total_shortlisted": len(shortlisted_candidates),
        "shortlisted_candidates": shortlisted_candidates,
    }





@router.get("", response_model=list[JobRead])
async def list_jobs(
    status: Optional[str] = None,
    active_only: Optional[bool] = None,
    skip: int = 0,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    query = select(Job).offset(skip).limit(limit).order_by(Job.created_at.desc())
    if active_only is True:
        query = query.where(Job.status == JobStatus.ACTIVE)
    elif active_only is False:
        query = query.where(Job.status != JobStatus.ACTIVE)
    elif status:
        query = query.where(Job.status == status)
    result = await db.execute(query)
    return result.scalars().all()


@router.get("/{job_id}", response_model=JobDetailRead)
async def get_job(job_id: int, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(get_current_user)):
    job = await _get_or_404(job_id, db)
    return job


@router.patch("/{job_id}", response_model=JobRead)
async def update_job(
    job_id: int, payload: JobUpdate, background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Update job fields.

    When fields that affect candidate matching change (title / description / skills /
    location / experience), kick off a background Apna re-source so new keywords
    derived from the updated JD start producing candidates within seconds — the
    same system logic that runs on job creation.
    """
    job = await _get_or_404(job_id, db)
    old_status = job.status
    # Snapshot keyword-affecting fields BEFORE applying the patch so we can detect
    # whether the JD changed enough to warrant re-sourcing.
    sourcing_signature_before = (
        (job.title or "").strip().lower(),
        (job.description or "").strip().lower(),
        tuple(sorted((s or "").strip().lower() for s in (job.skills or []))),
        (job.location or "").strip().lower(),
    )

    updates = payload.model_dump(exclude_unset=True)
    new_status = updates.get("status")
    for field, value in updates.items():
        if field == "status":
            continue
        setattr(job, field, value)

    # A JD was added/replaced → extract structured fields from it, filling ONLY
    # blanks. HR-entered values (including ones set in this same request) are
    # never overwritten — the JD is a fallback, not an authority.
    if updates.get("raw_jd"):
        parsed = analyze_jd(updates["raw_jd"])
        for f in ("salary_min", "salary_max", "experience_min", "experience_max",
                  "location", "education", "job_type", "fresher_allowed"):
            current = getattr(job, f)
            blank = current is None or (isinstance(current, str) and not current.strip())
            extracted = getattr(parsed, f)
            if blank and extracted is not None:
                setattr(job, f, extracted)
        if not (job.skills or []) and parsed.skills:
            job.skills = parsed.skills
    if new_status and new_status != old_status:
        from app.models.job import DeactivationReason
        if new_status == JobStatus.ACTIVE:
            job.activate()
        elif new_status == JobStatus.PAUSED:
            job.deactivate(DeactivationReason.PAUSED)
        elif new_status == JobStatus.CLOSED:
            job.deactivate(DeactivationReason.CLOSED)

    sourcing_signature_after = (
        (job.title or "").strip().lower(),
        (job.description or "").strip().lower(),
        tuple(sorted((s or "").strip().lower() for s in (job.skills or []))),
        (job.location or "").strip().lower(),
    )
    if (sourcing_signature_before != sourcing_signature_after
            and job.status == JobStatus.ACTIVE):
        logger.info(
            "Job %d (%s) JD-affecting fields changed — kicking off background re-source",
            job.id, job.title,
        )
        background_tasks.add_task(_bg_auto_source_job, job.id)

    return job


@router.get("/{job_id}/keyword-preview")
async def keyword_preview(job_id: int, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(get_current_user)):
    """Preview the search keywords the system will extract from this job's JD.

    Lets the UI show recruiters EXACTLY what will be sent to Apna before they
    save — so they can adjust the title/skills/JD if the auto-extraction misses
    the role phrase they want.
    """
    from app.services.sourcing import jd_to_search_keywords
    job = await _get_or_404(job_id, db)
    raw_loc = job.location or ""
    city_only = raw_loc.split(",")[0].strip() or None
    keywords = jd_to_search_keywords(job.title, job.description, job.skills)
    return {
        "keywords": keywords,
        "city": city_only,
        "skills": (job.skills or [])[:2],
        "title": job.title,
    }


@router.post("/{job_id}/toggle-active", response_model=JobRead)
async def toggle_active(job_id: int, payload: ToggleActiveRequest, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Toggle a job between Active and Non-Active.

    When deactivating, a reason is required (PAUSED, CLOSED, TESTING,
    NO_LONGER_NEEDED). When activating, reason is ignored.

    Business impact:
    - Non-Active jobs are excluded from automated sourcing cycles.
    - No new outreach messages are sent for Non-Active jobs.
    - The daily plan and orchestrator ignore Non-Active jobs.
    - Existing in-progress conversations are NOT interrupted.
    """
    from app.models.job import DeactivationReason

    job = await _get_or_404(job_id, db)

    if payload.active:
        if job.is_active:
            raise HTTPException(status_code=409, detail="Job is already active.")
        job.activate()
        logger.info("Job %d (%s) activated", job.id, job.title)
    else:
        if not job.is_active:
            raise HTTPException(
                status_code=409,
                detail=f"Job is already non-active (reason: {job.deactivation_reason or job.status.value}).",
            )
        if not payload.reason:
            raise HTTPException(
                status_code=422,
                detail="A reason is required when deactivating a job. Choose one of: PAUSED, CLOSED, TESTING, NO_LONGER_NEEDED.",
            )
        job.deactivate(payload.reason)
        logger.info("Job %d (%s) deactivated — reason: %s", job.id, job.title, payload.reason.value)

    return job


@router.post("/{job_id}/archive", response_model=JobRead)
async def archive_job(job_id: int, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Archive a job: mark it CLOSED and hide it from active lists. Reversible,
    keeps all candidates/history. This is the safe alternative to deleting a job
    that already has applicants."""
    from app.models.job import DeactivationReason
    job = await _get_or_404(job_id, db)
    job.deactivate(DeactivationReason.CLOSED)
    return job


@router.post("/{job_id}/reopen", response_model=JobRead)
async def reopen_job(job_id: int, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Re-activate an archived/paused job."""
    job = await _get_or_404(job_id, db)
    job.activate()
    return job


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_job(job_id: int, force: bool = False, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "HR_MANAGER"))):
    """Delete a job. Guarded: if the job has any candidates/applications, deletion
    is refused (409) and the recruiter is told to archive instead — unless force=true.

    When deletion proceeds, every dependent row (shortlist, outreach, interviews,
    conversations) is removed first in the same transaction, so the delete can never
    leave orphans or hit a foreign-key violation (which previously 500'd on Postgres)."""
    from sqlalchemy import delete as sa_delete, func
    from sqlalchemy.exc import IntegrityError
    from app.models.shortlist import ShortlistEntry
    from app.models.outreach import OutreachLog
    from app.models.interview import Interview
    from app.models.conversation import Conversation
    from app.models.jd_doc import JDDoc

    job = await _get_or_404(job_id, db)

    app_count = (await db.execute(
        select(func.count()).select_from(ShortlistEntry).where(ShortlistEntry.job_id == job_id)
    )).scalar_one()

    if app_count and not force:
        raise HTTPException(
            status_code=409,
            detail=(f"This job has {app_count} candidate(s) attached. Archive it instead to keep "
                    f"their history, or delete with force=true to permanently remove the job and "
                    f"all {app_count} of its candidate records."),
        )

    # Safe to remove: clear EVERY table that references jobs.id, then the job.
    # This list must include all FK("jobs.id") models — a missing one would raise
    # a ForeignKeyViolation at commit (in the get_db dependency, after this returns),
    # which surfaces as an uncatchable 500. So we also flush() here to make any such
    # violation happen INSIDE the endpoint, where it converts to a clean 409.
    # wa_queue was missing (pending messages dangled/500'd on delete); resume_docs
    # and the credit-event audit are DETACHED (job_id nulled) not deleted — a
    # resume and a real credit spend outlive the job (fixed 2026-07-15).
    from sqlalchemy import update as sa_update
    from app.models.wa_queue import WAQueue
    from app.models.resume_doc import ResumeDoc
    from app.models.naukri_credit_event import NaukriCreditEvent
    # conversation_event + wa_queue.conversation_id FK into conversation —
    # clear those references first or the Conversation delete violates FKs.
    from app.services.conversation_policy import purge_conversation_refs
    conv_ids = [row[0] for row in (await db.execute(
        select(Conversation.id).where(Conversation.job_id == job_id)
    )).all()]
    await purge_conversation_refs(db, conv_ids)
    for Model in (ShortlistEntry, OutreachLog, Interview, Conversation, JDDoc, WAQueue):
        await db.execute(sa_delete(Model).where(Model.job_id == job_id))
    for Model in (ResumeDoc, NaukriCreditEvent):
        await db.execute(
            sa_update(Model).where(Model.job_id == job_id).values(job_id=None))
    await db.delete(job)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail=("This job is still linked to other records and can't be deleted right now. "
                    "Please archive it instead to keep its history."),
        )


@router.post("/{job_id}/source", summary="Trigger candidate sourcing for a job")
async def trigger_sourcing(job_id: int, outreach: Optional[bool] = None, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Search Apna, unlock/save a small candidate batch, and auto-send WhatsApp."""
    from app.services.app_settings import get_setting
    from app.adapters.apna import token_is_expired, expired_token_message

    job = await _get_or_404(job_id, db)

    # Fast-fail with a clear message before wasting a round-trip to Apna
    try:
        token = await get_setting(db, "apna_token")
    except Exception:
        token = None

    if not token:
        return {
            "sourced": 0, "approached": 0, "job_id": job_id,
            "diagnostic": "no_token",
            "message": (
                "No Apna token found. Open the Import page → Apna section → "
                "click 'Setup connection' to log in and save your token."
            ),
        }

    if token_is_expired(token):
        return {
            "sourced": 0, "approached": 0, "job_id": job_id,
            "diagnostic": "token_expired",
            "message": expired_token_message(token),
        }

    # ── Step 1: Source from Apna ONLY ─────────────────────────────────────────
    # The "⚡ Apna" button is Apna-only by contract — it must NOT fan out to
    # Naukri/LinkedIn/etc. Location starts with the job city, then broadens only
    # after zero results; the import rules still block clear outstation matches.
    apna_batch_limit = 10
    entries, src_diag = await source_candidates_for_job_live_import_with_retry(
        job,
        db,
        limit=apna_batch_limit,
        max_attempts=1,
        portals={"APNA"},
        broaden_location=False,
        allow_no_contact_pipeline=True,
        allow_rule_review_pipeline=True,
        unlock_limit=apna_batch_limit,
    )
    logger.info(
        "Source result for job %d: %d candidates | %s",
        job_id, len(entries), src_diag.get("detail", ""),
    )
    skipped_reasons = src_diag.get("skipped_by_reason") or {}
    if (
        not entries
        and int(src_diag.get("apna_total_found") or 0) > 0
        and int(skipped_reasons.get("CONTACT_NOT_AVAILABLE") or 0) > 0
    ):
        try:
            preview = await preview_grouped_candidates(job, db, portals={"APNA"}, per_portal=apna_batch_limit)
            apna_preview = (preview.get("groups") or {}).get("APNA") or []
            preview_raw = [_raw_candidate_from_grouped_preview(c) for c in apna_preview]
            if preview_raw:
                entries = await ingest_raw_candidates(preview_raw, job=job, db=db)
                src_diag["review_imported_from_preview"] = len(entries)
                logger.info(
                    "Apna locked-contact fallback saved %d candidate(s) for job %d",
                    len(entries), job_id,
                )
        except Exception as exc:
            src_diag["review_import_error"] = str(exc)[:250]
            logger.warning("Apna locked-contact fallback failed for job %d: %s", job_id, exc)

    # ── Step 2: Approach every reachable candidate we just found ───────────────
    # The job-list "Apna" button is an execution action, not a review queue:
    # reachable, rule-eligible candidates should be contacted by the system.
    # Keep the centralized safety gates (active job, contact, location, salary,
    # experience, relevance) and request WhatsApp directly so messages queue to
    # the local bridge instead of waiting for HR to click "Send".
    approach_result: dict = {"sent": 0, "contacted": 0, "channel": "WHATSAPP"}
    blocked_before_send: dict[str, int] = {}
    entries_to_contact = []
    for entry in entries:
        outcome = ((entry.score_breakdown or {}).get("rules") or {}).get("outcome")
        if outcome in {"NOT_ELIGIBLE", "JOB_CONFIG_INCOMPLETE"}:
            blocked_before_send[outcome] = blocked_before_send.get(outcome, 0) + 1
        else:
            entries_to_contact.append(entry)
    if entries_to_contact and outreach is not False:
        try:
            from app.models.outreach import OutreachChannel
            from app.models.shortlist import ShortlistStatus
            from app.services.auto_outreach import contact_job_entries
            from app.config import get_settings as _get_settings

            approach_result = await contact_job_entries(
                db,
                job,
                entries_to_contact,
                channel=OutreachChannel.WHATSAPP,
                statuses=(ShortlistStatus.SHORTLISTED, ShortlistStatus.PENDING),
                require_active_job=True,
                require_phone=True,
                require_location_match=True,
                enforce_eligibility=False,
                limit=_get_settings().max_outreach_per_run,
            )
        except Exception as exc:
            logger.error("Auto-WhatsApp after Apna sourcing failed for job %d: %s", job_id, exc)
            approach_result = {"sent": 0, "contacted": 0, "channel": "WHATSAPP", "error": str(exc)[:200]}

    await db.commit()

    # ── Build user-facing message ───────────────────────────────────────────────
    approached = int(approach_result.get("contacted") or 0)
    unreachable = int(approach_result.get("skipped_unreachable") or 0)
    no_phone = int(approach_result.get("skipped_no_phone") or 0)
    channel_used = approach_result.get("channel") or "WHATSAPP"
    resumes_saved = int(approach_result.get("resumes_saved") or 0)
    blocked = approach_result.get("blocked") or {}
    for reason, count in blocked_before_send.items():
        blocked[reason] = int(blocked.get(reason) or 0) + count
    skipped_location = int(approach_result.get("skipped_location_mismatch") or 0)
    blocked_total = sum(int(n or 0) for n in blocked.values())

    if entries:
        from app.models.candidate import Candidate
        candidate_ids = [entry.candidate_id for entry in entries if entry.candidate_id]
        phone_available = 0
        if candidate_ids:
            candidates = (
                await db.execute(select(Candidate).where(Candidate.id.in_(candidate_ids)))
            ).scalars().all()
            phone_available = sum(1 for candidate in candidates if candidate.phone or candidate.whatsapp)
        if approached:
            message = (
                f"Added {len(entries)} Apna candidate(s) and sent WhatsApp outreach to {approached}. "
                f"Phone numbers available: {phone_available}/{len(entries)}."
                + (f" {resumes_saved} resume(s) saved to Resume Bank." if resumes_saved else "")
                + (f" {no_phone} skipped (no phone)." if no_phone else "")
                + (f" {skipped_location} skipped (location mismatch)." if skipped_location else "")
                + (f" {blocked_total} held for review." if blocked_total else "")
            )
        else:
            reason = (
                f"{blocked_total} held for review ({', '.join(blocked.keys())})" if blocked_total
                else f"{no_phone} had no phone after unlock" if no_phone
                else f"{unreachable} had no usable contact info" if unreachable
                else "all already contacted previously or no new eligible candidates"
            )
            message = (
                f"Added {len(entries)} Apna candidate(s), but sent WhatsApp to 0: {reason}. "
                f"Phone numbers available: {phone_available}/{len(entries)}."
            )
    elif False:
        message = (
            f"Found {len(entries)} candidates but none could be approached — "
            f"{no_phone} had no phone after unlock, {unreachable} had no contact info. "
            "Check Apna unlock credits or wait for contacts to be available."
        )
    else:
        apna_found = int(src_diag.get("apna_total_found") or 0)
        if apna_found:
            detail = (src_diag.get("detail") or "").strip()
            message = (
                f"Apna returned profiles, but none could be saved into this job batch."
                + (f" {detail}" if detail else "")
            )
        else:
            message = (
                f"No candidates found after {src_diag['attempts']} attempts. "
                f"{src_diag.get('detail', '')}"
            )

    return {
        "sourced": len(entries),
        "approached": approached,
        "skipped_unreachable": unreachable,
        "skipped_no_phone": no_phone,
        "blocked": blocked,
        "channel": channel_used,
        "resumes_saved": resumes_saved,
        "job_id": job_id,
        "message": message,
        "source_diagnostic": src_diag,
        "approach_diagnostic": approach_result,
    }


_VALID_PORTALS = {"APNA", "NAUKRI"}


def _raw_candidate_from_grouped_preview(data: dict):
    from app.adapters.base import RawCandidate
    from app.models.candidate import CandidateSource

    source_name = str(data.get("source") or "MANUAL").upper()
    try:
        source = CandidateSource(source_name)
    except ValueError:
        source = CandidateSource.MANUAL

    return RawCandidate(
        name=str(data.get("name") or "").strip(),
        source=source,
        email=data.get("email") or None,
        phone=data.get("phone") or None,
        whatsapp=data.get("phone") or None,
        skills=data.get("skills") or [],
        experience_years=data.get("experience_years"),
        expected_salary=data.get("expected_salary"),
        location=data.get("location") or None,
        current_employer=data.get("current_employer") or None,
        current_role=data.get("current_role") or None,
        raw_profile=data.get("match_reason") or None,
        resume_url=data.get("profile_url") or None,
        source_ref=data.get("source_ref") or data.get("profile_url") or None,
    )


@router.post("/{job_id}/source-grouped", summary="Strict per-portal grouped candidate preview (read-only)")
async def source_grouped(
    job_id: int,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Search each SELECTED portal independently and return up to N candidates PER
    portal as separate groups (never merged, never cross-filled). Read-only — saves
    nothing, sends no outreach. Body: {"portals": ["APNA","NAUKRI"], "per_portal": 5}.

    Strict portal selection (only the portals you pass are searched) and strict
    location validation (outstation candidates rejected)."""
    job = await _get_or_404(job_id, db)
    raw_portals = payload.get("portals") or []
    portals = {str(p).upper() for p in raw_portals} & _VALID_PORTALS
    if not portals:
        raise HTTPException(
            status_code=422,
            detail=f"Select at least one valid portal from {sorted(_VALID_PORTALS)}.",
        )
    per_portal = max(1, min(int(payload.get("per_portal") or 5), 20))
    result = await preview_grouped_candidates(job, db, portals=portals, per_portal=per_portal)
    return {
        "job_id": job_id,
        "job_location": job.location,
        "groups": result["groups"],
        "diagnostic": result["diagnostic"],
    }


@router.post("/{job_id}/source-grouped/import", summary="Add one grouped-preview candidate to this job pipeline")
async def import_grouped_candidate(
    job_id: int,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Manual import for the Find Candidates preview.

    This intentionally saves only the selected candidate and does not send
    outreach. Locked/no-contact portal profiles can still be kept in the
    pipeline for HR review and later enrichment.
    """
    from app.adapters.base import RawCandidate
    from app.models.candidate import CandidateSource

    job = await _get_or_404(job_id, db)
    data = payload.get("candidate") or {}
    name = str(data.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="Candidate name is required.")

    source_name = str(data.get("source") or "MANUAL").upper()
    try:
        source = CandidateSource(source_name)
    except ValueError:
        source = CandidateSource.MANUAL

    raw = RawCandidate(
        name=name,
        source=source,
        email=data.get("email") or None,
        phone=data.get("phone") or None,
        whatsapp=data.get("phone") or None,
        skills=data.get("skills") or [],
        experience_years=data.get("experience_years"),
        expected_salary=data.get("expected_salary"),
        location=data.get("location") or None,
        current_employer=data.get("current_employer") or None,
        current_role=data.get("current_role") or None,
        raw_profile=data.get("match_reason") or None,
        resume_url=data.get("profile_url") or None,
        source_ref=data.get("source_ref") or data.get("profile_url") or None,
    )

    entries = await ingest_raw_candidates([raw], job=job, db=db)
    await db.commit()
    if not entries:
        raise HTTPException(status_code=500, detail="Candidate could not be added to pipeline.")

    entry = entries[0]
    return {
        "job_id": job.id,
        "entry_id": entry.id,
        "candidate_id": entry.candidate_id,
        "status": entry.status.value,
        "score": entry.score,
        "candidate": {"name": name, "source": source.value},
        "message": f"Added {name} to pipeline.",
    }


@router.post("/{job_id}/source-mixed", summary="Source recent (7/15-day) top-5 best-fit candidates and auto-approach them")
async def trigger_mixed_sourcing(job_id: int, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """RECENT-TOP flow: from BOTH Apna and Naukri, pull candidates active in the last
    7-15 days, rank each portal's pool against the JD, keep the TOP 5 best-fit per portal,
    unlock contacts for ONLY those top picks (Apna in-search + Naukri via relay — so at
    most ~5 Naukri views, NOT the whole pool), and AUTO-APPROACH the reachable best-fit
    ones (WhatsApp when a phone unlocks, else email). Quota is spent only on the handful
    we actually message. If Naukri quota runs out, flip approach=False for quota-safe
    shortlist-only sourcing (contacts then load on explicit "Get contact" clicks)."""
    job = await _get_or_404(job_id, db)

    entries, diag = await source_recent_top_candidates(job, db, pool=20, top_n=5, approach=True)
    await db.commit()

    apna_n      = diag.get("apna_found", 0)
    naukri_n    = diag.get("naukri_found", 0)
    apna_top    = diag.get("apna_top", 0)
    naukri_top  = diag.get("naukri_top", 0)
    naukri_err  = diag.get("naukri_error")
    contacts    = diag.get("contacts_fetched", 0)
    approached  = diag.get("approached", 0)
    appr        = diag.get("approach_diagnostic", {}) or {}
    channel     = appr.get("channel", "?")
    no_phone    = appr.get("skipped_no_phone", 0)
    blocked     = appr.get("blocked") or {}
    blocked_total = sum(int(n or 0) for n in blocked.values())
    resumes_saved = appr.get("resumes_saved", 0)

    if naukri_err == "relay_not_running":
        note = " ⚠️ Naukri relay band hai — relay_service.bat chalu karo (login pe auto-start hota hai)."
    elif naukri_err:
        note = f" ⚠️ Naukri: {str(naukri_err)[:120]}"
    else:
        note = ""
    # Apna silently skips itself when its token is missing/expired — say it LOUDLY
    # here, or "0 Apna candidates" looks like an empty market (2026-07-09: token had
    # been expired for 3 days and nobody knew).
    try:
        from app.services.app_settings import get_setting
        from app.adapters.apna import token_is_expired
        _apna_tok = await get_setting(db, "apna_token")
        if not _apna_tok:
            note += (" ⚠️ Apna token saved nahi hai — Chrome me employer.apna.co kholo "
                     "(Kairos extension token auto-save karega).")
        elif token_is_expired(_apna_tok):
            note += (" ⚠️ Apna token EXPIRE ho gaya hai — Chrome me employer.apna.co "
                     "khol ke login karo, extension fresh token auto-save kar dega.")
    except Exception:
        pass
    outstation = diag.get("outstation_saved_for_review", 0)
    if outstation:
        note += (f" {outstation} outstation candidate(s) alag 'Location Mismatch' "
                 f"section me rakhe — auto-contact NAHI kiya.")

    if entries and approached > 0:
        message = (
            f"Last 7 & 15 days top best-fit: Naukri {naukri_top}/{naukri_n}, Apna {apna_top}/{apna_n}. "
            f"Approached {approached} via {channel} ({contacts} Naukri contacts unlocked)."
            + (f" {resumes_saved} resume(s) saved to Resume Bank." if resumes_saved else "")
            + (f" {no_phone} skipped (no phone)." if no_phone else "")
            + note
        )
    elif entries:
        reason = (f"{blocked_total} held for HR review ({', '.join(blocked.keys())})" if blocked_total
                  else f"{no_phone} had no phone after unlock" if no_phone
                  else "all already contacted previously (no duplicate messages)")
        message = (
            f"Last 7 & 15 days top best-fit saved: Naukri {naukri_top}/{naukri_n}, Apna {apna_top}/{apna_n}. "
            f"Approached 0 — {reason}."
            + note
        )
    else:
        message = (
            f"Koi recent candidate nahi mila. Naukri: {naukri_n}, Apna: {apna_n}."
            + note
            + " Job skills broaden karke dekho, ya relay/Naukri login check karo."
        )

    return {
        "sourced": len(entries),
        "approached": approached,
        "channel": channel,
        "job_id": job_id,
        "message": message,
        "apna_found": apna_n,
        "naukri_found": naukri_n,
        "apna_top": apna_top,
        "naukri_top": naukri_top,
        "naukri_contacts_fetched": contacts,
        "resumes_saved": resumes_saved,
        "naukri_error": naukri_err,
        "active_in_days": diag.get("active_in_days", [7, 15]),
        "source_diagnostic": diag,
    }


@router.get("/{job_id}/outreach-status", summary="Diagnostic: why candidates were/weren't approached")
async def outreach_status(job_id: int, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(get_current_user)):
    """Returns a per-candidate breakdown for this job — who was contacted, who was
    skipped and why, and the current Apna token status. Use this to debug zero results."""
    from app.models.shortlist import ShortlistEntry
    from app.models.candidate import Candidate
    from app.models.outreach import OutreachLog
    from app.services.data_quality import is_reachable
    from app.services.app_settings import get_setting
    from app.adapters.apna import token_is_expired
    from app.utils.phone import normalize_indian_mobile
    from sqlalchemy import desc

    job = await _get_or_404(job_id, db)

    # Token status
    try:
        token = await get_setting(db, "apna_token")
    except Exception:
        token = None
    token_status = (
        "no_token" if not token
        else "expired" if token_is_expired(token)
        else "ok"
    )

    # All shortlist entries for this job
    rows = (await db.execute(
        select(ShortlistEntry).where(ShortlistEntry.job_id == job_id)
    )).scalars().all()

    # Recent outreach logs for this job (last 50)
    logs = (await db.execute(
        select(OutreachLog)
        .where(OutreachLog.job_id == job_id)
        .order_by(desc(OutreachLog.sent_at))
        .limit(50)
    )).scalars().all()
    log_by_cand = {}
    for lg in logs:
        log_by_cand.setdefault(lg.candidate_id, []).append(lg)

    candidates_detail = []
    for entry in rows:
        c = await db.get(Candidate, entry.candidate_id)
        if not c:
            continue
        valid_phone = normalize_indian_mobile(c.whatsapp or c.phone or "")
        reachable = is_reachable(c)
        skip_reason = None
        if not reachable:
            parts = []
            if not c.email:
                parts.append("no email")
            if not valid_phone:
                parts.append(f"no valid phone (raw: {(c.phone or c.whatsapp or 'none')!r})")
            skip_reason = "; ".join(parts) or "unknown"

        cand_logs = log_by_cand.get(c.id, [])
        candidates_detail.append({
            "candidate_id": c.id,
            "name": c.name,
            "status": entry.status.value,
            "reachable": reachable,
            "skip_reason": skip_reason,
            "email": c.email,
            "phone": c.phone,
            "valid_phone": valid_phone,
            "outreach_attempts": len(cand_logs),
            "last_outreach": {
                "channel": cand_logs[0].channel.value if cand_logs else None,
                "status": cand_logs[0].status.value if cand_logs else None,
                "error": cand_logs[0].error_detail if cand_logs else None,
                "sent_at": cand_logs[0].sent_at.isoformat() if cand_logs and cand_logs[0].sent_at else None,
            } if cand_logs else None,
        })

    reachable_count = sum(1 for d in candidates_detail if d["reachable"])
    contacted_count = sum(1 for d in candidates_detail if d["status"] in ("CONTACTED", "INTERESTED", "INTERVIEW_SCHEDULED", "HIRED"))

    return {
        "job_id": job_id,
        "job_title": job.title,
        "token_status": token_status,
        "total_in_pipeline": len(candidates_detail),
        "reachable": reachable_count,
        "unreachable": len(candidates_detail) - reachable_count,
        "contacted": contacted_count,
        "candidates": candidates_detail,
    }


@router.get("/{job_id}/source-debug", summary="Debug: show raw Apna API response for this job's keywords")
async def source_debug(job_id: int, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(get_current_user)):
    """Shows exactly what Apna returns for this job's keywords so you can diagnose
    why the Source button finds 0 candidates. Returns the raw response, keyword
    list, location used, and how many candidates were extracted."""
    from app.services.app_settings import get_setting
    from app.adapters.apna import ApnaAdapter, _extract_live, _extract_total, token_is_expired
    from app.services.sourcing import _portal_keywords_for_job, job_title_search_terms

    job = await _get_or_404(job_id, db)

    try:
        token = await get_setting(db, "apna_token")
        org_id = await get_setting(db, "apna_org_id") or "2012727"
    except Exception as exc:
        return {"error": f"Could not read token from DB: {exc}"}

    if not token:
        return {"error": "No Apna token saved — go to Import page → Apna → Setup connection"}

    if token_is_expired(token):
        return {"error": "Apna token is expired — refresh it on the Import page"}

    all_kw = _portal_keywords_for_job(job)
    title_kw = job_title_search_terms(job.title)
    raw_loc = job.location or ""
    city_only = raw_loc.split(",")[0].strip() or None

    adapter = ApnaAdapter(token=token, org_id=org_id)

    attempts_log = []
    for label, kw, loc in [
        ("title_kw + city", title_kw or all_kw[:3], city_only),
        ("all_kw[:5] + city", all_kw[:5], city_only),
        ("title_kw, no location", title_kw or all_kw[:3], None),
    ]:
        try:
            raw_data = await adapter.search_raw(keywords=kw, location=loc, page=1, size=10)
            candidates_raw = _extract_live(raw_data)
            total = _extract_total(raw_data)
            attempts_log.append({
                "label": label,
                "keywords": kw,
                "location": loc,
                "total_apna_says": total,
                "extracted_count": len(candidates_raw),
                "first_candidate_keys": list(candidates_raw[0].keys())[:15] if candidates_raw else [],
                "first_candidate_sample": {
                    k: candidates_raw[0].get(k)
                    for k in ("fullName", "name", "candidateName", "location", "currentCity", "totalExperienceInYears", "skills")
                } if candidates_raw else {},
                "raw_response_snippet": str(raw_data)[:1000],
            })
        except Exception as exc:
            attempts_log.append({
                "label": label,
                "keywords": kw,
                "location": loc,
                "error": str(exc),
            })

    return {
        "job_id": job_id,
        "job_title": job.title,
        "job_location": job.location,
        "city_only_sent_to_apna": city_only,
        "all_keywords_generated": all_kw,
        "title_keywords": title_kw,
        "org_id": org_id,
        "attempts": attempts_log,
    }


@router.post("/{job_id}/contact-all", summary="Contact all reachable, not-yet-contacted candidates for a job")
@locked_job("outreach")
async def contact_all_for_job(
    job_id: int,
    include_pending: bool = True,
    include_paused: bool = False,
    include_outstation: bool = False,
    limit: int = 0,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Send initial outreach to reachable, not-yet-contacted SHORTLISTED candidates
    for this job, on the live channel (WhatsApp if connected, else email).

    Safe by default: only human-approved (SHORTLISTED) candidates on an ACTIVE job
    are contacted, and — for an on-site job — only local/nearby/willing-to-relocate
    ones. Set ``include_pending=true`` to also message AI-suggested (PENDING)
    candidates, ``include_paused=true`` to override the paused-job guard, and
    ``include_outstation=true`` to also message outstation / location-missing
    candidates. Idempotent — anyone already contacted or unreachable is skipped."""
    from app.models.outreach import OutreachChannel
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.services.auto_outreach import (
        contact_job_entries, _DEFAULT_BULK_STATUSES, _ALL_OPEN_STATUSES,
    )

    job = await _get_or_404(job_id, db)
    statuses = _ALL_OPEN_STATUSES if include_pending else _DEFAULT_BULK_STATUSES
    entries = (await db.execute(
        select(ShortlistEntry).where(
            ShortlistEntry.job_id == job_id,
            ShortlistEntry.status.in_(list(statuses)),
        )
    )).scalars().all()
    res = await contact_job_entries(
        db, job, entries, statuses=statuses, require_active_job=not include_paused,
        require_location_match=not include_outstation,
        channel=OutreachChannel.WHATSAPP,
        require_phone=True,
        enforce_eligibility=False,
        limit=limit,
    )
    if res.get("skipped_inactive_job"):
        res["message"] = (
            f"This job is {job.status.value if hasattr(job.status,'value') else job.status} — "
            "nobody was contacted. Reopen the job (or pass include_paused) to contact its candidates."
        )
    return res


async def _job_entries_and_candidates(job_id: int, db: AsyncSession):
    """Load every shortlist entry for a job plus the matching candidate rows."""
    from app.models.shortlist import ShortlistEntry
    from app.models.candidate import Candidate
    from app.services.scoring import score_candidate

    er = await db.execute(
        select(ShortlistEntry).where(ShortlistEntry.job_id == job_id)
        .order_by(ShortlistEntry.score.desc())
    )
    entries = er.scalars().all()
    job = await db.get(Job, job_id)
    cand_ids = list({e.candidate_id for e in entries})
    cands: dict[int, Candidate] = {}
    if cand_ids:
        cr = await db.execute(select(Candidate).where(Candidate.id.in_(cand_ids)))
        cands = {c.id: c for c in cr.scalars().all()}

    if job is not None:
        for e in entries:
            c = cands.get(e.candidate_id)
            e.computed_score = None
            if c is not None and (e.score or 0.0) == 0.0 and (e.score_breakdown or {}).get("auto_import"):
                e.computed_score = score_candidate(
                    candidate_skills=c.skills or [],
                    candidate_experience=c.experience_years,
                    candidate_expected_salary=c.expected_salary,
                    candidate_location=c.location,
                    candidate_role=c.current_role,
                    job_title=job.title,
                    job_skills=job.skills or [],
                    job_experience_min=job.experience_min,
                    job_experience_max=job.experience_max,
                    job_salary_min=job.salary_min,
                    job_salary_max=job.salary_max,
                    job_location=job.location,
                ).total
    return entries, cands


@router.post("/{job_id}/rule-shortlist", summary="Deterministic rule evaluation for all linked candidates")
async def rule_shortlist(
    job_id: int,
    apply: bool = False,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Evaluate every candidate linked to this job with the deterministic
    two-stage rules (mandatory location+salary, then relevance). Dry-run by
    default — pass apply=true to update PENDING/SHORTLISTED/REJECTED entries
    (advanced-stage candidates are never touched). Sends nothing.
    """
    from app.services.shortlist_rules import evaluate_candidate_for_job, job_config_problems
    from app.models.shortlist import ADVANCED_STATUSES, ShortlistEntry, ShortlistStatus
    from app.models.candidate import Candidate

    job = await _get_or_404(job_id, db)
    problems = job_config_problems(job)

    entries = (await db.execute(
        select(ShortlistEntry).where(ShortlistEntry.job_id == job_id)
    )).scalars().all()
    cand_map = {}
    ids = [e.candidate_id for e in entries]
    if ids:
        cand_map = {c.id: c for c in (await db.execute(
            select(Candidate).where(Candidate.id.in_(ids)))).scalars().all()}

    outcome_status = {
        "SHORTLIST": ShortlistStatus.SHORTLISTED,
        "NOT_ELIGIBLE": ShortlistStatus.REJECTED,
        "NEEDS_REVIEW": ShortlistStatus.PENDING,
        "JOB_CONFIG_INCOMPLETE": None,   # never auto-move anyone
    }
    results, counts, applied = [], {}, 0
    for e in entries:
        c = cand_map.get(e.candidate_id)
        if not c:
            continue
        r = evaluate_candidate_for_job(c, job)
        counts[r.outcome] = counts.get(r.outcome, 0) + 1
        results.append({
            "candidate_id": c.id, "name": c.name,
            "current_status": e.status.value,
            "outcome": r.outcome, "reasons": r.reasons,
            "advanced_stage": e.status in ADVANCED_STATUSES,
        })
        if apply and e.status not in ADVANCED_STATUSES:
            target = outcome_status[r.outcome]
            bd = dict(e.score_breakdown or {})
            bd["rules"] = r.as_dict()
            e.score_breakdown = bd
            if target is not None and e.status != target:
                e._change_actor = "SYSTEM"
                e._change_reason = f"Rule evaluation v{r.rule_version}: {r.outcome}"
                e.status = target
                applied += 1
    if apply:
        await db.flush()

    return {
        "job_id": job_id, "job_title": job.title,
        "job_config_problems": problems,
        "auto_shortlist_blocked": bool(problems),
        "dry_run": not apply,
        "evaluated": len(results),
        "outcomes": counts,
        "status_changes_applied": applied if apply else 0,
        "results": results,
    }


@router.get("/{job_id}/stats", summary="Job intelligence: bands, pipeline, insights")
async def job_stats(job_id: int, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(get_current_user)):
    """For ONE job: how many strong/medium/weak matches, the pipeline breakdown,
    how many are reachable, and plain-English insights + recommended next steps."""
    from app.services.job_intelligence import (
        compute_stats, build_insights, build_recommendations, band_of, effective_score,
    )
    from app.services.data_quality import is_reachable
    from app.models.shortlist import ShortlistStatus

    job = await _get_or_404(job_id, db)
    entries, cands = await _job_entries_and_candidates(job_id, db)

    stats = compute_stats(entries, cands)

    # Action-ready tallies the recommendations need (reachability is per-candidate).
    counts = {
        "pending_strong_reachable": 0,
        "shortlisted_reachable": 0,
        "interested": 0,
    }
    for e in entries:
        c = cands.get(e.candidate_id)
        ok = is_reachable(c) if c is not None else False
        if e.status == ShortlistStatus.PENDING and ok and band_of(effective_score(e)) == "strong":
            counts["pending_strong_reachable"] += 1
        elif e.status == ShortlistStatus.SHORTLISTED and ok:
            counts["shortlisted_reachable"] += 1
        elif e.status == ShortlistStatus.INTERESTED:
            counts["interested"] += 1

    return {
        "job": {
            "id": job.id, "title": job.title, "company": job.company,
            "location": job.location, "status": job.status,
            "skills": job.skills or [],
            "experience_min": job.experience_min, "experience_max": job.experience_max,
            "salary_min": job.salary_min, "salary_max": job.salary_max,
        },
        **stats,
        "insights": build_insights(stats),
        "recommendations": build_recommendations(stats, counts),
    }


@router.get("/{job_id}/candidates", summary="Matching candidates for a job, enriched")
async def job_candidates(
    job_id: int,
    band: Optional[str] = None,            # strong | medium | weak
    status: Optional[str] = None,
    location: Optional[str] = None,        # local | nearby | relocate | outstation | missing
    reachable_only: bool = False,
    needs_contact: bool = False,
    include_closed: bool = True,
    q: Optional[str] = None,
    limit: int = 500,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    """The ranked candidate list for a job — match score, per-dimension match,
    status, last activity, and the recommended next action. Built in a handful of
    queries (no per-candidate round-trips). Every row carries a location_status
    (local/nearby/relocate/outstation/missing/any vs THIS job's city) — computed
    fresh so legacy entries saved before location tracking get it too. Filter
    with ``location=``."""
    from app.models.shortlist import ShortlistStatus
    from app.models.outreach import OutreachLog
    from app.services.data_quality import is_reachable
    from app.services.location_match import classify_candidate_for_job
    from app.services.job_intelligence import (
        band_of, effective_score, match_dimensions, recommended_action, STATUS_LABEL, CLOSED_STATUSES,
    )

    job = await _get_or_404(job_id, db)
    entries, cands = await _job_entries_and_candidates(job_id, db)

    # Latest activity per candidate for this job — one query, grouped in Python.
    last_activity: dict[int, dict] = {}
    if cands:
        olr = await db.execute(
            select(OutreachLog).where(OutreachLog.job_id == job_id)
            .order_by(OutreachLog.created_at.desc())
        )
        for o in olr.scalars().all():
            if o.candidate_id in last_activity:
                continue  # already have the most-recent one (ordered desc)
            ts = o.sent_at or o.replied_at or o.created_at
            label = {"EMAIL": "Emailed", "WHATSAPP": "WhatsApp sent"}.get(
                o.channel.value, o.channel.value.title())
            if o.status.value == "REPLIED" or o.replied_at:
                label = "Replied"
            elif o.status.value in ("FAILED", "BOUNCED"):
                label = "Message failed"
            last_activity[o.candidate_id] = {
                "ts": ts.isoformat() if ts else None, "label": label,
            }

    rows = []
    for e in entries:
        c = cands.get(e.candidate_id)
        if c is None:
            continue
        display_score = effective_score(e)
        b = band_of(display_score)
        ok = is_reachable(c)
        st = e.status
        loc_status = classify_candidate_for_job(c, job)
        if band and b != band:
            continue
        if status and st.value != status:
            continue
        if location and loc_status != location:
            continue
        if reachable_only and not ok:
            continue
        if needs_contact and (ok or st in (
            ShortlistStatus.HIRED, ShortlistStatus.REJECTED,
            ShortlistStatus.NOT_INTERESTED, ShortlistStatus.DROPPED)):
            continue
        if not include_closed and st in CLOSED_STATUSES:
            continue
        if q:
            ql = q.lower()
            hay = " ".join(filter(None, [
                c.name, c.current_role, c.current_employer, c.location,
                " ".join(c.skills or []),
            ])).lower()
            if ql not in hay:
                continue

        bd = e.score_breakdown or {}
        la = last_activity.get(c.id)
        rows.append({
            "entry_id": e.id,
            "candidate_id": c.id,
            "name": c.name,
            "score": round(display_score) if display_score is not None else None,
            "stored_score": e.score,
            "computed_score": e.computed_score if getattr(e, "computed_score", None) is not None else None,
            "band": b,
            "status": st.value,
            "status_label": STATUS_LABEL.get(st, st.value),
            "reachable": ok,
            "needs_contact": (not ok) and st not in (
                ShortlistStatus.HIRED, ShortlistStatus.REJECTED,
                ShortlistStatus.NOT_INTERESTED, ShortlistStatus.DROPPED),
            "match": match_dimensions(bd),
            "skills": c.skills or [],
            "experience_years": c.experience_years,
            "location": c.location,
            "location_status": loc_status,
            "current_role": c.current_role,
            "current_employer": c.current_employer,
            "expected_salary": c.expected_salary,
            "email": c.email,
            "phone": c.phone,
            "whatsapp": c.whatsapp,
            "source": c.source.value if c.source else None,
            "ai_strengths": bd.get("ai_strengths", []),
            "ai_concerns": bd.get("ai_concerns", []),
            "ai_reasoning": bd.get("ai_reasoning", ""),
            "last_activity": la,
            "recommended_action": recommended_action(st, display_score if display_score is not None else e.score, ok),
            "updated_at": e.updated_at.isoformat() if e.updated_at else None,
        })

    # Score order, but outstation candidates always sink below everyone else —
    # a wrong-city profile must never look like a top match for an on-site job.
    rows.sort(key=lambda r: (r["location_status"] == "outstation", -(r["score"] or 0)))
    return {"job_id": job_id, "count": len(rows), "candidates": rows[:limit]}


async def _get_or_404(job_id: int, db: AsyncSession) -> Job:
    result = await db.execute(select(Job).where(Job.id == job_id))
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail=f"Job {job_id} not found")
    return job
