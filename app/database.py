"""SQLAlchemy async engine, session factory, and Base."""
import asyncio
import logging
import os
import re

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool
from app.config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)

# Neon provides two URLs:
#   DATABASE_URL         = pooled (PgBouncer) — incompatible with SQLAlchemy prepared statements
#   DATABASE_URL_UNPOOLED = direct connection  — correct for SQLAlchemy/asyncpg
# Prefer the unpooled URL when available.
_db_url = (
    os.environ.get("DATABASE_URL_UNPOOLED")
    or os.environ.get("POSTGRES_URL_NON_POOLING")
    or settings.database_url
)

_is_postgres = _db_url.startswith("postgresql") or _db_url.startswith("postgres")

if _is_postgres:
    # Rewrite to asyncpg driver scheme
    _db_url = re.sub(r"^postgres(ql)?://", "postgresql+asyncpg://", _db_url)

    # asyncpg does not understand sslmode= in the URL — strip it and pass ssl via connect_args
    _db_url = re.sub(r"[?&]sslmode=[^&]*", "", _db_url).rstrip("?")

# SQLite: 30s driver-level lock wait — concurrent writers (bridge poll every 3s,
# relay heartbeat, UI) otherwise surface "database is locked" after the 5s default.
# Postgres: external hosts (Neon etc.) need TLS; an in-network docker Postgres
# has none — DATABASE_SSL=disable turns the requirement off (set in docker-compose).
_pg_ssl_disabled = os.environ.get("DATABASE_SSL", "require").strip().lower() in {"disable", "off", "false"}
_connect_args = (
    ({} if _pg_ssl_disabled else {"ssl": "require"}) if _is_postgres else {"timeout": 30}
)

engine = create_async_engine(
    _db_url,
    echo=settings.app_env == "development",
    future=True,
    connect_args=_connect_args,
    # On Vercel serverless, holding a connection pool per function instance can
    # exhaust Neon's connection limit across many instances and cause intermittent
    # FUNCTION_INVOCATION_FAILED (500) errors. NullPool opens/closes a fresh
    # connection per request — the documented best practice for serverless + Neon.
    **({"poolclass": NullPool} if _is_postgres else {}),
)

if not _is_postgres:
    from sqlalchemy import event

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):
        # WAL lets readers and one writer coexist instead of fighting for the
        # single rollback-journal lock; busy_timeout retries instead of erroring.
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.execute("PRAGMA synchronous=NORMAL")
        # SQLite defaults foreign keys OFF per-connection. Turn them ON so the
        # FK constraints the schema already declares are actually enforced —
        # ghost rows (shortlist/interview pointing at a missing candidate/job)
        # are rejected, and shortlist_status_history cascades on delete. All
        # delete paths already remove child rows first, so this breaks nothing.
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


def _import_models() -> None:
    import app.models.candidate     # noqa: F401
    import app.models.job           # noqa: F401
    import app.models.shortlist     # noqa: F401
    import app.models.interview     # noqa: F401
    import app.models.outreach      # noqa: F401
    import app.models.wa_queue      # noqa: F401
    import app.models.wa_connection # noqa: F401
    import app.models.watchdog      # noqa: F401
    import app.models.error_log     # noqa: F401
    import app.models.daily_plan    # noqa: F401
    import app.models.conversation  # noqa: F401
    import app.models.app_setting   # noqa: F401
    import app.models.resume_doc     # noqa: F401
    import app.models.jd_doc         # noqa: F401
    import app.models.agent_memory   # noqa: F401
    import app.models.wa_inbound      # noqa: F401
    import app.models.user            # noqa: F401
    import app.models.naukri_credit_event  # noqa: F401
    import app.models.source_usage_transaction  # noqa: F401
    import app.models.conversation_event  # noqa: F401
    import app.models.sender_identity     # noqa: F401


