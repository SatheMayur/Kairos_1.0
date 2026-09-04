# Multi-Tenancy Build — Requirements Document

**Audience:** an AI coding agent implementing this feature. This document is self-contained — implement directly from it, phase by phase, in order.
**Architecture rationale doc (read for "why", not required to implement):** `.claude/plans/proud-frolicking-stroustrup.md` in the user's home directory, or ask the user for it. This requirements doc distills that plan into atomic, testable work items.
**Companion doc (do not break):** `WA_CONVERSATION_INTELLIGENCE_PLAN.md` (repo root) — the conversation-ownership/gating layer already shipped. Nothing in this build should require changing `conversation_policy.py`'s logic.

---

## 0. Non-Negotiable Constraints

Read this section first. Every requirement below is subordinate to these rules.

1. **The live system must never go down or misbehave for the existing tenant (kgirdharlal) at any point during this build.** Kgirdharlal is "Tenant #1" / `org_id=1` — a real company with a real, currently-running WhatsApp bridge serving real candidates.
2. **Baileys (`app/models/wa_connection.py`, `waha-bridge/bridge.js`) is OUT OF SCOPE for changes.** Every new client uses WhatsApp Cloud API only. Do not modify `WaConnection`, do not touch any of the ~14 `db.get(WaConnection, 1)` call sites, do not modify `bridge.js`. This is a locked product decision, not an oversight to "fix."
3. **`BRIDGE_API_SECRET` (the global bridge auth secret) is never rotated.** It permanently identifies kgirdharlal's bridge. Do not build per-org bridge secrets.
4. **Schema changes follow the existing idiom in `app/database.py`'s `ensure_schema()`** — nullable column additions via the generic Postgres "ADD COLUMN IF NOT EXISTS" loop + explicit SQLite `_sqlite_alters_by_table` entries, with backfill functions modeled on `_ensure_job_lifecycle_columns()` and `_ensure_conversation_ownership_backfill()`. Do not introduce a new migration framework (no Alembic, no versioned migrations) — this codebase deliberately runs idempotent, auto-applied schema fixups on every boot for ordinary column adds.
5. **Two migrations are explicitly EXCLUDED from that auto-run idiom** and must instead be written as standalone one-off scripts under `scripts/`, run manually by the user during a maintenance window — never inside `ensure_schema()`:
   - `AppSetting` primary key change (`key` → composite `(org_id, key)`)
   - Any `User` uniqueness constraint change (`username` unique → `(org_id, username)` unique)

   Do not attempt to automate these. Write the script, document how to run it in the script's own docstring, and stop there.
6. **Every new nullable-then-backfilled `org_id` column defaults existing rows to `org_id=1`.** Never leave a legacy row with `org_id IS NULL` after a backfill function has run.
7. **Fail closed, never fail open, on any missing org context.** A misconfigured org's WhatsApp send must never fall through to another org's channel. An unrecognized Cloud API `phone_number_id` on the Meta webhook must be dropped and logged, never processed against a guessed org. A missing `org_id` on a query that requires one should raise or return empty, never silently default to "show everything."
8. **Run the full test suite after every phase.** It is 396 tests passing as of this writing. It must stay green. Do not modify or delete existing tests to make them pass — fix the implementation, or if a test's assumption is genuinely invalidated by this work, explain why before changing it.
9. **New client identity/branding fields are required inputs at onboarding, never defaulted from kgirdharlal's values.** A new client seeing "K. Girdharlal International" in their own candidate-facing messages is a severe bug, not a cosmetic one.

---

## 1. Glossary

- **Org / Organization / tenant:** one client company using the product. Each has its own users, candidates, jobs, and WhatsApp number.
- **Tenant #1 / kgirdharlal / `org_id=1`:** the existing, live installation. Always the first row in the new `organizations` table, seeded by migration, never created through the new onboarding endpoint.
- **Platform admin:** the product owner (Kirti), who can act across all orgs (create new orgs, cross-tenant oversight). Distinct from an org's own `ADMIN` role, which is scoped to that org only.
- **Cloud API:** the official WhatsApp Business Cloud API (Meta), used by every org except kgirdharlal.
- **Baileys:** the unofficial WhatsApp Web protocol library, used only by kgirdharlal via `waha-bridge/bridge.js`. Not built for new orgs — see Constraint 2.

---

## 2. Phase 0 — Foundation

### REQ-0.1: `Organization` model
**File:** `app/models/organization.py` (new)

