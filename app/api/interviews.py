"""Interviews API — schedule, confirm, and track interview slots."""
import html
import json
from typing import Optional, Literal
from fastapi import APIRouter, Depends, Form, HTTPException, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.api.deps import get_db, get_current_user, require_role
from app.security import SessionUser
from app.models.interview import (
    Interview,
    InterviewStatus,
    InterviewRound,
)
from app.models.candidate import Candidate
from app.models.job import Job
from app.schemas.interview import InterviewCreate, InterviewRead, InterviewUpdate
from app.services.scheduling import (
    propose_interview_slots,
    confirm_interview_slot,
    send_interview_reminders,
)
from app.models.outreach import OutreachChannel
from app.utils.logging import get_logger
from app.services.interview_status import (
    apply_manual_interview_status,
    build_interview_counts,
    decide_interview_action,
    mark_interview_completed,
    mark_interview_no_show,
)

router = APIRouter(prefix="/interviews", tags=["interviews"])
logger = get_logger(__name__)


class InterviewDirect(InterviewCreate):
    status: InterviewStatus = InterviewStatus.CONFIRMED
    scheduled_at: Optional[str] = None
    notes: Optional[str] = None


@router.post("", response_model=InterviewRead, status_code=status.HTTP_201_CREATED)
async def create_interview_direct(
    payload: InterviewDirect, db: AsyncSession = Depends(get_db),
    user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Admin endpoint — create a pre-confirmed or completed interview directly."""
    from datetime import datetime
    iv = Interview(
        candidate_id=payload.candidate_id,
        job_id=payload.job_id,
        round=payload.round,
        duration_minutes=payload.duration_minutes or 30,
        interviewer_name=payload.interviewer_name,
        interviewer_email=payload.interviewer_email,
        notes=payload.notes,
    )
    if payload.scheduled_at:
        iv.scheduled_at = datetime.fromisoformat(payload.scheduled_at)
    # Reuse the shared status-transition rules (same ones update_interview/
    # log_interview_outcome use) instead of re-deriving confirmation_status
    # and the *_at timestamps here — keeps this path in sync with future
    # changes to the state machine and gives it a real audit trail actor.
    apply_manual_interview_status(
        iv, payload.status, actor=user.username,
        reason=f"Interview created directly with status {payload.status.value}",
    )
    db.add(iv)
    await db.flush()
    # Auto-add to Google Calendar (face-to-face only; never raises)
    from app.services.calendar_invite import send_face_to_face_calendar_invite
    candidate = await _get_candidate(payload.candidate_id, db)
    job = await _get_job(payload.job_id, db)
    await send_face_to_face_calendar_invite(iv, candidate, job, db=db)
    return iv


@router.post("/propose", response_model=InterviewRead, status_code=status.HTTP_201_CREATED)
async def propose_slots(payload: InterviewCreate, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    """Generate slot options and send proposal to candidate."""
    candidate = await _get_candidate(payload.candidate_id, db)
    job = await _get_job(payload.job_id, db)
    interview = await propose_interview_slots(
        candidate=candidate,
        job=job,
        round=payload.round,
        interviewer_name=payload.interviewer_name,
        interviewer_email=payload.interviewer_email,
        channel=OutreachChannel.EMAIL,
        db=db,
    )
    return interview


def _confirm_page(title: str, body_html: str, status_code: int = 200):
    from fastapi.responses import HTMLResponse
    return HTMLResponse(status_code=status_code, content=f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>body{{font-family:-apple-system,'Segoe UI',sans-serif;max-width:440px;margin:40px auto;padding:0 16px;color:#161b28}}
button{{display:block;width:100%;margin:10px 0;padding:14px;font-size:16px;border:0;border-radius:8px;background:#2563eb;color:#fff}}
p{{line-height:1.5}}</style></head>
<body><h2>{html.escape(title)}</h2>{body_html}</body></html>""")