# Schema is ensured lazily on first DB use. Vercel's serverless runtime does not
# reliably run FastAPI's startup/lifespan, so we cannot depend on init_db() alone.
#
# _schema_ready is an in-process flag — worthless on Vercel, where every cold
# start is a brand-new process. Without a DB-persisted marker, ensure_schema()'s
# full migration/backfill battery (schema create_all, column backfills, shortlist
# dedupe, ownership/interview-state backfills — a dozen+ statements) re-runs on
# EVERY cold start, burning real Active CPU for no reason since it's a no-op
# after the first genuine run. SCHEMA_VERSION below is checked against a row in
# app_settings (which survives across processes) so it actually runs once.
_schema_lock = asyncio.Lock()
_schema_ready = False
SCHEMA_MARKER_KEY = "schema_migration_version"
SCHEMA_VERSION = "4"  # v4: additive sender_identity_check / identity_review tables (create_all only, no data migration)


async def _get_schema_marker() -> str | None:
    """Cheap read-only check; returns None on a fresh DB (app_settings doesn't exist yet)."""
    try:
        async with engine.connect() as conn:
            result = await conn.exec_driver_sql(
                f"SELECT value FROM app_settings WHERE key = '{SCHEMA_MARKER_KEY}'"
            )
            row = result.first()
            return row[0] if row else None
    except Exception:
        return None


async def _set_schema_marker() -> None:
    try:
        async with engine.connect() as conn:
            if _is_postgres:
                conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            existing = await conn.exec_driver_sql(
                f"SELECT 1 FROM app_settings WHERE key = '{SCHEMA_MARKER_KEY}'"
            )
            if existing.first():
                await conn.exec_driver_sql(
                    f"UPDATE app_settings SET value = '{SCHEMA_VERSION}', "
                    f"updated_at = CURRENT_TIMESTAMP WHERE key = '{SCHEMA_MARKER_KEY}'"
                )
            else:
                await conn.exec_driver_sql(
                    "INSERT INTO app_settings (key, value, updated_at) VALUES "
                    f"('{SCHEMA_MARKER_KEY}', '{SCHEMA_VERSION}', CURRENT_TIMESTAMP)"
                )
            if not _is_postgres:
                await conn.commit()
    except Exception:
        logger.warning("Failed to persist schema migration marker", exc_info=True)


async def _dedupe_and_reconcile_in_session(db: AsyncSession) -> None:
    """The actual cleanup, operating on a caller-provided session.

    1. DEDUPE: collapse duplicate (candidate_id, job_id) shortlist rows to the
       single best one. "Best" = most-advanced status, tie-break highest score,
       then lowest id. The losers are deleted so the unique index can be created.
    2. RECONCILE: any entry marked INTERVIEW_SCHEDULED with no backing Interview
       row (one with a real scheduled_at) is downgraded to its prior sensible
       status — CONTACTED if a sent OutreachLog exists, else SHORTLISTED.

    Uses the ORM so it works identically on sqlite and Postgres.
    """
    from sqlalchemy import select, delete
    from app.models.shortlist import ShortlistEntry, ShortlistStatus, STATUS_RANK
    from app.models.interview import Interview
    from app.models.outreach import OutreachLog, OutreachStatus

    entries = (await db.execute(select(ShortlistEntry))).scalars().all()
    if not entries:
        return

    # ── 1. Dedupe ───────────────────────────────────────────────────────────
    by_pair: dict[tuple[int, int], list[ShortlistEntry]] = {}
    for e in entries:
        by_pair.setdefault((e.candidate_id, e.job_id), []).append(e)

    loser_ids: list[int] = []
    for rows in by_pair.values():
        if len(rows) < 2:
            continue
        # Pick the winner: most advanced, then highest score, then lowest id.
        rows_sorted = sorted(
            rows,
            key=lambda r: (STATUS_RANK.get(r.status, 0), r.score or 0.0, -r.id),
            reverse=True,
        )
        loser_ids.extend(r.id for r in rows_sorted[1:])

    if loser_ids:
        await db.execute(delete(ShortlistEntry).where(ShortlistEntry.id.in_(loser_ids)))
        await db.commit()

    # ── 2. Reconcile INTERVIEW_SCHEDULED with no backing interview ───────────
    scheduled = (await db.execute(
        select(ShortlistEntry).where(
            ShortlistEntry.status == ShortlistStatus.INTERVIEW_SCHEDULED
        )
    )).scalars().all()

    changed = False
    for entry in scheduled:
        iv = (await db.execute(
            select(Interview).where(
                Interview.candidate_id == entry.candidate_id,
                Interview.job_id == entry.job_id,
                Interview.scheduled_at.isnot(None),
            )
        )).scalars().first()
        if iv:
            continue  # backing interview exists — leave it alone

        # No real interview → fall back to the most sensible earlier status.
        sent_log = (await db.execute(
            select(OutreachLog).where(
                OutreachLog.candidate_id == entry.candidate_id,
                OutreachLog.job_id == entry.job_id,
                OutreachLog.status == OutreachStatus.SENT,
            )
        )).scalars().first()
        entry.status = (
            ShortlistStatus.CONTACTED if sent_log else ShortlistStatus.SHORTLISTED
        )
        changed = True

    if changed:
        await db.commit()