Create the model exactly as specified:

```python
import enum
from datetime import datetime
from typing import Optional
from sqlalchemy import Integer, String, Text, DateTime, Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class OrgStatus(str, enum.Enum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    ARCHIVED = "ARCHIVED"


class Organization(Base):
    __tablename__ = "organizations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[OrgStatus] = mapped_column(SAEnum(OrgStatus), default=OrgStatus.ACTIVE, nullable=False)

    whatsapp_channel: Mapped[str] = mapped_column(String(16), default="CLOUD_API")  # 'BAILEYS' | 'CLOUD_API'
    wa_cloud_phone_number_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, unique=True)
    wa_cloud_waba_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    wa_cloud_access_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    wa_cloud_outreach_template: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    wa_cloud_template_lang: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    wa_connection_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)  # BAILEYS only; unused this build

    bridge_api_secret: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)  # unused this build, see Constraint 3

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
```

Add `import app.models.organization` to `app/database.py::_import_models()`.

**Acceptance criteria:**
- `Organization` table is created by `Base.metadata.create_all` on a fresh DB.
- A unit test constructs an `Organization` row and round-trips it via a session.

### REQ-0.2: Seed org row 1 (kgirdharlal)
**File:** `app/database.py`

Add `_ensure_org_row_one()`, following the AUTOCOMMIT/try-except shape of existing `_ensure_*` functions in this file:

```python
async def _ensure_org_row_one() -> None:
    """Seed Organization id=1 = kgirdharlal (Tenant #1). Idempotent."""
    stmt_pg = (
        "INSERT INTO organizations (id, slug, display_name, status, whatsapp_channel, wa_connection_id) "
        "VALUES (1, 'kgirdharlal', 'K. Girdharlal International', 'ACTIVE', 'BAILEYS', 1) "
        "ON CONFLICT (id) DO NOTHING"
    )
    stmt_sqlite = (
        "INSERT OR IGNORE INTO organizations (id, slug, display_name, status, whatsapp_channel, wa_connection_id) "
        "VALUES (1, 'kgirdharlal', 'K. Girdharlal International', 'ACTIVE', 'BAILEYS', 1)"
    )
    # same connect/AUTOCOMMIT (postgres) or connect+commit (sqlite) + try/except wrapper
    # pattern as _ensure_conversation_ownership_backfill(). Table must already exist
    # (create_all runs before this in ensure_schema()).
```

Wire this call into `ensure_schema()` immediately after `Base.metadata.create_all` and before `_ensure_job_lifecycle_columns()`.

**Acceptance criteria:**
- On a fresh DB, after `ensure_schema()` runs, `SELECT * FROM organizations WHERE id=1` returns exactly one row: `slug='kgirdharlal'`, `whatsapp_channel='BAILEYS'`, `wa_connection_id=1`.
- Running `ensure_schema()` twice does not create a duplicate or error.
- On the EXISTING live `recruitment.db`, running the migration does not disturb any existing data — only adds the new table + this one row.

### REQ-0.3: `AppSetting` composite-PK migration script
**File:** `scripts/migrate_appsettings_org_pk.py` (new, standalone — see Constraint 5)

Current model (`app/models/app_setting.py`): PK is `key` alone. Target model:

```python
class AppSetting(Base):
    __tablename__ = "app_settings"
    org_id: Mapped[int] = mapped_column(Integer, ForeignKey("organizations.id"), primary_key=True, default=1)
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Optional[str]] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
```

The script must:
1. Add `org_id` as a plain nullable column first (safe, no PK change yet).
2. `UPDATE app_settings SET org_id = 1 WHERE org_id IS NULL`.
3. Drop the old single-column PK, add the new composite `(org_id, key)` PK — Postgres: `ALTER TABLE app_settings DROP CONSTRAINT app_settings_pkey; ALTER TABLE app_settings ADD PRIMARY KEY (org_id, key);`. SQLite: since every existing row now has a unique `(org_id=1, key)` pair (org_id is constant), the create-all machinery on a fresh boot will apply the new composite-PK schema automatically for any *new* SQLite DB — for an EXISTING SQLite DB with data, use the standard SQLite "create new table with correct schema, copy rows, drop old, rename" dance. Because this codebase's real multi-tenant traffic path is Postgres (SQLite is dev/local only per the architecture doc), implement the Postgres path fully and the SQLite path as best-effort with a clear comment.
4. Update `app/models/app_setting.py` to the new model shape (this is a normal code change, not something the script does at runtime — the script fixes the *existing database*; the model file itself is edited directly as part of this requirement).
5. Update `app/services/app_settings.py`: `get_setting`/`set_setting` gain a required, non-defaulted `org_id: int` parameter as their new first argument. Do not default it to `1` — every call site must be updated explicitly (grep for `get_setting(` and `set_setting(` across the codebase and update each call site to pass an org_id; the current known call site is inside `_cloud_creds()` in `app/services/whatsapp_openclaw.py`).

