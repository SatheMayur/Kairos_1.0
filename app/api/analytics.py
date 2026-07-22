"""Analytics API — pipeline metrics, source quality, time-in-stage."""
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.deps import get_db, get_current_user
from app.security import SessionUser
from app.models.candidate import Candidate, CandidateSource
from app.models.shortlist import ShortlistEntry, ShortlistStatus
from app.models.outreach import OutreachLog, OutreachChannel, OutreachStatus
from app.models.interview import Interview
from app.models.job import Job
from app.services.interview_status import build_interview_counts

router = APIRouter(prefix="/analytics", tags=["analytics"])


@router.get("/counts")
async def get_true_counts(db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(get_current_user)):
    """TRUE database counts for dashboard/system KPI cards.

    The templates used to compute these from capped list fetches
    (candidates?limit=1000 etc.), so every headline number silently froze at
    the cap. These are real COUNT(*) queries — never capped, never faked."""
    from app.models.job import JobStatus

    async def _count(stmt):
        return (await db.scalar(stmt)) or 0

    candidates = await _count(select(func.count()).select_from(Candidate))
    jobs_total = await _count(select(func.count()).select_from(Job))
    jobs_active = await _count(select(func.count()).select_from(Job).where(Job.status == JobStatus.ACTIVE))
    shortlist_total = await _count(select(func.count()).select_from(ShortlistEntry))
    interviews = (await db.execute(select(Interview))).scalars().all()
    interview_buckets = build_interview_counts(interviews)
    interviews_total = interview_buckets["total_records"]

    sl_by_status = {
        (s.value if hasattr(s, "value") else str(s)): n
        for s, n in (await db.execute(
            select(ShortlistEntry.status, func.count()).group_by(ShortlistEntry.status)
        )).all()
    }
    iv_by_status = {
        (s.value if hasattr(s, "value") else str(s)): n
        for s, n in (await db.execute(
            select(Interview.status, func.count()).group_by(Interview.status)
        )).all()
    }
    ol_by_status = {
        (s.value if hasattr(s, "value") else str(s)): n
        for s, n in (await db.execute(
            select(OutreachLog.status, func.count()).group_by(OutreachLog.status)
        )).all()
    }

    from app.config import get_settings
    settings = get_settings()
    return {
        "candidates": candidates,
        "jobs": jobs_total,
        "jobs_active": jobs_active,
        "shortlist": shortlist_total,
        "shortlist_by_status": sl_by_status,
        "interviews": interviews_total,
        "interviews_by_status": iv_by_status,
        "interview_buckets": interview_buckets,
        "outreach_total": sum(ol_by_status.values()),
        "outreach_by_status": ol_by_status,
        "email_configured": bool(settings.smtp_password or settings.apps_script_web_app_url),
    }