async def _dedupe_and_reconcile_shortlist(db: AsyncSession | None = None) -> None:
    """Startup cleanup wrapper. Idempotent; safe to run on every boot.

    Opens its own session when called without one (the schema-bootstrap path);
    tests pass their own session so the cleanup runs against the test DB.
    """
    if db is not None:
        await _dedupe_and_reconcile_in_session(db)
        return
    async with AsyncSessionLocal() as own:
        await _dedupe_and_reconcile_in_session(own)


async def _ensure_job_lifecycle_columns() -> None:
    """Add lifecycle timestamp columns to existing jobs tables.

    Fresh databases get these from create_all(). Existing local sqlite databases
    need explicit ALTER TABLE because create_all() never adds columns.
    """
    ts_columns = ("opened_at", "paused_at", "closed_at", "reopened_at", "deactivated_at")
    str_columns = {"deactivation_reason": "VARCHAR(50)"}
    if _is_postgres:
        try:
            async with engine.connect() as conn:
                conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
                for col in ts_columns:
                    await conn.exec_driver_sql(f"ALTER TABLE jobs ADD COLUMN IF NOT EXISTS {col} TIMESTAMP")
                for col, coltype in str_columns.items():
                    await conn.exec_driver_sql(f"ALTER TABLE jobs ADD COLUMN IF NOT EXISTS {col} {coltype}")
                await conn.exec_driver_sql("UPDATE jobs SET opened_at = created_at WHERE opened_at IS NULL")
                await conn.exec_driver_sql(
                    "UPDATE jobs SET paused_at = updated_at WHERE status = 'PAUSED' AND paused_at IS NULL"
                )
                await conn.exec_driver_sql(
                    "UPDATE jobs SET closed_at = updated_at WHERE status = 'CLOSED' AND closed_at IS NULL"
                )
                await conn.exec_driver_sql(
                    "UPDATE jobs SET deactivation_reason = status WHERE status IN ('PAUSED','CLOSED') AND deactivation_reason IS NULL"
                )
                await conn.exec_driver_sql(
                    "UPDATE jobs SET deactivated_at = COALESCE(paused_at, closed_at, updated_at) WHERE status IN ('PAUSED','CLOSED') AND deactivated_at IS NULL"
                )
        except Exception:
            pass
        return

    try:
        async with engine.connect() as conn:
            existing = {
                row[1]
                for row in (await conn.exec_driver_sql("PRAGMA table_info(jobs)")).fetchall()
            }
            for col in ts_columns:
                if col not in existing:
                    await conn.exec_driver_sql(f"ALTER TABLE jobs ADD COLUMN {col} TIMESTAMP")
            for col, coltype in str_columns.items():
                if col not in existing:
                    await conn.exec_driver_sql(f"ALTER TABLE jobs ADD COLUMN {col} {coltype}")
            await conn.exec_driver_sql("UPDATE jobs SET opened_at = created_at WHERE opened_at IS NULL")
            await conn.exec_driver_sql(
                "UPDATE jobs SET paused_at = updated_at WHERE status = 'PAUSED' AND paused_at IS NULL"
            )
            await conn.exec_driver_sql(
                "UPDATE jobs SET closed_at = updated_at WHERE status = 'CLOSED' AND closed_at IS NULL"
            )
            await conn.exec_driver_sql(
                "UPDATE jobs SET deactivation_reason = status WHERE status IN ('PAUSED','CLOSED') AND deactivation_reason IS NULL"
            )
            await conn.exec_driver_sql(
                "UPDATE jobs SET deactivated_at = COALESCE(paused_at, closed_at, updated_at) WHERE status IN ('PAUSED','CLOSED') AND deactivated_at IS NULL"
            )
            await conn.commit()
    except Exception:
        pass