**Acceptance criteria:**
- Script runs cleanly against a copy of the live `recruitment.db` (test on a copy first, never the live file directly) and against a fresh Postgres test DB.
- After running, existing settings (e.g. Apna token) are still readable via `get_setting(db, org_id=1, key="...")`.
- Every existing call site of `get_setting`/`set_setting` is updated; grep confirms zero remaining calls with the old 2-argument signature.
- Full test suite passes.

### REQ-0.4: `config.py` disposition
**File:** `app/config.py`, plus wherever these settings are currently read

No code changes required in this phase beyond documenting the split — actually moving each field to `AppSetting` happens per-field, as needed, in later phases when that field's consuming code is touched (e.g. WhatsApp Cloud settings move in Phase 4, branding fields move whenever the outreach/interview-message templates are made org-aware). For this phase, just confirm and do not regress: every field listed below keeps working exactly as it does today via `Settings` env-var defaults, for kgirdharlal.

**Stays global (do not touch):** `DATABASE_URL`, `SECRET_KEY`, `OWNER_AUTH_ENABLED`, `CORS_ORIGINS`, `APP_ENV`, `LOG_LEVEL`, `anthropic_api_key`/`claude_model`/`gemini_api_key`/`gemini_model`/`ai_provider`, `CRON_SECRET`, `BRIDGE_API_SECRET`, `WA_CLOUD_VERIFY_TOKEN`, `USE_MOCK_ADAPTERS`/`SEED_DEMO_DATA`, Google Sheets service-account credentials.

**Will move to per-org `AppSetting` in later phases (not this one):** `company_legal_name`, `company_website`, `hr_contact_name`, `office_address`, `office_maps_url`, `calendar_organizer_email`, Naukri/LinkedIn/Indeed/Foundit/Apna credentials, SMTP settings + `email_from_name/address`, `digest_recipient_email`/`digest_enabled`, `interview_mode`/`calendar_base_url`/`interview_confirmation_base_url`, outreach throttle settings (`outreach_delay_min/max`, `wa_send_min_gap_seconds`, `max_outreach_per_run`, `auto_outreach_enabled`).

**Acceptance criteria for Phase 0 as a whole:** `Organization` + backfilled row 1 exist; `AppSetting` is org-scoped; nothing else in the app has changed behavior; full test suite green.

---

## 3. Phase 1 — `org_id` Rollout Across Data Tables

### REQ-1.1: Add nullable `org_id` to every listed table

Add this column to each model below:
```python
org_id: Mapped[int] = mapped_column(Integer, ForeignKey("organizations.id"), nullable=True, index=True)
```

**Tables (model file → table name):**
- `app/models/candidate.py` → `candidates`
- `app/models/job.py` → `jobs`
- `app/models/shortlist.py` → `shortlist` AND `shortlist_status_history`
- `app/models/interview.py` → `interviews`
- `app/models/outreach.py` → `outreach_log`
- `app/models/resume_doc.py` → `resume_docs`
- `app/models/jd_doc.py` → `jd_docs`
- `app/models/conversation.py` → `conversation`
- `app/models/conversation_event.py` → `conversation_event`
- `app/models/wa_queue.py` → `wa_queue`
- `app/models/naukri_credit_event.py` → `naukri_credit_events`
- `app/models/source_usage_transaction.py` → `source_usage_transactions`
- `app/models/wa_inbound.py` → `wa_inbound`
- `app/models/agent_memory.py` → `agent_memory`
- `app/models/daily_plan.py` → `daily_plan`
- `app/models/user.py` → `users` (see REQ-2.2 for the accompanying constraint change)
- `app/models/error_log.py` → `error_log` (nullable, optional-use — no code needs to populate it correctly yet, just needs to exist)

**Do NOT add `org_id` to:** `app/models/wa_connection.py` (Constraint 2), `app/models/watchdog.py`.

### REQ-1.2: SQLite alters
**File:** `app/database.py`, `_sqlite_alters_by_table` dict

