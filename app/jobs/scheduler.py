"""APScheduler background jobs — sourcing, outreach, reminders."""
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select
from app.database import AsyncSessionLocal
from app.models.job import Job, JobStatus
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.models.candidate import Candidate
from app.services.sourcing import source_candidates_for_job
from app.services.outreach import send_bulk_outreach
from app.services.scheduling import send_interview_reminders
from app.models.outreach import OutreachChannel, OutreachType
from app.config import get_settings
from app.utils.logging import get_logger
from app.utils.run_lock import locked_job

logger = get_logger(__name__)
settings = get_settings()

scheduler = AsyncIOScheduler(timezone="UTC")


# Lock names are SHARED with the /cron/* endpoints (see app/utils/run_lock.py):
# an hourly APScheduler run, a Vercel cron hit, the 10AM daily routine and a
# dashboard button can otherwise run the same sweep concurrently — both select
# the same candidates before either commits → double messages (audit CR-8).
# _job_schedule_interviews carries no decorator: it calls cron_schedule(),
# which already holds the "schedule" lock (a second lock here would make the
# job skip itself).

@locked_job("source")
async def _job_auto_source():
    """Every 6 hours: source new candidates for all ACTIVE jobs."""
    logger.info("[SCHEDULER] Running auto-sourcing for active jobs")
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(Job).where(Job.status == JobStatus.ACTIVE))
        jobs = result.scalars().all()
        for job in jobs:
            try:
                entries = await source_candidates_for_job(job, db)
                await db.commit()
                logger.info("[SCHEDULER] Sourced %d entries for job %d", len(entries), job.id)
            except Exception as exc:
                logger.error("[SCHEDULER] Sourcing failed for job %d: %s", job.id, exc)
                await db.rollback()


@locked_job("outreach")
async def _job_auto_outreach():
    """Every hour: contact newly shortlisted candidates who haven't been reached yet."""
    if not settings.auto_outreach_enabled:
        return
    logger.info("[SCHEDULER] Running auto-outreach")
    async with AsyncSessionLocal() as db:
        # ACTIVE jobs only — a paused/closed opening must never keep mailing
        # candidates (real bounce storm on 2026-07-06: 40 emails went out for
        # the PAUSED HR Executive job because this filter was missing).
        result = await db.execute(
            select(ShortlistEntry)
            .join(Job, Job.id == ShortlistEntry.job_id)
            .where(
                ShortlistEntry.status == ShortlistStatus.SHORTLISTED,
                Job.status == JobStatus.ACTIVE,
            )
        )
        entries = result.scalars().all()

        # Group by job
        by_job: dict[int, list[ShortlistEntry]] = {}
        for e in entries:
            by_job.setdefault(e.job_id, []).append(e)

        for job_id, job_entries in by_job.items():
            job_result = await db.execute(select(Job).where(Job.id == job_id))
            job = job_result.scalar_one_or_none()
            if not job or job.status != JobStatus.ACTIVE:
                continue

            # Route through contact_job_entries — the ONE gated path: backend
            # eligibility guard, live channel selection (the old direct
            # send_bulk_outreach here hardcoded EMAIL), per-entry SENT
            # verification before CONTACTED (it used to flip everyone), and
            # correct actual-channel history lines.
            from app.services.auto_outreach import contact_job_entries
            try:
                summary = await contact_job_entries(db, job, job_entries)
                await db.commit()
                logger.info("[SCHEDULER] Auto-outreach job %d: %s", job_id, summary)
            except Exception as exc:
                logger.error("[SCHEDULER] Outreach failed for job %d: %s", job_id, exc)
                await db.rollback()


@locked_job("followup")
async def _job_followups():
    """Every hour: send 24h-cadence follow-ups (max 3 total attempts per
    candidate-job sequence; idempotency keys make double-runs harmless).

    Gated by the same auto_outreach_enabled switch as initial outreach — when
    automated messaging is off, follow-ups are off too.
    """
    if not settings.auto_outreach_enabled:
        return
    logger.info("[SCHEDULER] Running follow-up cadence")
    async with AsyncSessionLocal() as db:
        try:
            from app.services.followup import send_followups
            summary = await send_followups(db)
            await db.commit()
            logger.info("[SCHEDULER] Follow-ups: %s", summary)
        except Exception as exc:
            logger.error("[SCHEDULER] Follow-up job failed: %s", exc)
            await db.rollback()


async def _job_schedule_interviews():
    """Every hour: advance INTERESTED candidates into interview scheduling.

    Proposes slots to anyone INTERESTED who has no open interview yet — the step
    that closes the "8 interested candidates waiting for an interview slot" stall.
    Reuses the exact guarded logic of the /cron/schedule endpoint (skips already
    confirmed/proposed, picks WhatsApp when the bridge is live else email). It is
    idempotent per candidate — a candidate with an open PROPOSED interview is
    skipped, so hourly runs never re-spam slots.

    Gated by the same auto_outreach_enabled switch as outreach; cron_schedule
    itself returns early when that flag is off.
    """
    logger.info("[SCHEDULER] Advancing INTERESTED candidates to slot proposal")
    try:
        # Lazy import avoids a circular import at module load (app.api.cron pulls
        # in services that import this module). Called directly, cron_schedule
        # bypasses the HTTP secret dependency and opens its own DB session.
        from app.api.cron import cron_schedule
        result = await cron_schedule()
        logger.info("[SCHEDULER] Interview scheduling: %s", result)
    except Exception as exc:
        logger.error("[SCHEDULER] Interview scheduling job failed: %s", exc)