async def _ensure_conversation_ownership_backfill() -> None:
    """Backfill ownership columns on existing rows (both dialects).

    Legacy conversations become AI_OWNED except live escalations: a thread the
    agent already handed to a human (status NEEDS_HUMAN) becomes SHARED_ASSIST
    so the new gate keeps honouring that handoff. Legacy queue rows get
    origin=SYSTEM — they pass the ownership gate (only AI rows face it) but
    keep the existing job/candidate just-in-time checks.
    """
    false_lit = "false" if _is_postgres else "0"
    stmts = [
        "UPDATE conversation SET owner_mode = CASE WHEN status = 'NEEDS_HUMAN' "
        "THEN 'SHARED_ASSIST' ELSE 'AI_OWNED' END WHERE owner_mode IS NULL",
        "UPDATE conversation SET auto_reply_enabled = CASE WHEN status = 'NEEDS_HUMAN' "
        f"THEN {false_lit} ELSE {'true' if _is_postgres else '1'} END WHERE auto_reply_enabled IS NULL",
        "UPDATE conversation SET version = 0 WHERE version IS NULL",
        f"UPDATE conversation SET keep_human = {false_lit} WHERE keep_human IS NULL",
        "UPDATE wa_queue SET origin = 'SYSTEM' WHERE origin IS NULL",
        f"UPDATE wa_queue SET requires_approval = {false_lit} WHERE requires_approval IS NULL",
    ]
    try:
        async with engine.connect() as conn:
            if _is_postgres:
                conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            for stmt in stmts:
                try:
                    await conn.exec_driver_sql(stmt)
                except Exception:
                    pass
            if not _is_postgres:
                await conn.commit()
    except Exception:
        pass


async def _ensure_interview_round_values() -> None:
    """Add newer enum values before metadata reconciliation on existing Postgres DBs."""
    if not _is_postgres:
        return
    try:
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.exec_driver_sql("ALTER TYPE interviewround ADD VALUE IF NOT EXISTS 'FACE_TO_FACE'")
            for value in (
                "DRAFT",
                "AWAITING_CONFIRMATION",
                "RESCHEDULE_REQUESTED",
                "RESCHEDULED_CONFIRMED",
                "DECLINED",
                "EXPIRED",
            ):
                await conn.exec_driver_sql(
                    f"ALTER TYPE interviewstatus ADD VALUE IF NOT EXISTS '{value}'"
                )
    except Exception:
        logger.warning("Failed to add new interview enum values (will retry next startup)", exc_info=True)