Add one `ALTER TABLE {table} ADD COLUMN org_id INTEGER REFERENCES organizations(id)` line per table in REQ-1.1's list, following the existing dict entries' pattern exactly.

### REQ-1.3: Backfill function
**File:** `app/database.py`

```python
async def _ensure_org_id_backfill() -> None:
    """Backfill org_id=1 on every pre-existing row. Must run AFTER
    _ensure_org_row_one() and after columns are added (generic Postgres loop /
    sqlite alters)."""
    tables = (
        "candidates", "jobs", "shortlist", "shortlist_status_history",
        "interviews", "outreach_log", "resume_docs", "jd_docs",
        "conversation", "conversation_event", "wa_queue",
        "naukri_credit_events", "source_usage_transactions", "wa_inbound",
        "agent_memory", "daily_plan", "users", "error_log",
    )
    stmts = [f"UPDATE {t} SET org_id = 1 WHERE org_id IS NULL" for t in tables]
    # same AUTOCOMMIT (postgres) / connect+commit (sqlite), per-statement
    # try/except wrapper as _ensure_conversation_ownership_backfill()
```

Call this from `ensure_schema()` after the generic column-add loop / sqlite alters, and after `_ensure_org_row_one()`. Order relative to `_ensure_conversation_ownership_backfill()` does not matter (disjoint columns) — call both, either order.

**Acceptance criteria for Phase 1:**
- On the existing live `recruitment.db`, after migration, every row in every listed table has `org_id = 1`. Verify with `SELECT COUNT(*) FROM {table} WHERE org_id IS NULL` = 0 for every table.
- A fresh test DB with a manually-inserted second `Organization` (id=2) and a `Candidate` row with `org_id=2` correctly coexists with org-1 data (no unique-constraint collisions, no cross-contamination in a basic query).
- Full test suite green.
- **Do not** add any `.where(org_id == ...)` filters to existing queries in this phase — that's Phase 3. This phase is schema-only.

---

## 4. Phase 2 — Auth Redesign

### REQ-2.1: Session cookie gains `org_id`
**File:** `app/security.py`

Current format: `username|user_id|role|expires` (4 fields), with a legacy 2-field (`username|expires`) branch that upgrades to `role=ADMIN`.

**New format:** `username|user_id|org_id|role|expires` (5 fields) — `org_id` is the 3rd field.

`create_session_value()` gains an `org_id: int` parameter and includes it in the payload string at the 3rd position.

`_valid_session()` becomes a 3-way branch:
```python
parts = payload.split("|")
if len(parts) == 5:
    username, user_id_s, org_id_s, role, expires_s = parts
elif len(parts) == 4:
    # Pre-multi-tenancy cookie. Exactly one org exists when this ships.
    # TODO(remove after forced re-login rollout, see REQ-2.5):
    username, user_id_s, role, expires_s = parts
    org_id_s = "1"
elif len(parts) == 2:
    username, expires_s = parts
    user_id_s, role, org_id_s = "0", "ADMIN", "1"
else:
    return None
```

`SessionUser` dataclass gains `org_id: int` and `is_platform_admin: bool = False`.

**Acceptance criteria:**
- A test with a manually-constructed 4-field cookie (simulating a pre-migration session) authenticates successfully with `org_id == 1`.
- A newly-issued 5-field cookie round-trips correctly through `create_session_value` → `_valid_session`.
- The existing 2-field-cookie test behavior (if one exists) still passes unchanged.

### REQ-2.2: `User.org_id` + uniqueness constraint
**File:** `app/models/user.py`, plus the migration script from REQ-0.3 (extend it, or add a sibling script `scripts/migrate_users_org_unique.py`)

Add to `User`:
```python
org_id: Mapped[int] = mapped_column(Integer, ForeignKey("organizations.id"), nullable=True, index=True)
is_platform_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
```
(`org_id` here is covered by REQ-1.1's list already — just confirming the model edit happens in this phase alongside the constraint work below, since they're related.)