@locked_job("post_interview")
async def _job_post_interview():
    """Every hour: close the loop on interviews that already happened.

    Marks CONFIRMED interviews COMPLETED 2h after they end (so they surface in
    the "Awaiting Outcome" queue for the recruiter to log a result) and nudges
    candidates who were sent slots >48h ago but never confirmed. This is the
    step whose absence left interviews stuck as CONFIRMED-in-the-past forever.
    """
    logger.info("[SCHEDULER] Running post-interview close-out")
    async with AsyncSessionLocal() as db:
        try:
            from app.services.post_interview import process_completed_interviews
            summary = await process_completed_interviews(db)
            await db.commit()
            logger.info("[SCHEDULER] Post-interview: %s", summary)
        except Exception as exc:
            logger.error("[SCHEDULER] Post-interview job failed: %s", exc)
            await db.rollback()


@locked_job("watchdog")
async def _job_watchdog():
    """Every 30 min: failure detection + SAFE self-healing.

    Runs the watchdog's safe checks only:
      • check_bridge_alive   — alerts the owner by email when the WhatsApp bridge
                               appears dead (the core failure-detection value that
                               previously never ran on this box).
      • fix_stuck_pending    — marks PENDING-over-2h messages FAILED (internal).
      • retry_failed_messages— re-queues FAILED sends (the bridge re-validates them
                               before sending — no unguarded delivery).

    Deliberately does NOT call reroute_stuck_to_email: that path emails candidates
    directly, can mis-match a candidate on a duplicate phone, and mass-mails the
    whole queue on a connection reset. It stays a manual, human-triggered action
    (/cron/watchdog runs the full cycle including reroute). watchdog.py itself is
    unchanged — this job just composes its safe pieces.
    """
    logger.info("[SCHEDULER] Running watchdog (safe checks)")
    async with AsyncSessionLocal() as db:
        try:
            from app.services.watchdog import (
                check_bridge_alive, fix_stuck_pending, retry_failed_messages,
            )
            result = {
                "bridge": await check_bridge_alive(db),
                "stuck": await fix_stuck_pending(db),
                "retry": await retry_failed_messages(db),
            }
            await db.commit()
            logger.info("[SCHEDULER] Watchdog (safe): %s", result)
        except Exception as exc:
            logger.error("[SCHEDULER] Watchdog job failed: %s", exc)
            await db.rollback()


async def _job_apna_refresh():
    """Every 12h: silently renew the Apna login token from the logged-in profile.

    The Apna JWT expires every ~7 days; refreshing twice a day keeps it always
    fresh so posted-jobs / live search never break with an expired token. A no-op
    (logs a hint) if the profile needs a one-time login. Never raises.
    """
    logger.info("[SCHEDULER] Refreshing Apna token")
    try:
        from app.services.apna_session import refresh_headless
        result = await refresh_headless()
        if result.get("ok"):
            logger.info("[SCHEDULER] Apna token refreshed (expires_at=%s)", result.get("expires_at"))
        elif result.get("needs_login"):
            logger.warning("[SCHEDULER] Apna profile needs a one-time login "
                           "(Apna Jobs page → Connect Apna). Token not refreshed.")
        else:
            logger.info("[SCHEDULER] Apna refresh skipped: %s", result.get("reason"))
    except Exception as exc:
        logger.error("[SCHEDULER] Apna refresh job failed: %s", exc)


@locked_job("reminders")
async def _job_send_reminders():
    """Daily at 8 AM UTC: send interview reminders for next-day interviews."""
    logger.info("[SCHEDULER] Sending interview reminders")
    async with AsyncSessionLocal() as db:
        try:
            count = await send_interview_reminders(db)
            await db.commit()
            logger.info("[SCHEDULER] Sent %d reminders", count)
        except Exception as exc:
            logger.error("[SCHEDULER] Reminder job failed: %s", exc)
            await db.rollback()


def start_scheduler() -> None:
    """Register all jobs and start the scheduler (called on app startup).

    Skipped automatically in serverless environments (Vercel, Lambda) — use
    Vercel Cron Jobs or an external scheduler hitting /api/v1/cron/* instead.
    """
    import os
    if os.getenv("VERCEL") or os.getenv("AWS_LAMBDA_FUNCTION_NAME"):
        logger.info(
            "Serverless environment — APScheduler skipped. "
            "Use /api/v1/cron/* endpoints with Vercel Cron or cron-job.org."
        )
        return

    scheduler.add_job(
        _job_auto_source,
        trigger=IntervalTrigger(hours=6),
        id="auto_source",
        replace_existing=True,
    )
    scheduler.add_job(
        _job_auto_outreach,
        trigger=IntervalTrigger(hours=1),
        id="auto_outreach",
        replace_existing=True,
    )
    scheduler.add_job(
        _job_followups,
        trigger=IntervalTrigger(hours=1),
        id="followups",
        replace_existing=True,
    )
    scheduler.add_job(
        _job_schedule_interviews,
        trigger=IntervalTrigger(hours=1),
        id="schedule_interviews",
        replace_existing=True,
    )
    scheduler.add_job(
        _job_post_interview,
        trigger=IntervalTrigger(hours=1),
        id="post_interview",
        replace_existing=True,
    )
    scheduler.add_job(
        _job_watchdog,
        trigger=IntervalTrigger(minutes=30),
        id="watchdog",
        replace_existing=True,
    )
    scheduler.add_job(
        _job_send_reminders,
        trigger=CronTrigger(hour=8, minute=0),
        id="send_reminders",
        replace_existing=True,
    )
    scheduler.add_job(
        _job_apna_refresh,
        trigger=IntervalTrigger(hours=12),
        id="apna_refresh",
        replace_existing=True,
    )
    scheduler.start()
    logger.info("APScheduler started with %d jobs", len(scheduler.get_jobs()))


def stop_scheduler() -> None:
    scheduler.shutdown(wait=False)
    logger.info("APScheduler stopped")