@router.get("/confirm/{token}", summary="Candidate confirmation page")
async def confirm_slot_page(token: str, db: AsyncSession = Depends(get_db)):
    """Public page — shows the proposed slots with a button for each.

    Opening the link changes nothing: WhatsApp and email link previews fetch it
    automatically, so confirming needs a deliberate button press (POST below).
    """
    interview = (await db.execute(
        select(Interview).where(Interview.confirmation_token == token)
    )).scalar_one_or_none()
    if not interview:
        raise HTTPException(status_code=404, detail="Invalid or expired confirmation link")
    if interview.status == InterviewStatus.CONFIRMED:
        return _confirm_page("Interview already confirmed", "<p>Your interview is confirmed. See you then!</p>")
    try:
        slots = json.loads(interview.proposed_slots or "[]")
    except Exception:
        slots = []
    if not slots or interview.status not in (
        InterviewStatus.PROPOSED, InterviewStatus.AWAITING_CONFIRMATION,
        InterviewStatus.RESCHEDULED, InterviewStatus.RESCHEDULE_REQUESTED,
    ):
        return _confirm_page("This link is no longer active",
                             "<p>Please reply to our message and we will share new timings.</p>")
    buttons = "".join(
        f'<button name="slot" value="{i}">{html.escape(str(s))}</button>' for i, s in enumerate(slots)
    )
    return _confirm_page("Choose your interview time",
                         f'<p>Tap one time to confirm it.</p><form method="post">{buttons}</form>')


@router.post("/confirm/{token}", summary="Candidate confirms a slot")
async def confirm_slot(token: str, slot: int = Form(0), db: AsyncSession = Depends(get_db)):
    """Public endpoint — the button on the confirmation page posts here."""
    from app.services.scheduling import SlotUnavailable
    try:
        interview = await confirm_interview_slot(token=token, selected_slot_index=slot, db=db)
    except SlotUnavailable as exc:
        why = "has already passed" if exc.reason == "past" else "has just been taken"
        return _confirm_page("That time is no longer available",
                             f"<p>Sorry, that time {why}. Please reply to our message "
                             "and we will share new timings.</p>", status_code=409)
    if not interview:
        raise HTTPException(status_code=404, detail="Invalid or expired confirmation link")
    # Auto-add to Google Calendar (face-to-face only; never raises)
    from app.services.calendar_invite import send_face_to_face_calendar_invite
    candidate = await _get_candidate(interview.candidate_id, db)
    job = await _get_job(interview.job_id, db)
    await send_face_to_face_calendar_invite(interview, candidate, job, db=db)
    from app.utils.interview_format import utc_to_ist
    when = utc_to_ist(interview.scheduled_at).strftime("%A, %d %B %Y, %I:%M %p") if interview.scheduled_at else ""
    return _confirm_page(
        "Interview confirmed",
        f"<p><b>{html.escape(when)}</b></p><p>{html.escape(interview.location or '')}</p>"
        "<p>Please arrive 10 minutes early. See you then!</p>",
    )


class CalendarSettingsRequest(BaseModel):
    url: str