Change the uniqueness constraint on `username` from global-unique to `UniqueConstraint("org_id", "username")`. This is a constraint-shape change — write it as a standalone script per Constraint 5, backfilling `org_id=1` on existing users first (already done by Phase 1's backfill, so this script only needs to drop the old unique index and add the new composite one).

Set Kirti's own existing user row to `is_platform_admin = True` in this same script (identify by matching `settings.owner_username`, or ask the user which username to flag if ambiguous).

**Acceptance criteria:**
- Script runs cleanly on a copy of the live DB.
- After running, creating a user named "admin" in org 1 and a different user also named "admin" in org 2 both succeed (composite uniqueness holds).
- Kirti's user row has `is_platform_admin = True`.
- Full test suite green.

### REQ-2.3: `require_org_scope` dependency
**File:** `app/api/deps.py`

```python
def require_org_scope(user: SessionUser = Depends(get_current_user)) -> int:
    return user.org_id
```

`require_role()` needs no changes. `get_current_user()`'s auth-disabled fallback (local dev, no `OWNER_PASSWORD`) returns a synthetic `SessionUser` with `org_id=1`.

**Acceptance criteria:** a route handler can depend on `require_org_scope` and receive an `int`; with auth disabled locally it resolves to `1`.

### REQ-2.4: Platform-admin dependency
**File:** `app/api/deps.py`

```python
def require_platform_admin(user: SessionUser = Depends(get_current_user)) -> SessionUser:
    if not user.is_platform_admin:
        raise HTTPException(status_code=403, detail="Platform admin required")
    return user
```

Used by the onboarding endpoint in Phase 6.

### REQ-2.5: Forced re-login cutover (operational step, not code — but document it)
**File:** N/A — this is a deployment instruction, not a code change. Add a short `## Deployment note` comment at the top of the diff/PR for this phase, or a note in `DEPLOY.md`, stating: *on the deploy that ships the 5-field cookie format, bump `SECRET_KEY` (or add a session-schema-version salt mixed into `_signing_secret()`) so every existing session is invalidated and every user re-logs in once, getting a fresh 5-field cookie. Once confirmed (e.g. a week later, or when the user manually says so), the 4-field compat branch in `_valid_session()` should be deleted in a follow-up change — do not leave it in the codebase indefinitely.* Do not delete the 4-field branch as part of THIS phase — only add the TODO comment. The user will tell you when it's safe to remove it (after they confirm they've re-logged in and nothing 4-field is in active use).

**Acceptance criteria for Phase 2:** full test suite green; a manual smoke test confirms login still works locally.

---

## 5. Phase 3 — Application-Level Query Scoping (the largest phase)

### REQ-3.1: Exhaustive query audit

Grep every `select(`, `db.get(`, `db.execute(` across `app/api/*.py`, `app/services/*.py`, `app/adapters/*.py`. For each call site touching one of the org-scoped tables from REQ-1.1's list, add `.where(Model.org_id == org_id)` (or the equivalent for `db.get`, which doesn't support extra filters — switch those to `select(...).where(Model.id == id, Model.org_id == org_id)` instead where cross-tenant access must be prevented).

This is mechanical but must be exhaustive, not sampled. Produce a checklist (one line per file) of every file audited and whether it needed a change, so the user can review coverage rather than trusting a claim of completeness. Do not skip files because they "look internal" — internal/admin endpoints are exactly where a missed filter causes the worst leaks (e.g. an analytics export).

**Explicitly exempt from this requirement (do not add org filters here):** anything reading/writing `WatchdogLog`, or the Baileys-specific `WaConnection` singleton call sites (Constraint 2).

### REQ-3.2: `_cloud_creds()` / `send_whatsapp()` gain `org_id`
**File:** `app/services/whatsapp_openclaw.py`

```python
async def _cloud_creds(db=None, org_id: int | None = None) -> dict:
    if org_id is not None:
        from app.models.organization import Organization
        org = await db.get(Organization, org_id) if db is not None else None
        if org is None:
            logger.warning("send_whatsapp: org_id=%s not found — refusing shared-credential fallback", org_id)
            return {}
        return {
            "token": org.wa_cloud_access_token,
            "phone_id": org.wa_cloud_phone_number_id,
            "template": org.wa_cloud_outreach_template,
            "lang": org.wa_cloud_template_lang or "en",
        }
    # org_id is None: legacy path, EXISTING behavior unchanged (kgirdharlal's
    # settings/app_settings fallback chain — do not modify this branch)
    ...
```

`send_whatsapp()` gains a keyword-only `org_id: int | None = None` parameter, threaded into its call to `_cloud_creds`. Every existing call site keeps working unmodified (default `None`).

