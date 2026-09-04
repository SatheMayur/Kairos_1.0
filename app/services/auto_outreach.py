"""Automated outreach — the ONE place that decides 'who do we contact, on which
channel, right now', and turns a reachable shortlist entry into a sent message.

Used by:
  • cron/outreach          — hourly/daily sweep of everyone lined up
  • sourcing               — contact good matches the moment they're sourced
  • candidate add / import  — contact the moment a reachable candidate enters a pipeline

Hard rules (the owner set these):
  • Only PENDING or SHORTLISTED entries are auto-contacted (never rejected/closed,
    never someone already contacted or further along).
  • Only candidates we can actually reach (valid mobile or real email). A locked
    Apna profile / junk number is left for 'Needs contact info', never messaged.
  • CONTACTED is set ONLY when a message was really SENT on a real channel
    (WhatsApp / Email / SMS) — a platform placeholder or a failure keeps the
    entry SHORTLISTED so it's retried or surfaced, never falsely 'contacted'.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.candidate import Candidate
from app.models.job import Job, JobStatus
from app.models.outreach import OutreachChannel, OutreachType
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.services.data_quality import is_reachable
from app.services.outreach import send_bulk_outreach
from app.utils.logging import get_logger

logger = get_logger(__name__)
settings = get_settings()

# Channels that actually deliver to a person (vs. a manual-platform placeholder).
_REAL_CHANNELS = (OutreachChannel.WHATSAPP, OutreachChannel.EMAIL, OutreachChannel.SMS)
# Automatic / bulk outreach only ever contacts human-APPROVED candidates
# (SHORTLISTED). PENDING means "AI suggested, not yet reviewed" — those are never
# auto-messaged; a recruiter must shortlist them first. An explicit one-candidate
# "Contact now" click may include PENDING (the recruiter chose that person).
_DEFAULT_BULK_STATUSES = (ShortlistStatus.SHORTLISTED,)
_ALL_OPEN_STATUSES = (ShortlistStatus.SHORTLISTED, ShortlistStatus.PENDING)


async def decide_primary_channel(db: AsyncSession) -> tuple[OutreachChannel, bool]:
    """Pick the channel to use right now: WhatsApp when the bridge is live (polled
    in the last 3 min), otherwise Email — so outreach never stalls when nobody's
    computer is running the WhatsApp bridge. Returns (channel, whatsapp_live).

    PERMANENT RULE (Kirti): WhatsApp is ALWAYS first; email is only the fallback
    when WhatsApp can't be used. Do not reverse this ordering.
    """
    from app.models.wa_connection import WaConnection

    conn = await db.get(WaConnection, 1)
    wa_live = bool(
        conn and conn.status == "CONNECTED" and conn.last_poll_at
        and (datetime.utcnow() - conn.last_poll_at) < timedelta(minutes=3)
    )
    return (OutreachChannel.WHATSAPP if wa_live else OutreachChannel.EMAIL), wa_live


async def contact_job_entries(
    db: AsyncSession,
    job: Job,
    entries: list[ShortlistEntry],
    *,
    channel: OutreachChannel | None = None,
    statuses: tuple[ShortlistStatus, ...] = _DEFAULT_BULK_STATUSES,
    require_active_job: bool = True,
    require_phone: bool = False,
    require_location_match: bool = True,
    enforce_eligibility: bool = True,
    limit: int = 0,
) -> dict:
    """Send initial contact to every reachable, not-yet-contacted eligible entry for
    ONE job. Flips them to CONTACTED on a real send. Idempotent: an entry already
    CONTACTED or further along is skipped, so re-running never double-messages.

    Guardrails:
      • ``require_active_job`` — a PAUSED/CLOSED/DRAFT job is skipped, so we never
        message candidates about a role that's on hold.
      • ``statuses`` — which pipeline stages are eligible. Defaults to SHORTLISTED
        only (human-approved); callers must opt in to include PENDING.
      • ``require_phone`` — when True (used by auto-sourcing), candidates with no
        valid phone/whatsapp are skipped even if they have an email. Ensures we
        never send email-only approaches to portal-sourced candidates whose unlock
        call failed.
      • ``require_location_match`` — for a job with a location (on-site), only
        local / nearby / willing-to-relocate candidates are auto-messaged;
        outstation AND location-missing ones are skipped and reported. A recruiter
        contacting one person explicitly should pass False (their call). Remote /
        pan-India / location-less jobs are never gated. Added after 2026-07-07:
        a Surat Admin Executive sourcing run auto-messaged Hyderabad/Bengaluru/
        Haryana candidates because a failed Naukri location filter went unchecked.
    """
    from app.utils.phone import normalize_indian_mobile
    from app.services.location_match import classify_candidate_for_job
    from app.services.outreach_guard import auto_outreach_block_reason, record_block

    if require_active_job and job.status != JobStatus.ACTIVE:
        return {"sent": 0, "contacted": 0, "skipped_unreachable": 0, "platform": 0,
                "skipped_no_phone": 0, "skipped_inactive_job": True,
                "channel": (channel.value if channel else None)}

    if channel is None:
        channel, _ = await decide_primary_channel(db)

    # Which entries are eligible, and load their candidates.
    eligible: list[tuple[ShortlistEntry, Candidate]] = []
    cand_by_id: dict[int, Candidate] = {}
    skipped_unreachable = 0
    skipped_no_phone = 0
    skipped_location = 0
    blocked: dict[str, int] = {}
    for entry in entries:
        if entry.status not in statuses:
            continue
        c = await db.get(Candidate, entry.candidate_id)
        if not c:
            continue
        cand_by_id[c.id] = c
        # Backend eligibility guard — relationship provenance + fresh
        # deterministic rule evaluation. A stored score (or the score-0
        # "never evaluated" placeholder) can never authorise a send.
        # enforce_eligibility=False ONLY for an explicit single-candidate HR
        # action (contact_candidate_now) — a deliberate human decision.
        if enforce_eligibility:
            reason = auto_outreach_block_reason(entry, c, job)
            if reason:
                record_block(entry, reason, context="bulk_initial_contact")
                blocked[reason] = blocked.get(reason, 0) + 1
                continue
        if require_location_match:
            loc_status = classify_candidate_for_job(c, job)
            if loc_status in ("outstation", "missing"):
                skipped_location += 1
                logger.info(
                    "Skipping location-%s candidate %d (%s, loc=%r) for job %d (%r) — "
                    "auto-outreach only messages local/nearby/relocating candidates",
                    loc_status, c.id, c.name, c.location, job.id, job.location,
                )
                continue
        has_phone = bool(normalize_indian_mobile(c.phone) or normalize_indian_mobile(c.whatsapp))
        if require_phone and not has_phone:
            skipped_no_phone += 1
            logger.info(
                "Skipping no-phone candidate %d (%s) for job %d — phone=%r whatsapp=%r source_ref=%r",
                c.id, c.name, job.id, c.phone, c.whatsapp, c.source_ref,
            )
            continue
        if is_reachable(c):
            eligible.append((entry, c))
        else:
            skipped_unreachable += 1
            logger.info(
                "Skipping unreachable candidate %d (%s) for job %d — phone=%r email=%r source_ref=%r",
                c.id, c.name, job.id, c.phone or c.whatsapp, c.email, c.source_ref,
            )

    # Optional cap so a single serverless request never tries to do too many
    # (keeps each call comfortably inside the function time limit).
    remaining = len(eligible) - (limit if limit else len(eligible))
    if limit:
        eligible = eligible[:limit]

    if not eligible:
        return {"sent": 0, "contacted": 0, "skipped_unreachable": skipped_unreachable,
                "skipped_no_phone": skipped_no_phone,
                "skipped_location_mismatch": skipped_location,
                "blocked": blocked,
                "platform": 0, "remaining": max(0, remaining), "channel": channel.value}

    # delay_seconds=0: sends only ENQUEUE to the WhatsApp bridge / email queue,
    # which pace actual delivery themselves — an inter-send sleep here just risks
    # the serverless timeout (and was the cause of a 60s timeout on a 20-send run).
    logs = await send_bulk_outreach(
        candidates=[c for _, c in eligible],
        job=job,
        channel=channel,
        outreach_type=OutreachType.INITIAL_CONTACT,
        db=db,
    )
    log_by_cand = {lg.candidate_id: lg for lg in logs}

    contacted = 0
    resumes_saved = 0
    resume_capture_attempted = 0
    for entry, c in eligible:
        lg = log_by_cand.get(c.id)
        if (lg and lg.status.value == "SENT" and lg.channel in _REAL_CHANNELS
                and is_reachable(c)):
            entry._change_actor = "SYSTEM"
            # The ACTUAL channel from the send log — the requested channel may
            # have fallen back (e.g. EMAIL requested, candidate has no email,
            # WhatsApp used). The old f-string logged the request, which wrote
            # "via EMAIL" on WhatsApp sends for email-less candidates.
            entry._change_reason = f"Initial outreach sent successfully via {lg.channel.value}"
            entry.status = ShortlistStatus.CONTACTED
            contacted += 1
            try:
                capture = getattr(lg, "_resume_capture", None)
                if capture is None:
                    from app.services.resume_capture import capture_candidate_resume_for_bank

                    capture = await capture_candidate_resume_for_bank(
                        db, c, reason="INITIAL_CONTACT"
                    )
                resume_capture_attempted += 1
                if capture.get("ok") and not capture.get("already_had"):
                    resumes_saved += 1
            except Exception as exc:
                logger.warning(
                    "Resume capture after outreach failed for candidate %d: %s",
                    c.id, exc,
                )

    sent = sum(1 for lg in logs if lg.status.value == "SENT")
    platform = sum(1 for lg in logs if lg.channel.value == "PLATFORM_MESSAGE")
    return {"sent": sent, "contacted": contacted,
            "skipped_unreachable": skipped_unreachable,
            "skipped_no_phone": skipped_no_phone,
            "skipped_location_mismatch": skipped_location,
            "blocked": blocked,
            "platform": platform, "remaining": max(0, remaining),
            "resume_capture_attempted": resume_capture_attempted,
            "resumes_saved": resumes_saved,
            "channel": channel.value}


async def auto_outreach_after_sourcing(
    db: AsyncSession, job: Job, entries: list[ShortlistEntry]
) -> dict:
    """Contact freshly-sourced good matches immediately — but only if the owner has
    auto-outreach turned on. Never raises (sourcing must not fail because a message
    couldn't be queued)."""
    if not settings.auto_outreach_enabled:
        return {"skipped": True, "reason": "auto_outreach_disabled"}
    try:
        result = await contact_job_entries(db, job, entries)
        logger.info(
            "auto_outreach_after_sourcing job=%d sent=%d contacted=%d skipped_unreachable=%d channel=%s",
            job.id, result.get("sent", 0), result.get("contacted", 0),
            result.get("skipped_unreachable", 0), result.get("channel", "?"),
        )
        return result
    except Exception as exc:  # outreach must never break the sourcing run
        logger.error(
            "auto_outreach_after_sourcing FAILED for job %d (%s): %s",
            job.id, job.title, exc,
        )
        return {"error": str(exc)[:200]}


async def contact_candidate_now(db: AsyncSession, candidate_id: int, *, enforce_guard: bool = False) -> dict:
    """Contact ONE candidate across all the jobs they're lined up for (PENDING/
    SHORTLISTED). Used by the 'Contact' button and the on-add hook for a single
    candidate. Returns a per-job summary.

    ``enforce_guard`` — when a BULK/automated caller (e.g. applicant import) reuses
    this per candidate in a loop, it must NOT inherit the single-click "guards off"
    behaviour, or a whole batch gets blasted (paused jobs, outstation, ineligible).
    Passing enforce_guard=True keeps the full eligibility + active-job + location
    guard. The deliberate single 'Contact' click leaves it False (default)."""
    entries = (await db.execute(
        select(ShortlistEntry).where(
            ShortlistEntry.candidate_id == candidate_id,
            ShortlistEntry.status.in_(_ALL_OPEN_STATUSES),
        )
    )).scalars().all()
    if not entries:
        return {"contacted": 0, "reason": "no_open_pipeline_entry"}

    channel, _ = await decide_primary_channel(db)
    by_job: dict[int, list[ShortlistEntry]] = {}
    for e in entries:
        by_job.setdefault(e.job_id, []).append(e)

    total_contacted = 0
    jobs_done = []
    for job_id, job_entries in by_job.items():
        job = await db.get(Job, job_id)
        if not job:
            continue
        if enforce_guard:
            # Bulk/automated caller: keep the full guard — a PAUSED/CLOSED job, the
            # location gate and ineligible entries are all enforced, so a batch can
            # never blast un-vetted people. Ineligible entries are recorded for HR
            # review instead of messaged (bounce-storm class).
            res = await contact_job_entries(
                db, job, job_entries, channel=channel,
                statuses=_ALL_OPEN_STATUSES,
            )
        else:
            # Explicit recruiter action on a chosen candidate: PENDING is allowed, the
            # job's paused state doesn't block, the location gate is off, and the
            # automated eligibility guard is bypassed (they clicked Contact on
            # purpose — a deliberate human decision, not automation).
            res = await contact_job_entries(
                db, job, job_entries, channel=channel,
                statuses=_ALL_OPEN_STATUSES, require_active_job=False,
                require_location_match=False, enforce_eligibility=False,
            )
        total_contacted += res.get("contacted", 0)
        jobs_done.append({"job_id": job_id, **res})
    return {"contacted": total_contacted, "channel": channel.value, "jobs": jobs_done}