async def _ensure_interview_state_backfill() -> None:
    """Backfill interview confirmation/lifecycle columns on existing rows."""
    try:
        async with engine.connect() as conn:
            if _is_postgres:
                conn = await conn.execution_options(isolation_level="AUTOCOMMIT")

            await conn.exec_driver_sql(
                """
                UPDATE interviews
                SET candidate_confirmation_status = CASE
                    WHEN status IN ('CONFIRMED','RESCHEDULED_CONFIRMED','COMPLETED','NO_SHOW') THEN 'CONFIRMED'
                    WHEN status = 'DECLINED' THEN 'DECLINED'
                    WHEN status = 'EXPIRED' THEN 'EXPIRED'
                    WHEN status = 'RESCHEDULE_REQUESTED' THEN 'RESCHEDULE_REQUESTED'
                    WHEN status = 'CANCELLED' THEN 'CANCELLED'
                    ELSE 'PENDING'
                END
                WHERE candidate_confirmation_status IS NULL
                """
            )
            await conn.exec_driver_sql(
                "UPDATE interviews SET proposed_at = created_at "
                "WHERE proposed_at IS NULL AND status IN "
                "('PROPOSED','AWAITING_CONFIRMATION','RESCHEDULED','RESCHEDULE_REQUESTED')"
            )
            await conn.exec_driver_sql(
                "UPDATE interviews SET confirmed_at = COALESCE(updated_at, scheduled_at, created_at) "
                "WHERE confirmed_at IS NULL AND status IN ('CONFIRMED','RESCHEDULED_CONFIRMED','COMPLETED','NO_SHOW')"
            )
            await conn.exec_driver_sql(
                "UPDATE interviews SET completed_at = COALESCE(updated_at, scheduled_at, created_at) "
                "WHERE completed_at IS NULL AND status = 'COMPLETED'"
            )
            await conn.exec_driver_sql(
                "UPDATE interviews SET no_show_at = COALESCE(updated_at, scheduled_at, created_at) "
                "WHERE no_show_at IS NULL AND status = 'NO_SHOW'"
            )
            await conn.exec_driver_sql(
                "UPDATE interviews SET cancelled_at = COALESCE(updated_at, created_at) "
                "WHERE cancelled_at IS NULL AND status = 'CANCELLED'"
            )
            await conn.exec_driver_sql(
                "UPDATE interviews SET declined_at = COALESCE(updated_at, created_at) "
                "WHERE declined_at IS NULL AND status = 'DECLINED'"
            )
            await conn.exec_driver_sql(
                "UPDATE interviews SET expired_at = COALESCE(updated_at, created_at) "
                "WHERE expired_at IS NULL AND status = 'EXPIRED'"
            )
            await conn.exec_driver_sql(
                "UPDATE interviews SET confirmation_attempt_count = 0 "
                "WHERE confirmation_attempt_count IS NULL"
            )
            if not _is_postgres:
                await conn.commit()
    except Exception:
        logger.warning(
            "Interview state backfill did not complete — some rows may keep "
            "NULL candidate_confirmation_status/lifecycle timestamps until next startup",
            exc_info=True,
        )