**Critical: gate the Baileys queue fallback.** Find the code path in `send_whatsapp()` where, if Cloud API isn't configured, the message falls through to being queued for the bridge (`WAQueue` row created for Baileys pickup). Add a condition: this fallback only fires when `org_id is None` (legacy/kgirdharlal call sites) OR the resolved org's `whatsapp_channel == "BAILEYS"`. A Cloud-API org (`org_id` given, `whatsapp_channel == "CLOUD_API"`) with missing/broken credentials must return `None` and log a warning — never fall through to the Baileys queue.

**Acceptance criteria:**
- A unit test: `_cloud_creds(db, org_id=<real org with creds>)` returns that org's creds, not kgirdharlal's.
- A unit test: `_cloud_creds(db, org_id=<nonexistent id>)` returns `{}` and logs a warning.
- A unit test: `send_whatsapp(..., org_id=<cloud-api org with no creds configured>)` returns `None` and does NOT create a `WAQueue` row destined for the Baileys bridge.
- All existing `send_whatsapp()` callers (no `org_id` passed) behave exactly as before — regression-test this explicitly, don't just assume it.

**Acceptance criteria for Phase 3 as a whole:** the audit checklist from REQ-3.1 is complete; a test fixture with two orgs (org 1 = kgirdharlal's existing test data, org 2 = a fresh fake org with its own candidate + job) proves org-1 queries never return org-2 rows and vice versa, across at least: candidates list, jobs list, shortlist, conversations, WAQueue. Full test suite green.

---

## 6. Phase 4 — WhatsApp Cloud API Routing

### REQ-4.1: Meta webhook org resolution
**File:** `app/api/webhook.py`, the `/api/v1/webhook/meta` handler

Add:
```python
async def _resolve_org_for_phone_number_id(db, phone_number_id: str):
    from app.models.organization import Organization
    if not phone_number_id:
        return None
    return (await db.execute(
        select(Organization).where(Organization.wa_cloud_phone_number_id == phone_number_id)
    )).scalars().first()
```

In the webhook handler's loop over `entry`/`change`, extract `phone_number_id = (value.get("metadata") or {}).get("phone_number_id")`, resolve the org, and:
- If `org is None`: `logger.warning(...)` with the phone_number_id and WABA `entry.get("id")`, then `continue` — skip both the statuses loop and messages loop for this `change` entirely. Still return `{"status": "processed"}` / HTTP 200 to Meta regardless (required so Meta doesn't retry-storm).
- If `org` resolves: thread `org_id=org.id` into `background_tasks.add_task(_handle_inbound, ..., org_id=org.id)`, and add `WAQueue.org_id == org.id` to the existing status/receipt lookup query (`WAQueue.wa_msg_id == msg_id`).

### REQ-4.2: `_handle_inbound` accepts `org_id`
**File:** `app/api/webhook.py`

`_handle_inbound(from_jid, body_text, session, raw_jid=None, push_name=None, message_id=None, org_id: int | None = None)` — thread `org_id` through to:
- The candidate lookup query (REQ-4.3).
- Any new `Candidate(...)` construction inside `_front_desk()` — pass `org_id=org_id` to the constructor.

For the Baileys inbound path (wherever `_handle_inbound` is called from the bridge's `/wa/inbound` handler in `app/api/wa_bridge.py`), pass `org_id=1` explicitly (a constant — kgirdharlal is the only Baileys org and this never changes).

### REQ-4.3: Candidate lookup scoping
**Files:** `app/api/webhook.py` (`_handle_inbound`), `app/services/watchdog.py` (the equivalent phone-matching lookup)

Before:
```python
select(Candidate).where(or_(Candidate.phone.like(f"%{phone_10}"), Candidate.whatsapp.like(f"%{phone_10}")))
```
After:
```python
select(Candidate).where(
    Candidate.org_id == org_id,
    or_(Candidate.phone.like(f"%{phone_10}"), Candidate.whatsapp.like(f"%{phone_10}")),
)
```
In `watchdog.py`, `org_id` comes from the `WAQueue` row already being iterated in that code path (its `org_id` column, added in Phase 1).

**Acceptance criteria for Phase 4:**
- A test posts a Meta-webhook-shaped payload with a `phone_number_id` matching a real (test-fixture) `Organization` — confirm the message routes to that org and creates/updates the right candidate.
- A test posts a payload with an unrecognized `phone_number_id` — confirm it's dropped (logged, not processed), and the response is still HTTP 200.
- A test with two orgs, each having a candidate whose last-10-digits phone number happens to match — confirm each org's webhook only ever resolves to its own candidate.
- Existing Baileys-path tests (inbound via `/wa/inbound`) still pass unchanged — confirm `org_id=1` is threaded correctly and no existing behavior regresses.
- Full test suite green.

---

## 7. Phase 5 — Scheduler/Cron Org-Loop

**Do not start this phase until Phase 3 is fully verified.** A half-migrated service function called from inside a per-org loop can silently re-process ALL orgs' data on every iteration without erroring — see Constraint 7/8's fail-closed principle. Confirm every service function each job calls (`source_candidates_for_job`, `contact_job_entries`, `send_followups`, `process_completed_interviews`, `send_interview_reminders`) is itself org-scoped (i.e., its own internal queries were already fixed in Phase 3) before wrapping it in a loop.

### REQ-5.1: Org-iteration wrapper pattern
**Files:** `app/jobs/scheduler.py` (every `_job_*` function), `app/api/cron.py` (every `cron_*` endpoint — these are near-duplicates of the scheduler bodies and get the identical treatment)

Apply this shape to every job (shown for `_job_auto_source`, replicate for the rest):

```python
@locked_job("source")   # KEEP the existing lock name — do not make it per-org, see rationale below
async def _job_auto_source():
    async with AsyncSessionLocal() as db:
        from app.models.organization import Organization, OrgStatus
        orgs = (await db.execute(select(Organization).where(Organization.status == OrgStatus.ACTIVE))).scalars().all()
        for org in orgs:
            try:
                jobs = (await db.execute(
                    select(Job).where(Job.status == JobStatus.ACTIVE, Job.org_id == org.id)
                )).scalars().all()
                for job in jobs:
                    try:
                        ...  # existing per-job body, UNCHANGED
                    except Exception as exc:
                        logger.error("org=%s job=%d sourcing failed: %s", org.slug, job.id, exc)
                        await db.rollback()
            except Exception as exc:
                logger.error("org=%s sourcing loop failed entirely: %s", org.slug, exc)
                # continue to next org — one tenant's failure must never block another's
```

**Do not** register N separate APScheduler jobs (one per org) and do **not** make lock names per-org (e.g. `f"source:{org_id}"`). Keep the single existing lock name per job type (`"source"`, `"outreach"`, `"followup"`, `"post_interview"`, `"watchdog"`, etc. — see `app/utils/run_lock.py`). This is a deliberate constraint: per-org lock names would let an hourly sweep and a manually-triggered cron endpoint double-message the same org's candidates simultaneously, which is exactly the race condition `run_lock.py` exists to prevent — see its own file comments, referencing "audit CR-8."

### REQ-5.2: Watchdog per-org alert recipient
**File:** `app/services/watchdog.py`

Wherever `check_bridge_alive` (or the broader watchdog job) sends an email alert, resolve the recipient from that org's `digest_recipient_email` `AppSetting` (falling back to the global env default only for kgirdharlal / when unset). Do not hardcode Kirti's email as the universal recipient once a second org exists.

**Acceptance criteria for Phase 5:**
- A test with two active orgs, where one org's inner processing raises an exception, confirms the OTHER org's iteration still completes in the same job run.
- A test confirms `_job_auto_source` (and the rest) still process exactly kgirdharlal's data correctly when only org 1 exists (no regression for the current single-tenant reality).
- Full test suite green.

---

## 8. Phase 6 — Onboarding Endpoint

### REQ-6.1: `POST /platform/organizations`
**File:** `app/api/platform_admin.py` (new)

```python
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.deps import get_db, require_platform_admin
from app.security import SessionUser

router = APIRouter(prefix="/platform", tags=["platform-admin"])


class OrgCreate(BaseModel):
    slug: str
    display_name: str
    company_legal_name: str
    office_address: str
    hr_contact_name: str
    admin_username: str
    admin_email: str
    admin_initial_password: str
    # all fields REQUIRED — no defaults, see Constraint 9


@router.post("/organizations", status_code=201)
async def create_organization(
    body: OrgCreate,
    db: AsyncSession = Depends(get_db),
    user: SessionUser = Depends(require_platform_admin),
):
    # 1. INSERT Organization(slug=body.slug, display_name=body.display_name,
    #    status=ACTIVE, whatsapp_channel='CLOUD_API')
    # 2. INSERT User(org_id=new_org.id, username=body.admin_username,
    #    email=body.admin_email, role=ADMIN,
    #    password_hash=hash_password(body.admin_initial_password))
    #    — reuse app/services/password.py::hash_password, same as existing user creation
    # 3. Write AppSetting rows for company_legal_name/office_address/hr_contact_name
    #    using set_setting(db, org_id=new_org.id, key=..., value=...) from REQ-0.3's
    #    updated app_settings.py — NEVER copy from kgirdharlal's own settings
    # 4. Register the router in main.py alongside other routers
    # 5. Return {"org_id": new_org.id, "slug": new_org.slug,
    #    "note": "Configure WhatsApp Cloud API credentials next via the app_settings/dashboard flow"}
```

Register `platform_admin.router` in `main.py`'s router includes.

**Acceptance criteria:**
- Calling this endpoint without `is_platform_admin` returns 403.
- Calling it with `is_platform_admin=True` and all required fields creates: one `Organization` row, one `User` row with `org_id` pointing at it and `role=ADMIN`, and `AppSetting` rows for the three identity fields — all with the exact values submitted, never inherited from org 1.
- Omitting any required field (e.g. `company_legal_name`) returns a 422 validation error, not a silent default.
- The new org's admin user can log in and gets a session cookie with the correct `org_id`.
- Full test suite green.

---

## 9. Phase 7 — RLS Backstop

**Do not start until client #2 has been onboarded and run on Phase 0-6's app-level filtering for a period the user is comfortable with.** This phase is a hard gate before a third organization is onboarded, per Constraint 0 in the architecture doc — confirm with the user before beginning.

### REQ-7.1: `SET LOCAL` plumbing
**File:** `app/database.py`

Add a mechanism to run `SET LOCAL app.current_org_id = <org_id>` at the start of every transaction that has an org context. Given the codebase uses `NullPool` on Postgres (a fresh connection per request/serverless invocation, confirmed in `app/database.py`), there is no cross-request session-variable leak risk to design around — but the scheduler's org-loop (Phase 5) reuses one connection across multiple orgs within a single job run, so `SET LOCAL` must be re-issued at the top of each iteration of that loop, not once per connection.

### REQ-7.2: RLS policies
**File:** new SQL migration script, e.g. `scripts/enable_rls_policies.sql` or a Python script following the Constraint 5 pattern (run manually, not via `ensure_schema()`)

For every table in REQ-1.1's list:
```sql
ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
CREATE POLICY org_isolation ON {table}
  USING (org_id = current_setting('app.current_org_id')::int);
```

Create a `BYPASSRLS` Postgres role reserved for: (a) the migration/`ensure_schema()` connection, (b) the `/platform/organizations` onboarding endpoint's connection (which legitimately writes a new org's first rows before that org's session context exists).

**Acceptance criteria:**
- A test connecting as the ordinary (non-`BYPASSRLS`) application role, with `SET LOCAL app.current_org_id = 1`, querying a table with org-2 data present, returns zero org-2 rows — even with no `WHERE org_id` clause in the raw SQL.
- The migration/onboarding paths (which run as `BYPASSRLS`) are unaffected and continue to work.
- Full test suite green against a real Postgres test instance (not SQLite — RLS is Postgres-only; SQLite continues to rely on application-level filtering alone, which is acceptable since SQLite is dev/local-only per the architecture doc).

---

## 10. Out of Scope (do not build any of this without an explicit new request)

- Billing, subscription management, self-serve signup.
- A UI for the onboarding endpoint (curl/API-only is sufficient).
- Baileys support for any org other than kgirdharlal.
- Per-org bridge secrets or org-aware `bridge.js`.
- Credential encryption-at-rest for `wa_cloud_access_token` (stored plaintext, same risk posture as today's `app_settings` values — flagged as a future improvement, not this build).
- Multi-org membership for a single user (one org per user only, plus the `is_platform_admin` flag).
- Per-org LLM API keys/billing.
- A unified Baileys-QR / Cloud-API-credentials dashboard component — they can remain two different UI surfaces.

---

## 11. Definition of Done (whole project)

- All phases 0-6 complete, verified per their individual acceptance criteria, full test suite green after each.
- The exhaustive query audit from Phase 3 is documented (a checklist of every file reviewed) and available for the user to spot-check.
- A real second organization has been onboarded via the Phase 6 endpoint, configured with real (or sandbox) Cloud API credentials, and exchanged at least one real WhatsApp message end-to-end — visible only in that org's own dashboard, never in kgirdharlal's.
- Phase 7 (RLS) is either complete, or explicitly deferred with the user's sign-off, before any third organization is onboarded.
