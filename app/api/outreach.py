"""Outreach API — trigger and view outreach messages."""
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.api.deps import get_db, get_current_user, require_role
from app.security import SessionUser
from app.models.outreach import OutreachLog, OutreachChannel, OutreachType
from app.models.candidate import Candidate
from app.models.job import Job
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.schemas.outreach import OutreachLogCreate, OutreachLogRead
from app.services.outreach import send_outreach, send_bulk_outreach, queue_email_direct
from pydantic import BaseModel
from app.config import get_settings
from app.utils.logging import get_logger
from app.utils.run_lock import locked_job

router = APIRouter(prefix="/outreach", tags=["outreach"])
logger = get_logger(__name__)
settings = get_settings()


_REAL_SENT_CHANNELS = {
    OutreachChannel.WHATSAPP,
    OutreachChannel.EMAIL,
    OutreachChannel.SMS,
}
_PRE_CONTACT_STATUSES = {
    ShortlistStatus.PENDING,
    ShortlistStatus.NEW_LEAD,
    ShortlistStatus.SHORTLISTED,
}


def _mark_entry_contacted_after_send(
    entry: ShortlistEntry | None,
    log: OutreachLog,
    *,
    actor: str,
) -> None:
    """Keep the pipeline in sync with an explicit successful first contact."""
    if (
        entry is not None
        and log.outreach_type == OutreachType.INITIAL_CONTACT
        and log.status.value == "SENT"
        and log.channel in _REAL_SENT_CHANNELS
        and entry.status in _PRE_CONTACT_STATUSES
    ):
        entry._change_actor = actor or "SYSTEM"
        entry._change_reason = f"Initial outreach sent successfully via {log.channel.value}"
        entry.status = ShortlistStatus.CONTACTED


