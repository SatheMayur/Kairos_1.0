"""Resume Bank + JD Bank API.

Resume Bank: upload a CV, we read the text out of it and file it under the
matching candidate. JD Bank: a record of every job description that came in.
All user-facing messages are plain English (the owner is non-technical).
"""
from typing import Optional

from fastapi import APIRouter, Depends, UploadFile, File, Form, HTTPException
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, get_current_user, require_role, require_role_or_bridge
from app.security import SessionUser
from app.models.candidate import Candidate
from app.models.resume_doc import ResumeDoc
from app.models.jd_doc import JDDoc
from app.services.resume_bank import ingest_resume
from app.utils.logging import get_logger

router = APIRouter(prefix="/resumes", tags=["resume-bank"])
logger = get_logger(__name__)

_MAX_BYTES = 5 * 1024 * 1024  # 5 MB


# ── helpers ────────────────────────────────────────────────────────────────

async def store_jd(
    db: AsyncSession,
    title: Optional[str],
    raw_text: str,
    source: str,
    job_id: Optional[int] = None,
) -> Optional[JDDoc]:
    """Save a job description into the JD Bank. Returns the row, or None on failure.

    Designed to be called from job-creation flows; callers should wrap it in
    try/except so a bank failure never blocks creating the job.
    """
    if not (raw_text or "").strip():
        return None
    doc = JDDoc(
        title=(title or "Untitled Role")[:255],
        raw_text=raw_text,
        source=(source or "PASTE").upper(),
        job_id=job_id,
    )
    db.add(doc)
    await db.flush()
    return doc


# ── Resume Bank ──────────────────────────────────────────────────────────────