async def ensure_schema() -> None:
    """Create tables and backfill any missing columns. Idempotent; runs once per DB
    (tracked via a DB-persisted marker, not just the in-process _schema_ready flag —
    see SCHEMA_VERSION above), so a Vercel cold start doesn't redo it.

    Each statement runs in AUTOCOMMIT so one failure can't abort the rest (a shared
    transaction would poison every later statement after the first error)."""
    global _schema_ready
    if _schema_ready:
        return
    async with _schema_lock:
        if _schema_ready:
            return
        if await _get_schema_marker() == SCHEMA_VERSION:
            _schema_ready = True
            return
        _import_models()
        await _ensure_interview_round_values()
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        except Exception:
            pass

        await _ensure_job_lifecycle_columns()

        # Clean up the shortlist table BEFORE we add the unique index: collapse
        # any duplicate (candidate_id, job_id) rows down to the single best one,
        # and downgrade any INTERVIEW_SCHEDULED entry that has no backing interview.
        # Runs on every dialect so local sqlite stays clean too (the index itself
        # is only created on Postgres below; sqlite gets the constraint from
        # create_all on a fresh DB).
        try:
            await _dedupe_and_reconcile_shortlist()
        except Exception:
            pass

        if _is_postgres:
            # Add the unique index now that duplicates are gone. IF NOT EXISTS so
            # re-runs are no-ops; wrapped so a failure can never crash startup.
            try:
                async with engine.connect() as conn:
                    conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
                    await conn.exec_driver_sql(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_shortlist_candidate_job "
                        "ON shortlist (candidate_id, job_id)"
                    )
                    # Duplicate-send guard for the follow-up cadence (NULLs exempt)
                    await conn.exec_driver_sql(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_outreach_idempotency "
                        "ON outreach_log (idempotency_key)"
                    )
            except Exception:
                pass

            # Every column the models declare → ADD COLUMN IF NOT EXISTS (no-op if present).
            # Known columns with defaults go first so they get the right default.
            stmts = [
                "ALTER TABLE wa_queue ADD COLUMN IF NOT EXISTS retry_count INTEGER DEFAULT 0",
                "ALTER TABLE wa_queue ADD COLUMN IF NOT EXISTS last_retry_at TIMESTAMP",
                "ALTER TABLE wa_connection ADD COLUMN IF NOT EXISTS last_poll_at TIMESTAMP",
                "ALTER TABLE wa_connection ADD COLUMN IF NOT EXISTS pending_command VARCHAR(20)",
                # Just-in-time validation: trace each queued message back to its job/candidate
                "ALTER TABLE wa_queue ADD COLUMN IF NOT EXISTS job_id INTEGER REFERENCES jobs(id)",
                "ALTER TABLE wa_queue ADD COLUMN IF NOT EXISTS candidate_id INTEGER REFERENCES candidates(id)",
                "ALTER TABLE wa_queue ADD COLUMN IF NOT EXISTS cancel_reason TEXT",
            ]
            # Add CANCELLED to the wa_queue status enum (PostgreSQL enums are fixed sets)
            try:
                async with engine.connect() as conn:
                    conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
                    await conn.exec_driver_sql(
                        "ALTER TYPE waqueuestatus ADD VALUE IF NOT EXISTS 'CANCELLED'"
                    )
            except Exception:
                pass
            dialect = engine.dialect
            for table in Base.metadata.sorted_tables:
                for col in table.columns:
                    if col.primary_key:
                        continue
                    try:
                        coltype = col.type.compile(dialect=dialect)
                        stmts.append(
                            f'ALTER TABLE {table.name} '
                            f'ADD COLUMN IF NOT EXISTS {col.name} {coltype}'
                        )
                    except Exception:
                        pass
            try:
                async with engine.connect() as conn:
                    conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
                    for stmt in stmts:
                        try:
                            await conn.exec_driver_sql(stmt)
                        except Exception:
                            pass
            except Exception:
                pass

        if not _is_postgres:
            # SQLite: add new columns to existing tables (create_all won't add them)
            _sqlite_alters_by_table = {
                "wa_connection": [
                    "ALTER TABLE wa_connection ADD COLUMN pair_phone VARCHAR(20)",
                    "ALTER TABLE wa_connection ADD COLUMN pair_code VARCHAR(20)",
                ],
                "wa_queue": [
                    "ALTER TABLE wa_queue ADD COLUMN wa_msg_id VARCHAR(160)",
                    "ALTER TABLE wa_queue ADD COLUMN delivered_at TIMESTAMP",
                    "ALTER TABLE wa_queue ADD COLUMN read_at TIMESTAMP",
                    # Just-in-time validation context
                    "ALTER TABLE wa_queue ADD COLUMN job_id INTEGER REFERENCES jobs(id)",
                    "ALTER TABLE wa_queue ADD COLUMN candidate_id INTEGER REFERENCES candidates(id)",
                    "ALTER TABLE wa_queue ADD COLUMN cancel_reason TEXT",
                    # Conversation ownership context (pre-send gate)
                    "ALTER TABLE wa_queue ADD COLUMN origin VARCHAR(8)",
                    "ALTER TABLE wa_queue ADD COLUMN conversation_id INTEGER REFERENCES conversation(id)",
                    "ALTER TABLE wa_queue ADD COLUMN conversation_version INTEGER",
                    "ALTER TABLE wa_queue ADD COLUMN requires_approval BOOLEAN",
                    "ALTER TABLE wa_queue ADD COLUMN claimed_at TIMESTAMP",
                ],
                "conversation": [
                    # Ownership state machine (conversation-intelligence layer)
                    "ALTER TABLE conversation ADD COLUMN owner_mode VARCHAR(16)",
                    "ALTER TABLE conversation ADD COLUMN auto_reply_enabled BOOLEAN",
                    "ALTER TABLE conversation ADD COLUMN version INTEGER",
                    "ALTER TABLE conversation ADD COLUMN human_takeover_at TIMESTAMP",
                    "ALTER TABLE conversation ADD COLUMN taken_over_by VARCHAR(64)",
                    "ALTER TABLE conversation ADD COLUMN takeover_reason VARCHAR(200)",
                    "ALTER TABLE conversation ADD COLUMN last_human_activity_at TIMESTAMP",
                    "ALTER TABLE conversation ADD COLUMN keep_human BOOLEAN",
                    "ALTER TABLE conversation ADD COLUMN ai_hold_until TIMESTAMP",
                    "ALTER TABLE conversation ADD COLUMN typing_hold_until TIMESTAMP",
                    "ALTER TABLE conversation ADD COLUMN escalated_at TIMESTAMP",
                    "ALTER TABLE conversation ADD COLUMN escalated_reason VARCHAR(200)",
                    "ALTER TABLE conversation ADD COLUMN resolved_at TIMESTAMP",
                    "ALTER TABLE conversation ADD COLUMN resolved_by VARCHAR(64)",
                    "ALTER TABLE conversation ADD COLUMN closed_at TIMESTAMP",
                    "ALTER TABLE conversation ADD COLUMN close_reason VARCHAR(200)",
                ],
                "interviews": [
                    "ALTER TABLE interviews ADD COLUMN outcome VARCHAR(20)",
                    "ALTER TABLE interviews ADD COLUMN candidate_confirmation_status VARCHAR(32)",
                    "ALTER TABLE interviews ADD COLUMN proposed_start_at TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN proposed_end_at TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN proposed_at TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN confirmed_at TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN completed_at TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN cancelled_at TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN declined_at TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN expired_at TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN no_show_at TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN reschedule_requested_at TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN outcome_requested_at TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN confirmation_attempt_count INTEGER",
                    "ALTER TABLE interviews ADD COLUMN last_confirmation_request_at TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN confirmation_message_id VARCHAR(160)",
                    "ALTER TABLE interviews ADD COLUMN confirmation_source VARCHAR(40)",
                    "ALTER TABLE interviews ADD COLUMN candidate_response_text TEXT",
                    "ALTER TABLE interviews ADD COLUMN candidate_response_timestamp TIMESTAMP",
                    "ALTER TABLE interviews ADD COLUMN message_delivery_status VARCHAR(40)",
                    "ALTER TABLE interviews ADD COLUMN calendar_event_id VARCHAR(160)",
                    "ALTER TABLE interviews ADD COLUMN attendance_marked BOOLEAN",
                ],
                "resume_docs": [
                    "ALTER TABLE resume_docs ADD COLUMN file_path VARCHAR(512)",
                    "ALTER TABLE resume_docs ADD COLUMN job_id INTEGER REFERENCES jobs(id)",
                ],
                "shortlist": [
                    # Provenance of the candidate-job link (APPLIED/SOURCED/…)
                    "ALTER TABLE shortlist ADD COLUMN relationship_type VARCHAR(20)",
                ],
                "candidates": [
                    # Where current_role came from (MANUAL is HR-confirmed)
                    "ALTER TABLE candidates ADD COLUMN designation_source VARCHAR(20)",
                ],
                "outreach_log": [
                    # 3-attempt cadence tracking + duplicate-send prevention
                    "ALTER TABLE outreach_log ADD COLUMN attempt_number INTEGER",
                    "ALTER TABLE outreach_log ADD COLUMN idempotency_key VARCHAR(80)",
                ],
                "jobs": [
                    # Whether the JD explicitly allows freshers (NULL = not configured)
                    "ALTER TABLE jobs ADD COLUMN fresher_allowed BOOLEAN",
                ],
            }
            try:
                async with engine.connect() as conn:
                    for table, stmts in _sqlite_alters_by_table.items():
                        existing = {
                            row[1]
                            for row in (await conn.exec_driver_sql(
                                f"PRAGMA table_info({table})"
                            )).fetchall()
                        }
                        for stmt in stmts:
                            col_name = stmt.split("ADD COLUMN ")[1].split()[0]
                            if col_name not in existing:
                                await conn.exec_driver_sql(stmt)
                    # Duplicate-send guard for the follow-up cadence (NULLs exempt)
                    await conn.exec_driver_sql(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_outreach_idempotency "
                        "ON outreach_log (idempotency_key)"
                    )
                    await conn.commit()
            except Exception:
                pass

        # Ownership backfill runs on BOTH dialects, after columns exist.
        await _ensure_conversation_ownership_backfill()
        await _ensure_interview_state_backfill()

        _schema_ready = True
        await _set_schema_marker()


async def init_db() -> None:
    """Startup hook (when the runtime runs it). Lazy ensure_schema covers the rest."""
    await ensure_schema()


async def get_db() -> AsyncSession:  # type: ignore[return]
    """FastAPI dependency that yields a scoped DB session."""
    if not _schema_ready:
        await ensure_schema()
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