@router.post("/send", response_model=OutreachLogRead)
async def send_single(
    candidate_id: int,
    job_id: int,
    channel: OutreachChannel,
    outreach_type: OutreachType = OutreachType.INITIAL_CONTACT,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Send a single outreach message to one candidate.

    Explicit human single-send (used by the 'Contact' buttons). Eligibility and a
    paused-job state remain a deliberate human decision — NOT blocked. But an
    INITIAL CONTACT is refused for a job that is no longer open (CLOSED/DRAFT) or to
    a candidate who already declined / was rejected / is hired for it: those are the
    reputational + bounce-storm cases the raw send used to allow.
    """
    candidate = await _get_candidate(candidate_id, db)
    job = await _get_job(job_id, db)
    entry: ShortlistEntry | None = None

    if outreach_type == OutreachType.INITIAL_CONTACT:
        from app.models.job import JobStatus
        if job.status in (JobStatus.CLOSED, JobStatus.DRAFT):
            raise HTTPException(
                status_code=409,
                detail=f"Job is {job.status.value} — not sending an initial contact for a job that isn't open.",
            )
        entry = (await db.execute(
            select(ShortlistEntry).where(
                ShortlistEntry.candidate_id == candidate_id,
                ShortlistEntry.job_id == job_id,
            )
        )).scalar_one_or_none()
        _BLOCKED_STATUSES = {
            ShortlistStatus.REJECTED, ShortlistStatus.NOT_INTERESTED,
            ShortlistStatus.NOT_SUITABLE, ShortlistStatus.DROPPED, ShortlistStatus.HIRED,
        }
        if entry is not None and entry.status in _BLOCKED_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"Candidate is {entry.status.value} for this job — not sending an initial contact.",
            )

    log = await send_outreach(
        candidate=candidate,
        job=job,
        channel=channel,
        outreach_type=outreach_type,
        db=db,
    )
    _mark_entry_contacted_after_send(entry, log, actor=getattr(_user, "username", "SYSTEM"))
    return log


@router.post("/bulk/{job_id}", summary="Bulk outreach to all shortlisted candidates for a job")
@locked_job("outreach")
async def bulk_outreach(
    job_id: int,
    channel: OutreachChannel = OutreachChannel.EMAIL,
    include_contacted: bool = False,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Contact all SHORTLISTED candidates for a job who have not yet been contacted.

    Set include_contacted=true to also re-blast CONTACTED candidates (useful for WhatsApp follow-up).
    """
    job = await _get_job(job_id, db)
    from app.services.auto_outreach import contact_job_entries

    statuses = (ShortlistStatus.SHORTLISTED, ShortlistStatus.CONTACTED) if include_contacted \
        else (ShortlistStatus.SHORTLISTED,)

    result = await db.execute(
        select(ShortlistEntry).where(
            ShortlistEntry.job_id == job_id,
            ShortlistEntry.status.in_(statuses),
        )
    )
    entries = result.scalars().all()

    # Route through the ONE gated path: backend eligibility guard + real-channel
    # SENT verification + correct history. Was a direct send_bulk_outreach that
    # bypassed the guard entirely (leak fixed 2026-07-15).
    return await contact_job_entries(
        db, job, entries, channel=channel, statuses=statuses,
    )


@router.post("/run-all", summary="WhatsApp every un-contacted candidate (with a phone) across all jobs")
@locked_job("outreach")
async def run_all_outreach(db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """One-click 'approach everyone': contact every SHORTLISTED candidate who
    passes the eligibility guard and hasn't been contacted yet — preferring
    WhatsApp (falls back to email if the bridge is offline). Ineligible,
    unreviewed (PENDING), or provenance-less candidates are blocked with a
    recorded reason and reported, so the owner can review them.

    Marks CONTACTED only on a real delivered message.
    """
    from app.services.auto_outreach import contact_job_entries, decide_primary_channel

    # SHORTLISTED only — PENDING is AI-suggested and NOT HR-reviewed; blasting
    # it was the original leak (was: SHORTLISTED OR PENDING with no guard).
    res = await db.execute(
        select(ShortlistEntry).where(ShortlistEntry.status == ShortlistStatus.SHORTLISTED)
    )
    entries = res.scalars().all()
    channel, _ = await decide_primary_channel(db)

    by_job: dict[int, list] = {}
    for e in entries:
        by_job.setdefault(e.job_id, []).append(e)

    messaged = 0
    blocked: dict[str, int] = {}
    for job_id, job_entries in by_job.items():
        job = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
        if not job:
            continue
        res = await contact_job_entries(db, job, job_entries, channel=channel)
        messaged += res.get("contacted", 0)
        for reason, n in (res.get("blocked") or {}).items():
            blocked[reason] = blocked.get(reason, 0) + n
    await db.commit()
    return {"messaged": messaged, "blocked": blocked, "channel": channel.value}


class DirectEmailRequest(BaseModel):
    to: str
    subject: str
    body: str
    candidate_name: str = ""
    role: str = ""
    priority: str = "NORMAL"


@router.post("/queue-direct", summary="Queue a one-off email without a DB candidate record")
async def queue_direct(req: DirectEmailRequest, _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Push any email straight into the Google Sheets Email Queue.

    Useful for acknowledgements, one-off replies, and admin messages.
    Apps Script picks it up within 5 minutes and sends automatically.
    """
    ok = await queue_email_direct(
        to=req.to,
        subject=req.subject,
        body=req.body,
        candidate_name=req.candidate_name,
        role=req.role,
        priority=req.priority,
    )
    if not ok:
        raise HTTPException(
            status_code=503,
            detail=(
                "Email delivery not configured. Fix (pick one): "
                "(A) Deploy AI_HR_AutoSend_v4_WITH_WEBHOOK.gs as a Google Apps Script Web App "
                "and set APPS_SCRIPT_WEB_APP_URL in Vercel — preferred, no SMTP needed. "
                "(B) Set SMTP_PASSWORD (Gmail App Password) in Vercel env vars."
            ),
        )
    return {"status": "QUEUED", "to": req.to, "subject": req.subject}


@router.get("", response_model=list[OutreachLogRead])
async def list_outreach(
    candidate_id: Optional[int] = None,
    job_id: Optional[int] = None,
    skip: int = 0,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    query = (
        select(OutreachLog)
        .offset(skip)
        .limit(limit)
        .order_by(OutreachLog.created_at.desc())
    )
    if candidate_id:
        query = query.where(OutreachLog.candidate_id == candidate_id)
    if job_id:
        query = query.where(OutreachLog.job_id == job_id)
    result = await db.execute(query)
    return result.scalars().all()


async def _get_candidate(candidate_id: int, db: AsyncSession) -> Candidate:
    result = await db.execute(select(Candidate).where(Candidate.id == candidate_id))
    obj = result.scalar_one_or_none()
    if not obj:
        raise HTTPException(status_code=404, detail="Candidate not found")
    return obj


async def _get_job(job_id: int, db: AsyncSession) -> Job:
    result = await db.execute(select(Job).where(Job.id == job_id))
    obj = result.scalar_one_or_none()
    if not obj:
        raise HTTPException(status_code=404, detail="Job not found")
    return obj