@router.get("/calendar-settings", summary="Google Calendar (Apps Script) connection status")
async def get_calendar_settings(db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER"))):
    from app.services.app_settings import get_setting
    from app.config import get_settings
    url = (await get_setting(db, "apps_script_web_app_url")) or get_settings().apps_script_web_app_url or ""
    preview = (url[:45] + "…" + url[-10:]) if len(url) > 60 else url
    return {"configured": bool(url), "url_preview": preview}


@router.post("/calendar-settings", summary="Save the KairosCalendar Apps Script /exec URL")
async def save_calendar_settings(payload: CalendarSettingsRequest, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER"))):
    url = (payload.url or "").strip()
    if not (url.startswith("https://script.google.com/") and "/exec" in url):
        raise HTTPException(
            status_code=422,
            detail="Yeh Apps Script /exec URL nahi lag raha — https://script.google.com/macros/s/…/exec jaisa hona chahiye.",
        )
    from app.services.app_settings import set_setting
    await set_setting(db, "apps_script_web_app_url", url)
    await db.commit()
    return {"saved": True}


@router.post("/calendar-settings/test", summary="Create a test event on Google Calendar via Apps Script")
async def test_calendar_settings(db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER"))):
    from app.services.calendar_invite import send_test_calendar_event
    return await send_test_calendar_event(db)


@router.post("/reminders", summary="Trigger reminder dispatch (normally run by scheduler)")
async def trigger_reminders(db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER"))):
    count = await send_interview_reminders(db)
    return {"reminders_sent": count}


@router.get("", response_model=list[InterviewRead])
async def list_interviews(
    job_id: Optional[int] = None,
    candidate_id: Optional[int] = None,
    status: Optional[str] = None,
    skip: int = 0,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    query = (
        select(Interview)
        .offset(skip)
        .limit(limit)
        .order_by(Interview.created_at.desc())
    )
    if job_id:
        query = query.where(Interview.job_id == job_id)
    if candidate_id:
        query = query.where(Interview.candidate_id == candidate_id)
    if status:
        query = query.where(Interview.status == status)
    result = await db.execute(query)
    return result.scalars().all()


@router.get("/counts")
async def interview_counts(
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    interviews = (await db.execute(select(Interview))).scalars().all()
    return build_interview_counts(interviews)


@router.get("/awaiting-outcome")
async def interviews_awaiting_outcome(
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    """Interviews that already happened but whose result hasn't been recorded.

    Powers the "Awaiting Outcome" action queue on the Interviews page. A row can
    appear here either because it is a legacy COMPLETED interview without an
    outcome, or because a confirmed scheduled interview time has passed and the
    recruiter has not recorded attendance/result yet.
    """
    from app.models.shortlist import ShortlistEntry
    from app.services.interview_calendar import interview_outcome_pending

    ivs = (await db.execute(
        select(Interview)
        .where(Interview.outcome.is_(None))
        .order_by(Interview.scheduled_at)
    )).scalars().all()
    if not ivs:
        return []

    cand_ids = {i.candidate_id for i in ivs}
    job_ids = {i.job_id for i in ivs}
    cands = {c.id: c for c in (await db.execute(
        select(Candidate).where(Candidate.id.in_(cand_ids)))).scalars().all()}
    jobs = {j.id: j for j in (await db.execute(
        select(Job).where(Job.id.in_(job_ids)))).scalars().all()}
    entries = (await db.execute(
        select(ShortlistEntry).where(ShortlistEntry.candidate_id.in_(cand_ids)))).scalars().all()
    sl = {(e.candidate_id, e.job_id): e.status for e in entries}

    out = []
    for i in ivs:
        j = jobs.get(i.job_id)
        if not interview_outcome_pending(
            i, pipeline_status=sl.get((i.candidate_id, i.job_id)),
            job_status=j.status if j else None,
        ):
            continue
        c = cands.get(i.candidate_id)
        out.append({
            "interview_id": i.id,
            "candidate_id": i.candidate_id,
            "candidate_name": c.name if c else f"#{i.candidate_id}",
            "job_id": i.job_id,
            "job_title": j.title if j else "",
            "round": i.round.value if i.round else None,
            "scheduled_at": i.scheduled_at.isoformat() if i.scheduled_at else None,
        })
    return out


@router.get("/{interview_id}", response_model=InterviewRead)
async def get_interview(interview_id: int, db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(get_current_user)):
    return await _get_or_404(interview_id, db)


@router.patch("/{interview_id}", response_model=InterviewRead)
async def update_interview(
    interview_id: int, payload: InterviewUpdate, db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    interview = await _get_or_404(interview_id, db)
    data = payload.model_dump(exclude_none=True)
    requested_status = data.pop("status", None)
    requested_confirmation = data.pop("candidate_confirmation_status", None)
    for field, value in data.items():
        setattr(interview, field, value)
    if requested_status is not None:
        # Status is authoritative: apply_manual_interview_status derives the
        # matching confirmation state, so an explicit candidate_confirmation_status
        # sent alongside a new status is ignored rather than silently overriding
        # it into a combination (e.g. COMPLETED + PENDING) the rest of the app
        # doesn't expect.
        apply_manual_interview_status(interview, requested_status)
    elif requested_confirmation is not None:
        interview.candidate_confirmation_status = (
            requested_confirmation.value
            if hasattr(requested_confirmation, "value")
            else str(requested_confirmation)
        )
    return interview


class InterviewDecisionRequest(BaseModel):
    candidate_response_text: Optional[str] = None
    candidate_message_id: Optional[str] = None
    ai_reply_allowed: bool = True
    human_takeover: bool = False
    recruiter_typing: bool = False


@router.post("/{interview_id}/decision")
async def decide_interview(
    interview_id: int,
    payload: InterviewDecisionRequest,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    """Advisory only — classifies a candidate reply and returns the suggested
    action (MARK_CONFIRMED, MARK_CANCELLED, ...). Does NOT mutate the interview
    or commit anything. A human/recruiter (or a future caller) must apply the
    returned action explicitly via the mark_interview_*/apply_manual_interview_status
    helpers before it takes effect — this endpoint intentionally never auto-acts
    on candidate-facing state.
    """
    interview = await _get_or_404(interview_id, db)
    return decide_interview_action(
        interview=interview,
        candidate_response_text=payload.candidate_response_text,
        candidate_message_id=payload.candidate_message_id,
        ai_reply_allowed=payload.ai_reply_allowed,
        human_takeover=payload.human_takeover,
        recruiter_typing=payload.recruiter_typing,
    )


class InterviewOutcome(BaseModel):
    # Constrained to the four real outcomes — an invalid value now returns 422
    # instead of being written to the DB as free text (which broke analytics and
    # let a typo silently skip every follow-up branch below).
    outcome: Literal["HIRED", "NEXT_ROUND", "REJECTED", "NO_SHOW"]
    notes: Optional[str] = None


@router.post("/{interview_id}/outcome")
async def log_interview_outcome(
    interview_id: int,
    payload: InterviewOutcome,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(require_role("ADMIN", "MANAGEMENT", "HR_MANAGER", "TEAM_LEADER", "RECRUITER")),
):
    """Log interview result and trigger automatic follow-up actions.

    HIRED     → WhatsApp congratulations + queue offer email
    NEXT_ROUND → Auto-propose next round slots via WhatsApp
    REJECTED  → Draft rejection email (not auto-sent — Kirti reviews first)
    NO_SHOW   → WhatsApp "missed you" + reschedule offer
    """
    from app.models.shortlist import ShortlistEntry, ShortlistStatus
    from app.models.candidate import Candidate
    from app.models.job import Job
    from app.services.whatsapp_openclaw import send_whatsapp
    from app.services.scheduling import generate_slots, propose_interview_slots
    from app.models.outreach import OutreachChannel
    import asyncio

    interview = await db.get(Interview, interview_id)
    if not interview:
        raise HTTPException(status_code=404, detail="Interview not found")

    # NO_SHOW is its own terminal interview state. Every other outcome is the
    # recruiter/attendance evidence that the interview actually occurred.
    if payload.outcome == "NO_SHOW":
        mark_interview_no_show(interview, reason="Recruiter marked candidate as no-show")
    else:
        mark_interview_completed(interview, reason="Recruiter logged interview outcome")
    interview.outcome = payload.outcome   # the fact "recruiter submitted a result"
    if payload.notes:
        interview.notes = payload.notes

    sl_res = await db.execute(
        select(ShortlistEntry).where(
            ShortlistEntry.candidate_id == interview.candidate_id,
            ShortlistEntry.job_id == interview.job_id,
        )
    )
    entry = sl_res.scalar_one_or_none()

    status_map = {
        "HIRED": ShortlistStatus.HIRED,
        "NEXT_ROUND": ShortlistStatus.SHORTLISTED,
        "REJECTED": ShortlistStatus.REJECTED,
        "NO_SHOW": ShortlistStatus.DROPPED,
    }
    if entry and payload.outcome in status_map:
        entry.status = status_map[payload.outcome]

    # Persist the decision durably BEFORE sending any outward message. If a send
    # fails now, the outcome is already recorded (a retry only re-sends) — never
    # the old failure mode where a candidate got "Congratulations!" for a result
    # that was then rolled back and never stored. (expire_on_commit=False keeps
    # the loaded objects usable after this commit.)
    await db.commit()

    # Fetch candidate + job for auto-triggers
    candidate = await db.get(Candidate, interview.candidate_id)
    job = await db.get(Job, interview.job_id)

    action_taken = "status_updated"

    if candidate and job:
        first_name = candidate.name.split()[0]
        phone = candidate.whatsapp or candidate.phone or ""
        company = job.company or "K. Girdharlal International"

        if payload.outcome == "HIRED" and phone:
            await send_whatsapp(
                phone,
                f"🎉 Congratulations {first_name}!\n\n"
                f"We are delighted to offer you the position of *{job.title}* at {company}.\n\n"
                f"Our HR team will call you within 24 hours to discuss the offer details and next steps.\n\n"
                f"Welcome to the team! 🙏",
                db=db,
            )
            # Queue a formal offer email
            try:
                from app.services.outreach import queue_email_direct
                await queue_email_direct(
                    to=candidate.email or "",
                    subject=f"Offer Letter — {job.title} at {company}",
                    body=(
                        f"Dear {candidate.name},\n\n"
                        f"We are pleased to offer you the position of {job.title} at {company}, Surat.\n\n"
                        f"Our HR team will contact you shortly to discuss compensation, joining date, and next steps.\n\n"
                        f"Warm regards,\n"
                        f"HR Team\n{company}\nPh: 9033410606"
                    ),
                    candidate_name=candidate.name,
                    role=job.title,
                    priority="HIGH",
                ) if candidate.email else None
            except Exception as exc:
                logger.warning("Offer email failed for %s: %s", candidate.name, exc)
            action_taken = "hired_whatsapp_sent"

        elif payload.outcome == "NEXT_ROUND" and phone:
            # Determine next round
            round_order = [
                InterviewRound.SCREENING,
                InterviewRound.FACE_TO_FACE,
                InterviewRound.TECHNICAL,
                InterviewRound.HR,
                InterviewRound.FINAL,
            ]
            try:
                current_idx = round_order.index(interview.round)
                next_round = round_order[min(current_idx + 1, len(round_order) - 1)]
            except (ValueError, IndexError):
                next_round = InterviewRound.HR

            try:
                slots = generate_slots(days_ahead=3, num_slots=3)
                slot_lines = "\n".join(
                    f"  {i+1}. {s.strftime('%A %d %b, %I:%M %p IST')}"
                    for i, s in enumerate(slots)
                )
                await send_whatsapp(
                    phone,
                    f"Hi {first_name}, great news! 🎉\n\n"
                    f"You've progressed to the *{next_round.value.replace('_', ' ').title()} Round* "
                    f"for *{job.title}* at {company}.\n\n"
                    f"Here are 3 available slots:\n{slot_lines}\n\n"
                    f"Reply with *1*, *2*, or *3* to confirm your slot.",
                    db=db,
                )
                await propose_interview_slots(
                    candidate=candidate,
                    job=job,
                    round=next_round,
                    channel=OutreachChannel.WHATSAPP,
                    db=db,
                    slots=slots,
                )
                action_taken = "next_round_slots_sent"
            except Exception as exc:
                logger.warning("Next round scheduling failed for %s: %s", candidate.name, exc)
                action_taken = "next_round_status_updated"

        elif payload.outcome == "REJECTED":
            # Draft rejection — do NOT auto-send (Kirti reviews first)
            try:
                from app.services.outreach import queue_email_direct
                if candidate.email:
                    await queue_email_direct(
                        to=candidate.email,
                        subject=f"Re: {job.title} Application",
                        body=(
                            f"Dear {candidate.name},\n\n"
                            f"Thank you for your time and interest in the {job.title} position at {company}.\n\n"
                            f"After careful consideration, we have decided to move forward with other candidates "
                            f"whose qualifications more closely match our current requirements.\n\n"
                            f"We appreciate your interest and wish you the very best in your career journey.\n\n"
                            f"Warm regards,\nHR Team\n{company}"
                        ),
                        candidate_name=candidate.name,
                        role=job.title,
                        priority="LOW",
                    )
                    action_taken = "rejection_email_drafted"
            except Exception as exc:
                logger.warning("Rejection draft failed for %s: %s", candidate.name, exc)
                action_taken = "rejected_no_email"

        elif payload.outcome == "NO_SHOW" and phone:
            await send_whatsapp(
                phone,
                f"Hi {first_name}, we missed you for your interview today for the "
                f"*{job.title}* role at {company}. 😊\n\n"
                f"We understand things come up — would you like to reschedule?\n\n"
                f"Reply *YES* and we'll send you fresh slots right away.",
                db=db,
            )
            action_taken = "no_show_whatsapp_sent"

    await db.commit()
    return {
        "ok": True,
        "interview_id": interview_id,
        "outcome": payload.outcome,
        "action": action_taken,
    }


async def _get_or_404(interview_id: int, db: AsyncSession) -> Interview:
    result = await db.execute(select(Interview).where(Interview.id == interview_id))
    obj = result.scalar_one_or_none()
    if not obj:
        raise HTTPException(status_code=404, detail=f"Interview {interview_id} not found")
    return obj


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