@router.get("/overview")
async def get_analytics_overview(db: AsyncSession = Depends(get_db), _user: SessionUser = Depends(get_current_user)):
    """Full analytics overview: pipeline funnel, source quality, hiring velocity."""

    # ── All shortlist entries ────────────────────────────────────────────────
    sl_res = await db.execute(select(ShortlistEntry))
    entries = sl_res.scalars().all()

    # ── Pipeline funnel (CUMULATIVE: "ever reached this stage") ───────────────
    # Current status alone is misleading — a candidate shortlisted→contacted no
    # longer has SHORTLISTED status, so Shortlisted would read lower than
    # Contacted. We rank by current status and recover stages lost to status
    # overwrites/resets using durable evidence: an OutreachLog that was actually
    # SENT/REPLIED ⇒ reached Contacted; an Interview row ⇒ reached Interview.
    _ol = (await db.execute(
        select(OutreachLog.candidate_id, OutreachLog.job_id, OutreachLog.status)
    )).all()
    contacted_keys = {
        (cid, jid) for cid, jid, st in _ol
        if st in (OutreachStatus.SENT, OutreachStatus.REPLIED)
    }
    _iv = (await db.execute(select(Interview.candidate_id, Interview.job_id))).all()
    interview_keys = {(cid, jid) for cid, jid in _iv}

    STATUS_RANK = {
        ShortlistStatus.PENDING: 0, ShortlistStatus.REJECTED: 0,
        ShortlistStatus.SHORTLISTED: 1, ShortlistStatus.CONTACTED: 2,
        ShortlistStatus.INTERESTED: 3, ShortlistStatus.INTERVIEW_SCHEDULED: 4,
        ShortlistStatus.HIRED: 5,
    }
    # DROPPED means they were contacted then dropped → still reached Contacted.
    if hasattr(ShortlistStatus, "DROPPED"):
        STATUS_RANK[ShortlistStatus.DROPPED] = 2

    def reached_rank(e) -> int:
        r = STATUS_RANK.get(e.status, 0)
        key = (e.candidate_id, e.job_id)
        if key in contacted_keys:
            r = max(r, 2)
        if key in interview_keys:
            r = max(r, 4)
        return r

    ranks = [reached_rank(e) for e in entries]
    funnel = [
        {"stage": "Shortlisted",         "count": sum(1 for r in ranks if r >= 1)},
        {"stage": "Contacted",           "count": sum(1 for r in ranks if r >= 2)},
        {"stage": "Interested",          "count": sum(1 for r in ranks if r >= 3)},
        {"stage": "Interview Scheduled", "count": sum(1 for r in ranks if r >= 4)},
        {"stage": "Hired",               "count": sum(1 for r in ranks if r >= 5)},
    ]
    # Percentages are relative to the TOP of the funnel (Shortlisted) — proper
    # funnel conversion, not a share-of-sum.
    top = funnel[0]["count"]
    for f in funnel:
        f["pct"] = round(f["count"] / top * 100, 1) if top else 0
    total_in_pipeline = top

    # ── Source quality ───────────────────────────────────────────────────────
    cand_res = await db.execute(select(Candidate))
    candidates = cand_res.scalars().all()
    cand_map = {c.id: c for c in candidates}

    source_stats = {}
    for e in entries:
        c = cand_map.get(e.candidate_id)
        src = c.source.value if c and c.source else "MANUAL"
        if src not in source_stats:
            source_stats[src] = {"total": 0, "shortlisted": 0, "contacted": 0, "hired": 0, "scores": []}
        source_stats[src]["total"] += 1
        if e.status in (ShortlistStatus.SHORTLISTED, ShortlistStatus.CONTACTED,
                        ShortlistStatus.INTERESTED, ShortlistStatus.INTERVIEW_SCHEDULED, ShortlistStatus.HIRED):
            source_stats[src]["shortlisted"] += 1
        if e.status in (ShortlistStatus.CONTACTED, ShortlistStatus.INTERESTED,
                        ShortlistStatus.INTERVIEW_SCHEDULED, ShortlistStatus.HIRED):
            source_stats[src]["contacted"] += 1
        if e.status == ShortlistStatus.HIRED:
            source_stats[src]["hired"] += 1
        if e.score:
            source_stats[src]["scores"].append(e.score)

    source_rows = []
    for src, s in source_stats.items():
        avg_score = round(sum(s["scores"]) / len(s["scores"]), 1) if s["scores"] else 0
        shortlist_rate = round(s["shortlisted"] / s["total"] * 100, 0) if s["total"] else 0
        source_rows.append({
            "source": src,
            "total_candidates": s["total"],
            "shortlisted": s["shortlisted"],
            "shortlist_rate": shortlist_rate,
            "avg_score": avg_score,
            "hired": s["hired"],
        })
    source_rows.sort(key=lambda x: x["shortlist_rate"], reverse=True)

    # ── Per-job stats ────────────────────────────────────────────────────────
    job_res = await db.execute(select(Job))
    jobs = {j.id: j for j in job_res.scalars().all()}

    job_stats = {}
    for e in entries:
        jid = e.job_id
        if jid not in job_stats:
            j = jobs.get(jid)
            job_stats[jid] = {
                "job_id": jid,
                "title": j.title if j else f"Job #{jid}",
                "total": 0, "shortlisted": 0, "contacted": 0,
                "interested": 0, "scheduled": 0, "hired": 0, "rejected": 0,
            }
        job_stats[jid]["total"] += 1
        s = e.status
        if s == ShortlistStatus.SHORTLISTED: job_stats[jid]["shortlisted"] += 1
        elif s == ShortlistStatus.CONTACTED:  job_stats[jid]["contacted"] += 1
        elif s == ShortlistStatus.INTERESTED:  job_stats[jid]["interested"] += 1
        elif s == ShortlistStatus.INTERVIEW_SCHEDULED: job_stats[jid]["scheduled"] += 1
        elif s == ShortlistStatus.HIRED:       job_stats[jid]["hired"] += 1
        elif s == ShortlistStatus.REJECTED:    job_stats[jid]["rejected"] += 1

    # ── WhatsApp reply rate ──────────────────────────────────────────────────
    ol_res = await db.execute(
        select(OutreachLog).where(OutreachLog.channel == OutreachChannel.WHATSAPP)
    )
    wa_logs = ol_res.scalars().all()
    wa_sent    = sum(1 for l in wa_logs if l.status in (OutreachStatus.SENT, OutreachStatus.REPLIED))
    wa_replied = sum(1 for l in wa_logs if l.status == OutreachStatus.REPLIED)
    wa_reply_rate = round(wa_replied / wa_sent * 100, 1) if wa_sent else 0

    # ── Email reply rate ─────────────────────────────────────────────────────
    em_res = await db.execute(
        select(OutreachLog).where(OutreachLog.channel == OutreachChannel.EMAIL)
    )
    em_logs = em_res.scalars().all()
    em_sent    = sum(1 for l in em_logs if l.status in (OutreachStatus.SENT, OutreachStatus.REPLIED))
    em_replied = sum(1 for l in em_logs if l.status == OutreachStatus.REPLIED)
    em_reply_rate = round(em_replied / em_sent * 100, 1) if em_sent else 0

    # ── Interview stats ──────────────────────────────────────────────────────
    iv_res = await db.execute(select(Interview))
    interviews = iv_res.scalars().all()
    interview_buckets = build_interview_counts(interviews)
    iv_total = interview_buckets["total_records"]
    iv_confirmed = interview_buckets["confirmed_upcoming"]
    iv_completed = interview_buckets["completed"]
    iv_no_show = interview_buckets["no_show"]

    # ── Score distribution ───────────────────────────────────────────────────
    all_scores = [e.score for e in entries if e.score is not None]
    score_buckets = {"90+": 0, "75-89": 0, "60-74": 0, "40-59": 0, "<40": 0}
    for s in all_scores:
        if s >= 90: score_buckets["90+"] += 1
        elif s >= 75: score_buckets["75-89"] += 1
        elif s >= 60: score_buckets["60-74"] += 1
        elif s >= 40: score_buckets["40-59"] += 1
        else: score_buckets["<40"] += 1

    # ── Recruitment Velocity & Time-in-Stage calculations ───────────────────
    from app.models.shortlist import ShortlistStatusHistory

    res_history = await db.execute(
        select(ShortlistStatusHistory).order_by(
            ShortlistStatusHistory.shortlist_entry_id,
            ShortlistStatusHistory.changed_at
        )
    )
    history_events = res_history.scalars().all()

    events_by_entry = {}
    for ev in history_events:
        events_by_entry.setdefault(ev.shortlist_entry_id, []).append(ev)

    t_shortlist_to_contact = []
    t_contact_to_interest = []
    t_interest_to_interview = []
    t_interview_to_hire = []
    t_shortlist_to_hire = []
    t_shortlist_to_reject = []

    for entry_id, evs in events_by_entry.items():
        start = evs[0].changed_at
        ts_shortlisted = start
        ts_contacted = None
        ts_interested = None
        ts_interview = None
        ts_hired = None
        ts_rejected = None

        for ev in evs:
            if ev.to_status == ShortlistStatus.SHORTLISTED and ts_shortlisted == start:
                ts_shortlisted = ev.changed_at
            elif ev.to_status == ShortlistStatus.CONTACTED and ts_contacted is None:
                ts_contacted = ev.changed_at
            elif ev.to_status == ShortlistStatus.INTERESTED and ts_interested is None:
                ts_interested = ev.changed_at
            elif ev.to_status in (ShortlistStatus.INTERVIEW_PENDING, ShortlistStatus.INTERVIEW_CONFIRMED, ShortlistStatus.INTERVIEW_SCHEDULED) and ts_interview is None:
                ts_interview = ev.changed_at
            elif ev.to_status in (ShortlistStatus.HIRED, ShortlistStatus.JOINED) and ts_hired is None:
                ts_hired = ev.changed_at
            elif ev.to_status in (ShortlistStatus.REJECTED, ShortlistStatus.NOT_SUITABLE) and ts_rejected is None:
                ts_rejected = ev.changed_at

        # Calculate transition intervals (in days)
        if ts_contacted and ts_shortlisted and ts_contacted >= ts_shortlisted:
            t_shortlist_to_contact.append((ts_contacted - ts_shortlisted).total_seconds() / 86400.0)
        if ts_interested and ts_contacted and ts_interested >= ts_contacted:
            t_contact_to_interest.append((ts_interested - ts_contacted).total_seconds() / 86400.0)
        if ts_interview and ts_interested and ts_interview >= ts_interested:
            t_interest_to_interview.append((ts_interview - ts_interested).total_seconds() / 86400.0)
        if ts_hired and ts_interview and ts_hired >= ts_interview:
            t_interview_to_hire.append((ts_hired - ts_interview).total_seconds() / 86400.0)

        # Overall velocity
        if ts_hired and ts_shortlisted and ts_hired >= ts_shortlisted:
            t_shortlist_to_hire.append((ts_hired - ts_shortlisted).total_seconds() / 86400.0)
        if ts_rejected and ts_shortlisted and ts_rejected >= ts_shortlisted:
            t_shortlist_to_reject.append((ts_rejected - ts_shortlisted).total_seconds() / 86400.0)

    def avg_days(lst):
        return round(sum(lst) / len(lst), 1) if lst else 0.0

    velocity = {
        "shortlist_to_contact_days": avg_days(t_shortlist_to_contact),
        "contact_to_interest_days": avg_days(t_contact_to_interest),
        "interest_to_interview_days": avg_days(t_interest_to_interview),
        "interview_to_hire_days": avg_days(t_interview_to_hire),
        "avg_time_to_hire_days": avg_days(t_shortlist_to_hire),
        "avg_time_to_reject_days": avg_days(t_shortlist_to_reject),
    }

    return {
        "summary": {
            "total_candidates": len(candidates),
            "total_in_pipeline": total_in_pipeline,
            "total_hired": sum(1 for e in entries if e.status == ShortlistStatus.HIRED),
            "total_rejected": sum(1 for e in entries if e.status == ShortlistStatus.REJECTED),
            "avg_score": round(sum(all_scores) / len(all_scores), 1) if all_scores else 0,
        },
        "funnel": funnel,
        "sources": source_rows,
        "jobs": list(job_stats.values()),
        "outreach": {
            "wa_sent": wa_sent, "wa_replied": wa_replied, "wa_reply_rate": wa_reply_rate,
            "em_sent": em_sent, "em_replied": em_replied, "em_reply_rate": em_reply_rate,
        },
        "interviews": {
            "total": iv_total, "confirmed": iv_confirmed,
            "completed": iv_completed, "no_show": iv_no_show,
        },
        "score_distribution": score_buckets,
        "velocity": velocity,
    }