@router.post("/ingest")
async def ingest(
    file: UploadFile = File(...),
    source: str = Form("UPLOAD"),
    from_contact: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
    _user: SessionUser | None = Depends(require_role_or_bridge("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Upload a CV (PDF / DOC / DOCX / TXT). We read the text and file it."""
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="That file is empty — please choose a CV file.")
    if len(content) > _MAX_BYTES:
        raise HTTPException(status_code=400, detail="That file is too large (over 5 MB). Please upload a smaller file.")

    result = await ingest_resume(
        file_bytes=content,
        filename=file.filename or "resume",
        source=source or "UPLOAD",
        from_contact=from_contact,
        db=db,
    )
    if not result.get("ok"):
        reason = result.get("reason") or "Couldn't read this CV."
        if reason == "no readable text":
            reason = ("Couldn't find readable text in this file. Old .doc files often don't "
                      "read well — please save it as PDF or DOCX and try again.")
        raise HTTPException(status_code=422, detail=reason)
    return result


def _snippet(text: Optional[str], n: int = 220) -> str:
    s = " ".join((text or "").split())
    return s[:n] + ("…" if len(s) > n else "")


def _file_type(filename: Optional[str]) -> Optional[str]:
    """PDF / DOC / DOCX / TXT from the filename extension, else None."""
    if not filename or "." not in filename:
        return None
    ext = filename.rsplit(".", 1)[-1].strip().lower()
    return {"pdf": "PDF", "doc": "DOC", "docx": "DOCX", "txt": "TXT"}.get(ext)


async def _resume_job_map(db: AsyncSession, candidate_ids: list[int]) -> dict[int, dict]:
    """candidate_id → {job_id, job_title} from that candidate's most recent
    shortlist entry. Read-only derivation (no schema change): a resume inherits
    the job folder of the candidate it belongs to. Batched — no N+1.

    TODO(backend, needs approval): to let HR *reassign* a resume to a different
    job folder, ResumeDoc would need its own nullable job_id column (schema
    change + migration). Until then the folder is derived from the candidate's
    pipeline, which is correct for the vast majority of cases.
    """
    if not candidate_ids:
        return {}
    from app.models.shortlist import ShortlistEntry
    from app.models.job import Job

    rows = (await db.execute(
        select(ShortlistEntry.candidate_id, ShortlistEntry.job_id, Job.title, ShortlistEntry.created_at)
        .join(Job, Job.id == ShortlistEntry.job_id, isouter=True)
        .where(ShortlistEntry.candidate_id.in_(candidate_ids))
        .order_by(ShortlistEntry.created_at.asc())
    )).all()
    # asc() so the LAST write per candidate wins = most recent shortlist entry.
    out: dict[int, dict] = {}
    for cand_id, job_id, title, _created in rows:
        out[cand_id] = {"job_id": job_id, "job_title": title}
    return out


@router.get("")
async def list_resumes(
    q: Optional[str] = None,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    """List Resume Bank entries (newest first). `q` filters by name or text.

    Each row also carries the job folder it belongs to (`job_id`/`job_title`,
    derived from the candidate's pipeline), the original-file availability
    (`has_file`), and the `file_type` — all additive fields; existing consumers
    are unaffected.
    """
    limit = max(1, min(limit, 500))
    stmt = (
        select(ResumeDoc, Candidate)
        .join(Candidate, Candidate.id == ResumeDoc.candidate_id, isouter=True)
        .order_by(ResumeDoc.received_at.desc())
    )
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(
            Candidate.name.ilike(like), ResumeDoc.text.ilike(like),
            ResumeDoc.filename.ilike(like),
        ))
    stmt = stmt.limit(limit)

    rows = (await db.execute(stmt)).all()
    # Candidate-derived folder (fallback) …
    job_map = await _resume_job_map(
        db, [doc.candidate_id for doc, _c in rows if doc.candidate_id]
    )
    # … and titles for any EXPLICIT HR assignments (these win when set).
    explicit_ids = [doc.job_id for doc, _c in rows if getattr(doc, "job_id", None)]
    explicit_titles: dict[int, str] = {}
    if explicit_ids:
        from app.models.job import Job as _Job
        for jid, title in (await db.execute(
            select(_Job.id, _Job.title).where(_Job.id.in_(explicit_ids))
        )).all():
            explicit_titles[jid] = title

    out = []
    for doc, cand in rows:
        # Explicit HR assignment beats the pipeline-derived folder.
        if getattr(doc, "job_id", None):
            job = {"job_id": doc.job_id, "job_title": explicit_titles.get(doc.job_id)}
        else:
            job = job_map.get(doc.candidate_id or -1, {})
        out.append({
            "assigned": bool(getattr(doc, "job_id", None)),
            "id": doc.id,
            "candidate_id": doc.candidate_id,
            "candidate_name": cand.name if cand else None,
            "candidate_phone": (cand.phone or cand.whatsapp) if cand else None,
            "candidate_email": cand.email if cand else None,
            "filename": doc.filename,
            "file_type": _file_type(doc.filename),
            "source": doc.source,
            "from_contact": doc.from_contact,
            "received_at": doc.received_at.isoformat() if doc.received_at else None,
            "snippet": _snippet(doc.text),
            "download_url": doc.file_path,
            "has_file": bool(doc.file_path),
            "job_id": job.get("job_id"),
            "job_title": job.get("job_title"),
        })
    return out


@router.post("/{resume_id}/assign")
async def assign_resume_job(
    resume_id: int,
    job_id: Optional[int] = Form(None),
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Move a resume into a specific job folder (or clear the assignment).

    Sets ResumeDoc.job_id. Pass no job_id (or empty) to UNASSIGN — the resume
    then falls back to the folder derived from the candidate's pipeline. This is
    the only writer of resume→job; it changes nothing else (files, text, etc.).
    """
    from app.models.job import Job

    doc = (await db.execute(
        select(ResumeDoc).where(ResumeDoc.id == resume_id)
    )).scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="That CV record was not found.")

    job_title = None
    if job_id:
        job = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        if not job:
            raise HTTPException(status_code=422, detail="That job folder does not exist.")
        job_title = job.title

    doc.job_id = job_id or None
    await db.flush()
    await db.commit()
    return {"ok": True, "resume_id": doc.id, "job_id": doc.job_id, "job_title": job_title}


@router.get("/{resume_id}")
async def get_resume(resume_id: int, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(get_current_user)):
    """Full Resume Bank record including the extracted text and candidate basics."""
    doc = (await db.execute(
        select(ResumeDoc).where(ResumeDoc.id == resume_id)
    )).scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="That CV record was not found.")

    cand = None
    if doc.candidate_id:
        cand = (await db.execute(
            select(Candidate).where(Candidate.id == doc.candidate_id)
        )).scalar_one_or_none()

    return {
        "id": doc.id,
        "candidate_id": doc.candidate_id,
        "candidate": ({
            "id": cand.id,
            "name": cand.name,
            "email": cand.email,
            "phone": cand.phone,
            "location": cand.location,
        } if cand else None),
        "filename": doc.filename,
        "source": doc.source,
        "from_contact": doc.from_contact,
        "size_bytes": doc.size_bytes,
        "received_at": doc.received_at.isoformat() if doc.received_at else None,
        "text": doc.text,
        "download_url": doc.file_path,
    }


# ── JD Bank ──────────────────────────────────────────────────────────────────

jd_router = APIRouter(prefix="/jd-bank", tags=["jd-bank"])


@jd_router.get("")
async def list_jds(q: Optional[str] = None, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(get_current_user)):
    """List stored job descriptions (newest first). `q` filters by title or text."""
    stmt = select(JDDoc).order_by(JDDoc.created_at.desc())
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(JDDoc.title.ilike(like), JDDoc.raw_text.ilike(like)))
    rows = (await db.execute(stmt.limit(500))).scalars().all()
    return [
        {
            "id": d.id,
            "title": d.title,
            "source": d.source,
            "job_id": d.job_id,
            "created_at": d.created_at.isoformat() if d.created_at else None,
            "snippet": _snippet(d.raw_text),
            "raw_text": d.raw_text,
        }
        for d in rows
    ]