@router.get("/outreach-reconciliation")
async def outreach_reconciliation(
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
    _user: SessionUser = Depends(get_current_user),
):
    """Read-only audit of legacy candidate-job records with inconsistencies
    (KEYUR PATIL incident class, 2026-07-10). Changes nothing, sends nothing —
    HR reviews these; automation already refuses to touch them.

    Patterns: never-evaluated score-0 entries that were shortlisted/contacted,
    outreach sent without evaluation, blank relationship provenance, wrong
    channel in history text, CONTACTED without a successful send, jobs missing
    a company.
    """
    from sqlalchemy import text as sa_text

    async def rows(sql: str):
        return [dict(r._mapping) for r in (await db.execute(sa_text(sql))) ]

    score0_active = await rows(f"""
        SELECT s.id AS entry_id, s.candidate_id, c.name, s.job_id, j.title AS job,
               s.status, s.relationship_type
        FROM shortlist s JOIN candidates c ON c.id=s.candidate_id
        JOIN jobs j ON j.id=s.job_id
        WHERE s.score=0 AND s.status IN ('SHORTLISTED','CONTACTED')
        ORDER BY s.id DESC LIMIT {max(1, min(limit, 500))}""")

    contacted_no_send = await rows(f"""
        SELECT s.id AS entry_id, s.candidate_id, c.name, s.job_id, j.title AS job
        FROM shortlist s JOIN candidates c ON c.id=s.candidate_id
        JOIN jobs j ON j.id=s.job_id
        WHERE s.status='CONTACTED' AND NOT EXISTS (
            SELECT 1 FROM outreach_log o
            WHERE o.candidate_id=s.candidate_id AND o.job_id=s.job_id AND o.status='SENT')
        ORDER BY s.id DESC LIMIT {max(1, min(limit, 500))}""")

    wrong_channel_history = await rows(f"""
        SELECT DISTINCT s.id AS entry_id, s.candidate_id, c.name, s.job_id, h.reason
        FROM shortlist_status_history h
        JOIN shortlist s ON s.id=h.shortlist_entry_id
        JOIN candidates c ON c.id=s.candidate_id
        WHERE h.reason LIKE '%via EMAIL%' AND COALESCE(c.email,'')=''
        ORDER BY s.id DESC LIMIT {max(1, min(limit, 500))}""")

    async def count(sql: str) -> int:
        return (await db.execute(sa_text(sql))).scalar() or 0

    return {
        "read_only": True,
        "counts": {
            "score0_but_shortlisted_or_contacted": await count(
                "SELECT COUNT(*) FROM shortlist WHERE score=0 AND status IN ('SHORTLISTED','CONTACTED')"),
            "score0_with_outreach_sent": await count(
                """SELECT COUNT(*) FROM shortlist s WHERE s.score=0 AND EXISTS (
                   SELECT 1 FROM outreach_log o WHERE o.candidate_id=s.candidate_id
                   AND o.job_id=s.job_id AND o.status='SENT')"""),
            "relationship_type_missing": await count(
                "SELECT COUNT(*) FROM shortlist WHERE relationship_type IS NULL"),
            "email_history_but_no_email": await count(
                """SELECT COUNT(DISTINCT s.id) FROM shortlist_status_history h
                   JOIN shortlist s ON s.id=h.shortlist_entry_id
                   JOIN candidates c ON c.id=s.candidate_id
                   WHERE h.reason LIKE '%via EMAIL%' AND COALESCE(c.email,'')=''"""),
            "contacted_without_successful_send": await count(
                """SELECT COUNT(*) FROM shortlist s WHERE s.status='CONTACTED'
                   AND NOT EXISTS (SELECT 1 FROM outreach_log o
                   WHERE o.candidate_id=s.candidate_id AND o.job_id=s.job_id AND o.status='SENT')"""),
            "jobs_without_company": await count(
                "SELECT COUNT(*) FROM jobs WHERE COALESCE(company,'')=''"),
        },
        "score0_active_sample": score0_active,
        "contacted_without_send_sample": contacted_no_send,
        "wrong_channel_history_sample": wrong_channel_history,
        "note": ("Legacy records are preserved as-is; automated outreach refuses them "
                 "(RELATIONSHIP_TYPE_MISSING / rule gates). Advance them only via HR review."),
    }
