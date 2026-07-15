# AI Recruitment System

Prepared from project source code only. No external assumptions are used. When evidence was not present in the repository, the report states `Not Found in Project`.

## Evidence Index

| Area | Evidence |
|---|---|
| Application entrypoint | `main.py`, `api/index.py` |
| Configuration | `app/config.py`, `.env.example`, `vercel.json`, `Dockerfile`, `railway.toml`, `nixpacks.toml`, `Procfile` |
| Database models | `app/models/*.py`, `recruitment.db` SQLite schema |
| API routes | `app/api/*.py`, generated FastAPI route table |
| UI | `app/api/ui.py`, `app/templates/*.html`, `app/static/*` |
| Business services | `app/services/*.py` |
| Sourcing adapters | `app/adapters/*.py`, `browser_extensions/*`, `naukri_spy_extension/*`, `apna-sync/*` |
| WhatsApp bridge | `waha-bridge/*`, `app/api/wa_bridge.py`, `app/services/whatsapp_openclaw.py` |
| Tests | `tests/*.py`, `pytest.ini`, `tests/conftest.py` |
| CI/CD | `.github/workflows/deploy.yml`, `vercel.json` |

## Project Overview

The project is an AI-assisted recruitment operations system for K. Girdharlal. The FastAPI application title is `AI Recruitment System` in `main.py`, and the README describes an automated recruitment pipeline covering job-description analysis, candidate sourcing, shortlisting, outreach, interview scheduling, and background jobs.

The system combines:

| Layer | Implemented Evidence |
|---|---|
| Backend API | FastAPI app in `main.py`, routers under `app/api/` |
| Web UI | Jinja2 templates under `app/templates/`, routed by `app/api/ui.py` |
| Database | SQLAlchemy async ORM in `app/database.py`, models under `app/models/`, local `recruitment.db` |
| AI services | JD analysis, AI scoring/personalization, conversation agent, daily plan, LLM provider helper |
| Messaging | Email queue/SMTP, WhatsApp queue/bridge, SMS placeholder, platform-message placeholder |
| Integrations | Apna, Naukri Resdex, Apify LinkedIn/Apollo, Google Apps Script/Sheets/Calendar |
| Operations | APScheduler jobs, Vercel cron endpoints, watchdog, error logs |

## Executive Summary

The project implements a recruitment workflow where jobs are created or parsed from JDs, candidates are sourced or imported, candidates are scored and shortlisted, outreach is sent through available channels, interviews are proposed/confirmed, and system state is monitored through dashboards, logs, memory, and cron jobs.

Key technical findings:

| Finding | Evidence |
|---|---|
| FastAPI is the main backend framework | `main.py`, `requirements.txt` |
| SQLAlchemy async is the persistence layer | `app/database.py` |
| SQLite is the default local database, PostgreSQL/Neon is supported | `app/config.py`, `app/database.py`, `.env.example` |
| Owner authentication uses signed HttpOnly cookies | `app/security.py` |
| RBAC exists for users and protected APIs | `app/models/user.py`, `app/api/deps.py`, `app/api/users.py`, `tests/test_rbac.py` |
| Password hashing uses bcrypt directly | `app/services/password.py` |
| AI calls support Claude and Gemini with fallback behavior | `app/services/llm.py` |
| WhatsApp uses a queue plus bridge-key protected bridge endpoints | `app/models/wa_queue.py`, `app/api/wa_bridge.py`, `waha-bridge/package.json` |
| Vercel serverless deployment and cron schedules are configured | `api/index.py`, `vercel.json` |

## Problem Statement

The source code shows the system is built to reduce manual recruitment work across JD parsing, candidate discovery, scoring, outreach, scheduling, follow-ups, WhatsApp replies, and operational monitoring.

Historical business problem details, manual baseline measurements, cost figures, stakeholder statements, and quantified prior-process KPIs are `Not Found in Project`.

## Business Objectives

| Objective | Source-Backed Evidence |
|---|---|
| Reduce recruiter touchpoints to final interviews and hiring decisions | README states recruiter only touches final interviews and hiring decisions |
| Centralize jobs, candidates, shortlist, outreach, interviews, resumes, and users | `app/models/*.py`, `app/api/*.py`, UI templates |
| Automate sourcing, outreach, reminders, digest, watchdog, and daily plan | `app/jobs/scheduler.py`, `app/api/cron.py`, `app/services/orchestrator.py` |
| Keep candidate communication auditable | `outreach_log`, `wa_queue`, `wa_inbound`, `conversation`, `shortlist_status_history` models |
| Support owner/admin operations | `app/security.py`, `app/api/users.py`, `app/api/logs.py`, UI `/ui/system`, `/ui/users` |

## Technical Objectives

| Objective | Implementation |
|---|---|
| API-first recruitment workflow | FastAPI routers under `/api/v1` |
| Structured persistence | SQLAlchemy ORM models and SQLite/PostgreSQL support |
| Deterministic plus AI fallback | Regex/rule-based JD parsing and LLM-backed smart parsing; LLM calls return `None` on failure |
| Role-based access | `UserRole`, `require_role`, signed session cookies |
| Background automation | APScheduler locally; Vercel cron in serverless |
| Resilient messaging | Email queue fallback to SMTP; WhatsApp queue fallback/direct WAHA behavior |
| Testable architecture | Unit/integration tests use in-memory SQLite and FastAPI ASGI transport |

## Target Users

| User | Evidence |
|---|---|
| Owner/Admin | Owner auth, user management, system/log dashboards |
| HR Manager | Role enum and route role checks |
| Team Leader | Role enum and route role checks |
| Recruiter | Role enum and write access to recruitment operations |
| Read-only viewer | Role enum and RBAC tests |
| Candidate | Public interview confirmation link and WhatsApp reply flow |

## Project Scope

### In Scope

| Scope Item | Evidence |
|---|---|
| JD parsing and JD bank | `app/services/jd_analyzer.py`, `app/models/jd_doc.py`, `/api/v1/jd-bank` |
| Job lifecycle | `app/models/job.py`, `app/api/jobs.py` |
| Candidate management | `app/models/candidate.py`, `app/api/candidates.py` |
| Candidate sourcing and imports | `app/services/sourcing.py`, `app/adapters/*`, `app/api/import_csv.py` |
| Candidate scoring | `app/services/scoring.py`, `app/services/ai_scoring.py` |
| Shortlist pipeline and status history | `app/models/shortlist.py`, `app/api/shortlist.py` |
| Outreach | `app/services/outreach.py`, `app/services/auto_outreach.py`, `app/api/outreach.py` |
| Interview scheduling | `app/services/scheduling.py`, `app/api/interviews.py` |
| Resume bank | `app/services/resume_bank.py`, `app/models/resume_doc.py` |
| WhatsApp bridge and conversations | `app/api/wa_bridge.py`, `app/services/conversation_agent.py`, `waha-bridge/*` |
| Memory and daily briefing | `app/services/agent_memory.py`, `app/api/memory.py`, `app/services/orchestrator.py` |
| Analytics and intelligence | `app/api/analytics.py`, `app/services/job_intelligence.py` |
| Logs and watchdog | `app/models/error_log.py`, `app/services/watchdog.py`, `app/api/logs.py` |

### Out of Scope or Not Found

| Item | Status |
|---|---|
| Mobile app | Not Found in Project |
| Multi-tenant workspace isolation | Not Found in Project |
| Offline-first synchronization | Not Found in Project |
| Public candidate portal beyond interview confirmation | Not Found in Project |
| Formal UML document | Not Found in Project |
| Formal SRS/BRD signed stakeholder document | Not Found in Project |

## Project Features

| Feature | Problem Addressed | Implementation | Benefit |
|---|---|---|---|
| JD analysis | Manual extraction from JD text | `analyze_jd`, `analyze_jd_smart` | Structured job fields |
| Job creation from JD | Duplicate manual entry | `/api/v1/jobs/from-jd` | Faster job setup |
| Sourcing | Manual candidate search | `source_candidates_for_job`, adapters | Candidate discovery pipeline |
| Scoring | Manual fit comparison | Weighted scoring engine | Consistent ranking |
| Shortlist status history | Untracked pipeline changes | SQLAlchemy insert/update events | Auditable transitions |
| Auto outreach | Manual first contact | `contact_job_entries`, `send_outreach` | Repeatable communication |
| WhatsApp queue | Bridge/offline sending risk | `wa_queue`, bridge polling | Controlled delivery |
| Interview scheduling | Manual slot confirmation | tokenized confirmation links | Candidate self-confirmation |
| Resume bank | Duplicate CV uploads | text hash dedup | Resume reuse and duplicate detection |
| Data quality | Bad contact records | `analyze_candidate` | Fixable candidate issues |
| RBAC | Shared admin access risk | user roles and route dependencies | Controlled operations |
| Error logging | Hidden failures | global handlers and `error_log` | Operational visibility |

## Technology Stack

| Category | Technology | Evidence |
|---|---|---|
| Language | Python 3.11/3.12 | `Dockerfile`, `runtime.txt`, `nixpacks.toml` |
| Backend | FastAPI, Uvicorn | `requirements.txt`, `main.py` |
| ORM/DB | SQLAlchemy async, SQLite, asyncpg/PostgreSQL | `requirements.txt`, `app/database.py` |
| Templates | Jinja2 | `requirements.txt`, `app/api/ui.py` |
| Background jobs | APScheduler | `requirements.txt`, `app/jobs/scheduler.py` |
| HTTP clients | httpx, requests, curl_cffi | `requirements.txt` |
| AI providers | Anthropic Claude, Google Gemini REST | `app/services/llm.py`, `.env.example` |
| Email | Google Sheets/Apps Script queue, SMTP | `app/services/outreach.py`, `app/services/email_queue_sheets.py` |
| WhatsApp | Baileys bridge, optional WAHA/OpenClaw | `waha-bridge/package.json`, `app/services/whatsapp_openclaw.py` |
| File parsing | pypdf, python-docx, openpyxl | `requirements.txt`, `app/services/resume_bank.py`, `app/api/import_csv.py` |
| Testing | pytest, pytest-asyncio, pytest-cov, httpx ASGITransport | `requirements.txt`, `tests/conftest.py` |
| Deployment | Vercel, Docker, Railway/Nixpacks, Procfile | `vercel.json`, `Dockerfile`, `railway.toml`, `nixpacks.toml`, `Procfile` |
| Browser automation | Playwright for Apna sync | `apna-sync/package.json` |

## System Requirements

| Requirement | Evidence |
|---|---|
| Python 3.11+ | README setup, `Dockerfile`, `README-FIRST.txt` |
| Node.js 18+ for WhatsApp bridge | `MIGRATION.md`, `waha-bridge/package.json` |
| Database URL | `.env.example`, `app/config.py` |
| Owner password for protected UI/API | `.env.example`, `app/security.py` |
| Optional AI keys | `GEMINI_API_KEY`, `ANTHROPIC_API_KEY` in `.env.example` |
| Optional Apify token | `APIFY_API_TOKEN` in `.env.example` |
| Optional Apps Script URL and secret | `APPS_SCRIPT_WEB_APP_URL`, `APPS_SCRIPT_WEBHOOK_SECRET` |
| Bridge key for WhatsApp bridge | `BRIDGE_API_SECRET`, `x-bridge-key` checks |
| Cron secret for cron endpoints | `CRON_SECRET`, `x-cron-secret` checks |

## Folder Structure

```text
.
|-- main.py                         FastAPI app, middleware, routers, health
|-- api/index.py                     Vercel serverless entrypoint
|-- app/
|   |-- api/                         API and UI route handlers
|   |-- adapters/                    Candidate sourcing adapters
|   |-- jobs/                        APScheduler jobs
|   |-- models/                      SQLAlchemy ORM models
|   |-- schemas/                     Pydantic schemas
|   |-- services/                    Business logic
|   |-- static/                      UI static assets
|   |-- templates/                   Jinja2 UI pages
|   |-- utils/                       Logging, retry, phone, names, errors
|-- tests/                           pytest suite
|-- waha-bridge/                     Node/Baileys WhatsApp bridge
|-- apna-sync/                       Playwright Apna sync helper
|-- browser_extensions/              Apna connector extension
|-- naukri_spy_extension/            Naukri spy extension
|-- sample_data/                     sample JD and candidates
|-- scripts/                         support scripts
|-- .github/workflows/deploy.yml      manual Vercel production deployment
```

## Architecture Overview

The architecture is modular:

1. `main.py` configures FastAPI, CORS, owner auth middleware, global error handlers, static files, API routers, UI routers, and startup/shutdown lifespan.
2. API routes in `app/api/` remain thin and delegate business logic to `app/services/`.
3. SQLAlchemy models define persistence, while `app/database.py` creates/repairs schema lazily for local and serverless runtimes.
4. External services are accessed through focused service modules and adapters.
5. Background execution is split between local APScheduler jobs and protected cron HTTP endpoints for Vercel/serverless.

## Architecture Diagram

```mermaid
flowchart TD
    U[Recruiter/Admin Browser] --> UI[Jinja UI /ui/*]
    U --> API[FastAPI /api/v1/*]
    C[Candidate] --> CONF[Public interview confirmation link]
    UI --> API
    CONF --> API
    API --> AUTH[OwnerAuthMiddleware + RBAC]
    AUTH --> SERVICES[Service Layer]
    SERVICES --> DB[(SQLite local / PostgreSQL Neon)]
    SERVICES --> LLM[Claude or Gemini]
    SERVICES --> EMAIL[Apps Script/Sheets Queue or SMTP]
    SERVICES --> WAQ[WhatsApp Queue]
    WAQ --> BRIDGE[Node Baileys Bridge]
    BRIDGE --> WA[WhatsApp]
    SERVICES --> APIFY[Apify LinkedIn/Apollo]
    SERVICES --> APNA[Apna API/Sync]
    SERVICES --> NAUKRI[Naukri Resdex Relay]
    CRON[Vercel Cron / Scheduler] --> API
```

## Database Design

The local `recruitment.db` contains 18 application tables:

| Table | Purpose | Rows in inspected DB |
|---|---:|---:|
| `jobs` | Job requisitions and extracted JD fields | 8 |
| `candidates` | Candidate master records | 460 |
| `shortlist` | Candidate-job score/status records | 479 |
| `shortlist_status_history` | Audit trail for shortlist status changes | 117 |
| `outreach_log` | Communication attempts and results | 429 |
| `interviews` | Proposed/confirmed/completed interviews | 14 |
| `users` | Login users and roles | 1 |
| `wa_queue` | Outgoing WhatsApp messages | 231 |
| `wa_connection` | Bridge state, QR, polling, pair data | 1 |
| `wa_inbound` | Inbound WhatsApp message idempotency | 148 |
| `conversation` | Candidate/job WhatsApp conversation memory | 41 |
| `agent_memory` | Namespaced JSON memory | 12 |
| `daily_plan` | Orchestrator plan snapshots | 2 |
| `resume_docs` | Extracted resume text and metadata | 8 |
| `jd_docs` | JD bank raw text | 5 |
| `app_settings` | Server-side operational key/value settings | 1 |
| `error_log` | Application error records | 90 |
| `watchdog_log` | Health check and remediation history | 313 |

### ER Diagram

```mermaid
erDiagram
    JOBS ||--o{ SHORTLIST : has
    CANDIDATES ||--o{ SHORTLIST : appears_in
    SHORTLIST ||--o{ SHORTLIST_STATUS_HISTORY : audits
    JOBS ||--o{ OUTREACH_LOG : sends_for
    CANDIDATES ||--o{ OUTREACH_LOG : receives
    JOBS ||--o{ INTERVIEWS : schedules
    CANDIDATES ||--o{ INTERVIEWS : attends
    CANDIDATES ||--o{ RESUME_DOCS : owns
    JOBS ||--o{ JD_DOCS : created_from
    JOBS ||--o{ CONVERSATION : context
    CANDIDATES ||--o{ CONVERSATION : context
```

### Table Relationships

| Relationship | Implementation |
|---|---|
| `shortlist.job_id -> jobs.id` | `app/models/shortlist.py` |
| `shortlist.candidate_id -> candidates.id` | `app/models/shortlist.py` |
| Unique candidate-job shortlist row | `UniqueConstraint("candidate_id", "job_id")` |
| `shortlist_status_history.shortlist_entry_id -> shortlist.id` | cascade on delete |
| `outreach_log.candidate_id/job_id` | foreign keys to candidates/jobs |
| `interviews.candidate_id/job_id` | foreign keys to candidates/jobs |
| `resume_docs.candidate_id` | nullable foreign key to candidates |
| `jd_docs.job_id` | nullable foreign key to jobs |
| `conversation.candidate_id/job_id` | foreign keys to candidates/jobs |
| `agent_memory(scope, key)` | unique constraint |
| `users.username` | unique index |
| `wa_inbound.message_id` | unique index |

## Database Documentation

### Core Tables

| Table | Important Columns | Constraints/Indexes |
|---|---|---|
| `jobs` | `title`, `company`, `raw_jd`, `skills`, `experience_min/max`, `salary_min/max`, `location`, `status`, lifecycle timestamps | primary key `id`, index on `id` |
| `candidates` | `name`, `email`, `phone`, `whatsapp`, `skills`, `experience_years`, salary fields, `source`, `source_ref` | primary key `id`, index on `email` |
| `shortlist` | `job_id`, `candidate_id`, `score`, `score_breakdown`, `status`, notes | unique `(candidate_id, job_id)`, indexes on FK columns |
| `shortlist_status_history` | `from_status`, `to_status`, `actor`, `reason`, `changed_at` | FK to shortlist with cascade |
| `outreach_log` | candidate/job, channel, type, subject, message, status, provider id, sent/replied timestamps | FKs to candidates/jobs |
| `interviews` | candidate/job, round, status, scheduled_at, token, proposed slots, outcome | indexed token and FKs |
| `users` | username, display name, email, password hash, role, active flag, last login | unique username |

### Operational Tables

| Table | Purpose | Key Fields |
|---|---|---|
| `wa_queue` | outgoing WhatsApp queue | phone, message, status, retry count, WA message id, delivered/read timestamps |
| `wa_connection` | bridge dashboard state | status, QR, last poll, pending command, pair phone/code |
| `wa_inbound` | duplicate inbound guard | unique message id |
| `conversation` | WhatsApp thread memory | collected facts, history, status, intent, needs_human |
| `agent_memory` | persistent memory tree | unique scope/key, JSON value |
| `daily_plan` | daily orchestrator output | manager note, priorities, situation |
| `resume_docs` | resume bank | extracted text, hash, source, candidate link |
| `jd_docs` | JD bank | title, raw text, source, job link |
| `app_settings` | runtime key/value settings | key, value |
| `error_log` | HTTP/system errors | source, error type, status code, traceback, resolved flag |
| `watchdog_log` | health checks | check name, status, detail, healed flag |

### Normalization

The schema separates jobs, candidates, shortlist entries, outreach logs, interviews, users, and operational logs. Candidate-job association is normalized through `shortlist` instead of duplicating candidate records per job. Communication and pipeline history are separated into append-style tables (`outreach_log`, `shortlist_status_history`).

## Application Flow

```mermaid
flowchart TD
    A[Login] --> B[Dashboard]
    B --> C[Create or parse job]
    C --> D[Source/import candidates]
    D --> E[Upsert candidate records]
    E --> F[Score and create shortlist entry]
    F --> G{Recruiter approves?}
    G -->|Shortlisted| H[Auto/manual outreach]
    H --> I[Candidate replies]
    I --> J[Conversation agent updates state]
    J --> K[Interview proposed]
    K --> L[Candidate confirms slot]
    L --> M[Interview completed]
    M --> N[Outcome recorded]
    N --> O[Pipeline closed or advanced]
    B --> P[Logout]
```

## Authentication Flow

```mermaid
sequenceDiagram
    participant Browser
    participant FastAPI
    participant DB
    Browser->>FastAPI: GET /login
    Browser->>FastAPI: POST /login username/password
    FastAPI->>DB: Load active user by username
    FastAPI->>FastAPI: bcrypt verify password
    FastAPI->>Browser: Set HttpOnly kg_owner_session cookie
    Browser->>FastAPI: Request /ui or /api/v1
    FastAPI->>FastAPI: Verify HMAC signed cookie and expiry
    FastAPI->>FastAPI: Apply route role dependency
```

Authentication facts:

| Control | Evidence |
|---|---|
| Owner auth can be enabled/disabled | `owner_auth_enabled`, `owner_password` |
| Session cookie | `kg_owner_session` |
| Session TTL | 12 hours or 30 days with remember-me |
| Cookie protection | HMAC SHA-256 signature |
| Password hashing | bcrypt |
| RBAC roles | ADMIN, MANAGEMENT, HR_MANAGER, TEAM_LEADER, RECRUITER, READ_ONLY |
| Bridge auth | `x-bridge-key` |
| Cron auth | `x-cron-secret` |
| Webhook signature | WhatsApp webhook checks `x-hub-signature-256` |
| JWT/OAuth | Not Found in Project as app auth; `python-jose` exists in requirements but project auth uses signed cookies |

## Deployment Architecture

```mermaid
flowchart LR
    DEV[Local PC] --> SQLITE[(SQLite recruitment.db)]
    DEV --> BRIDGE[Node WhatsApp Bridge]
    VERCEL[Vercel Serverless api/index.py] --> NEON[(PostgreSQL/Neon)]
    VERCEL --> CRONS[Vercel Cron daily/watchdog]
    RAILWAY[Railway/Nixpacks Option] --> POSTGRES[(DATABASE_URL)]
    DOCKER[Docker Image] --> DB[(SQLite in /app/data by default)]
```

| Deployment Target | Evidence |
|---|---|
| Local Uvicorn | README, `run.bat`, `run.sh` |
| Docker | `Dockerfile` |
| Vercel | `api/index.py`, `vercel.json` |
| Railway/Nixpacks | `railway.toml`, `nixpacks.toml`, `Procfile` |
| GitHub Actions manual deploy | `.github/workflows/deploy.yml` |

## Story-Based Documentation

### Before Development

The exact previous manual process is `Not Found in Project`. The README and code imply the new system targets recruitment tasks such as JD analysis, sourcing, shortlisting, outreach, and scheduling, but the repository does not include interviews, screenshots, old SOPs, manual time metrics, or baseline cost records.

### Existing System

Traditional workflow details are `Not Found in Project`. The implemented system indicates the following problem areas were targeted:

| Area | Project Evidence |
|---|---|
| Manual JD extraction | JD analyzer service and `/jobs/analyze-jd` endpoints |
| Manual candidate sourcing | adapter registry, Apna/Naukri/Apify integrations |
| Manual scoring | weighted score engine |
| Manual outreach | email/WhatsApp/SMS/platform message service |
| Manual interview confirmation | tokenized confirmation endpoint |
| Manual error tracking | `error_log`, watchdog, logs API |

### Existing System Pain Points

| Requested Category | Source-Backed Status |
|---|---|
| Pain Points | Inferred from implemented modules; exact historical pain-point document is Not Found in Project |
| Operational Issues | Watchdog/error-log modules show operational monitoring need |
| Performance Issues | Explicit prior performance data Not Found in Project |
| Security Issues | Owner auth/RBAC indicate access-control requirement; prior incidents Not Found |
| Cost Issues | README mentions Apna unlock credits in code comments; formal cost analysis Not Found |
| Human Errors | Data-quality and duplicate services target bad records/duplicates |
| Scalability Problems | Serverless/NullPool comments show connection-limit concerns |
| Data Management Problems | Resume/JD banks, deduplication, status history address data organization |

## Risk Analysis

| Risk | Probability | Impact | Mitigation in Project | Priority | Example |
|---|---|---|---|---|---|
| Security risk | Medium | High | Owner auth, signed cookies, RBAC, bridge/cron secrets | High | Unauthorized dashboard access |
| Database failure | Medium | High | SQLite WAL/busy timeout; PostgreSQL/Neon support; lazy schema repair | High | SQLite lock or Neon connection issue |
| API failure | Medium | Medium | Global error handlers log to `error_log`; tests for API paths | High | 500 from route handler |
| Network failure | Medium | Medium | LLM timeout/retry/failover; email/WhatsApp fallback paths | Medium | AI provider timeout |
| Authentication risk | Medium | High | bcrypt, HMAC cookies, role checks, tests | High | Tampered cookie rejected |
| Data leakage | Medium | High | HttpOnly cookies, auth middleware; no formal DLP found | High | Candidate data exposed if auth disabled |
| Server downtime | Medium | High | Vercel deployment, Railway/Docker options, watchdog | High | Local bridge offline |
| Performance bottleneck | Medium | Medium | Pagination/query limits in routes, serverless NullPool, outreach caps | Medium | Large candidate list |
| User error | High | Medium | Data-quality pages, duplicate detection, dry-run cleanup flags | Medium | Bad phone number imported |
| WhatsApp bridge offline | High | Medium | Email fallback and bridge status dashboard | High | PC bridge not polling |
| AI provider outage | Medium | Medium | Deterministic fallback and secondary provider failover | Medium | Gemini 503 |
| Duplicate candidate records | High | Medium | duplicate detection, unique shortlist pair, resume hash | Medium | Same person imported twice |

Probability values are qualitative because quantitative risk history is `Not Found in Project`.

## Research Methodology

| Method | Project Evidence |
|---|---|
| Requirement Gathering | Not Found in Project |
| Stakeholder Interviews | Not Found in Project |
| Market Research | Not Found in Project |
| Literature Review | Not Found in Project |
| Competitor Analysis | Not Found in Project |
| Technology Comparison | Not Found in Project |
| Architecture Selection | Evidence exists in implemented FastAPI/service/ORM architecture, but selection rationale is Not Found |
| Framework Selection | FastAPI, SQLAlchemy, Jinja2, APScheduler are implemented; selection rationale Not Found |
| Testing Strategy | pytest suite with unit/integration/API/RBAC/UI tests |
| Validation Process | Automated tests and FastAPI validation through Pydantic schemas |

## Data Sources

| Source | Purpose | Structure | Usage Flow | Validation |
|---|---|---|---|---|
| SQLite/PostgreSQL database | Primary application storage | ORM tables | API/service read-write | SQLAlchemy models, constraints |
| User input via UI/API | Jobs, candidates, users, settings, outreach | Pydantic schemas/forms | Browser/API to FastAPI to DB | Pydantic, route checks |
| CSV/Excel imports | Candidate import | Uploaded files | `/api/v1/import/csv`, `/api/v1/import/apna` | File parsing and contact gates |
| Resume files | Resume bank | PDF/DOCX/DOC/TXT bytes converted to text | `/api/v1/resumes/ingest` | file size, text extraction, hash dedup |
| JD files/text | JD bank and job creation | raw text | `/jobs/analyze-jd-file`, `/jobs/from-jd` | max 5 MB and readable text checks |
| Apna API/token | Candidate live search/unlock/import | JWT token and JSON API | `app/adapters/apna.py`, `app/api/import_csv.py` | token expiry checks, HTTP errors |
| Naukri Resdex | Search/contact workflow | cookies, relay state, captured calls | `app/api/sourcing.py`, Naukri extension/scripts | cookie presence/session checks |
| Apify LinkedIn/Apollo | Candidate sourcing | actor output JSON | `app/adapters/apify.py` | adapter normalization |
| Google Sheets/Apps Script | Email queue and calendar | web app URL, sheet IDs | email queue, calendar settings | settings and HTTP result checks |
| WhatsApp bridge | Message send/receive | DB queue plus bridge API | `wa_queue`, `wa_inbound`, bridge polling | `x-bridge-key`, unique inbound id |
| Claude/Gemini | AI scoring/outreach/daily plan | JSON-returning prompt calls | `app/services/llm.py` | timeout, JSON parsing, fallback |
| Sample data | Demo/local testing | `sample_data/*.txt/json` | tests/dev reference | Not runtime validation |

Firebase, MongoDB, MySQL, cloud object storage, voice APIs, and recommendation-system data sources are `Not Found in Project`.

## Solution

| Pain Point | Approach | Implementation | Benefit | Expected Outcome |
|---|---|---|---|---|
| JD information is unstructured | Parse raw JD to structured fields | `jd_analyzer.py` | Faster job setup | Jobs have searchable/scorable fields |
| Candidate search is fragmented | Adapter abstraction | `BasePortalAdapter`, registry, Apna/Naukri/Apify | Extendable sourcing | More sources without route rewrites |
| Candidate fit is subjective | Weighted scoring | `scoring.py` weights total 100 | Consistent ranking | AUTO_SHORTLIST/MANUAL_REVIEW/REJECT |
| Contact data quality varies | Reachability gates | `data_quality.py`, phone normalization | Prevents fake contact success | Bad records are surfaced |
| Duplicate candidates occur | Contact/resume duplicate detection | `duplicates.py`, resume hash | Better data integrity | Manual merge candidates |
| Outreach is repetitive | Unified outreach service | `send_outreach`, templates, AI fallback | Repeatable messaging | Auditable communication |
| WhatsApp delivery depends on a bridge | Queue and status endpoints | `wa_queue`, `wa_connection`, `wa_bridge.py` | Delivery can be polled and retried | Bridge dashboard visibility |
| Interview booking is manual | Token confirmation link | `confirm_interview_slot` | Candidate self-service | Confirmed interview record |
| Failures are hard to see | Error log and watchdog | global handlers, `watchdog_log` | Operational visibility | System page/log APIs |

## Before vs After

Because prior-system metrics are `Not Found in Project`, the table compares the source-backed implemented system against a generic pre-system column only where the project explicitly implements a replacement.

| Dimension | Existing System | Proposed System |
|---|---|---|
| Speed | Not Found in Project | JD parsing, sourcing, scoring, outreach, and cron automation implemented |
| Security | Not Found in Project | Owner login, signed cookie, RBAC, bridge/cron secrets |
| Automation | Not Found in Project | APScheduler/Vercel cron, auto outreach, reminders, watchdog |
| Scalability | Not Found in Project | Serverless support, PostgreSQL/Neon support, NullPool for serverless |
| Maintainability | Not Found in Project | Layered API/service/model/adapters structure |
| Cost | Not Found in Project | Apna unlock cost comments exist, no quantified savings |
| Accuracy | Not Found in Project | Weighted scoring, AI fallback, data-quality checks |
| User Experience | Not Found in Project | Jinja UI pages for dashboard, jobs, candidates, pipeline, outreach, interviews |
| Performance | Not Found in Project | Query limits, pagination-like params, outreach caps, LLM hard timeouts |

## Workflow

### Login to Logout

```mermaid
flowchart TD
    L[Open /login] --> V[Submit credentials]
    V --> OK{bcrypt valid?}
    OK -->|No| E[Show invalid login]
    OK -->|Yes| S[Set signed HttpOnly cookie]
    S --> D[Open /ui dashboard]
    D --> J[Manage jobs]
    D --> C[Manage candidates]
    D --> P[Pipeline and shortlist]
    D --> O[Outreach]
    D --> I[Interviews]
    D --> SYS[System/logs/users]
    SYS --> LO[GET /logout]
    LO --> X[Delete session cookie]
```

### Recruitment Workflow

```mermaid
flowchart TD
    JD[Paste/upload JD] --> PARSE[JD analyzer]
    PARSE --> JOB[Create job]
    JOB --> SOURCE[Source/import candidates]
    SOURCE --> UPSERT[Upsert candidate]
    UPSERT --> SCORE[Score against job]
    SCORE --> SL[Create/update shortlist]
    SL --> REVIEW[Recruiter review]
    REVIEW --> CONTACT[Outreach via WhatsApp/Email/SMS]
    CONTACT --> REPLY[Candidate reply]
    REPLY --> AGENT[Conversation agent]
    AGENT --> INTERVIEW[Propose interview]
    INTERVIEW --> CONFIRM[Candidate confirms token link]
    CONFIRM --> RESULT[Log outcome]
```

## Module Explanation

| Module | Purpose | Inputs | Outputs | DB Interaction | API Calls/External | Error/Validation |
|---|---|---|---|---|---|---|
| `app/api/jobs.py` | Job CRUD, JD analysis, sourcing triggers | Pydantic job data, raw JD, file upload | job records, analysis, sourcing results | jobs, shortlist, candidates, jd_docs | sourcing services | HTTP 400/404/409/422 |
| `app/services/jd_analyzer.py` | Extract JD fields | raw JD text | `JDAnalysisResult` | none direct | optional LLM | regex fallback |
| `app/services/scoring.py` | Score candidate-job fit | candidate/job fields | total, breakdown, decision | none direct | none | bounded scoring rules |
| `app/services/sourcing.py` | Source and import candidates | job, keywords | candidates and shortlist entries | candidates, shortlist | adapters/Apna/Naukri/Apify | skips invalid/no-contact |
| `app/adapters/*` | Normalize portal data | portal/API/file data | `RawCandidate` | none direct | external portal APIs/files | parsing and normalization |
| `app/api/candidates.py` | Candidate CRUD/profile/duplicates/contact | candidate data, IDs | candidate records and summaries | candidates, shortlist, outreach, conversations | outreach service | reachability checks |
| `app/services/data_quality.py` | Find bad candidate data | candidate records | issue list/summary | none direct | none | email/phone/salary heuristics |
| `app/services/duplicates.py` | Duplicate detection | candidate list | duplicate clusters | none direct | none | conservative name-context rules |
| `app/api/shortlist.py` | Pipeline entries and history | job/candidate IDs, status | shortlist records/history | shortlist, history | scoring service | 404 on missing entities |
| `app/services/outreach.py` | Send/log communication | candidate, job, channel | `OutreachLog` | outreach_log, wa_queue | email, WhatsApp, SMS | retry and fallback |
| `app/services/auto_outreach.py` | Decide who to contact | job, entries | contact summary | shortlist, candidates, wa_connection | outreach service | avoids unreachable/advanced entries |
| `app/api/interviews.py` | Interview endpoints | interview payloads, token | interview records/status | interviews, app_settings | calendar service | 404/400 validation |
| `app/services/scheduling.py` | Slot generation/confirmation/reminders | candidate/job/interview | proposed/confirmed interviews | interviews, outreach, wa_queue | outreach/calendar | token and slot validation |
| `app/services/resume_bank.py` | Resume ingestion | PDF/DOCX/DOC/TXT bytes | resume/candidate result | resume_docs, candidates | pypdf/docx | duplicate hash, readable text |
| `app/api/wa_bridge.py` | Bridge polling/dashboard | bridge key, payloads | queue/status/receipts | wa_queue, wa_connection, wa_inbound, conversation | bridge client | `x-bridge-key`, idempotency |
| `app/services/conversation_agent.py` | WhatsApp auto-reply logic | inbound text, candidate/job context | reply/status updates | conversation, shortlist, memory | optional AI | deterministic fallback |
| `app/services/llm.py` | AI JSON helper | prompts | parsed JSON or None | app_settings runtime override | Claude/Gemini | timeout, retry, failover |
| `app/services/agent_memory.py` | Persistent memory and briefs | events/snapshots | memory tree/brief | agent_memory, wa/interview/outreach data | none direct | merge/upsert |
| `app/services/orchestrator.py` | Daily manager plan | current DB state | plan/priorities | daily_plan | optional AI | recent plan/rules fallback |
| `app/api/logs.py` | Error log management | filters/status | error lists/stats | error_log | none | admin/management roles |
| `app/api/users.py` | User management | user/password schemas | user records | users | none | admin-only, bcrypt |
| `app/jobs/scheduler.py` | Local background jobs | none | scheduled actions | jobs/shortlist/outreach/interviews | services | skips serverless |

## API Documentation

### Common API Rules

| Item | Value |
|---|---|
| Base API prefix | `/api/v1` |
| Interactive docs | `/docs`, `/redoc`, `/openapi.json` |
| Owner session auth | `kg_owner_session` HttpOnly cookie |
| Cron auth | `x-cron-secret` header on protected cron POST routes |
| WhatsApp bridge auth | `x-bridge-key` header on bridge endpoints |
| Common validation response | `422` from FastAPI/Pydantic |
| Common auth failures | `401 Owner login required`, `403 Insufficient permissions`, `401 Invalid bridge key`, `401 Invalid cron secret` |
| Common not found messages | e.g. `Job not found`, `Candidate not found`, `Interview not found`, `User not found` |

### Endpoint Inventory

| Method | URL | Auth | Parameters/Body | Response Codes |
|---|---|---|---|---|
| GET | `/health` | public | none | 200 |
| GET | `/` | public | none | redirect |
| GET/POST | `/login` | public | form username/password | 200/303 |
| GET | `/logout` | session | none | 303 |
| GET | `/ui/*` | owner session when configured | path only | 200/404/422 |
| GET | `/api/v1/analytics/overview` | session | none | 200 |
| POST/GET | `/api/v1/candidates` | write/read roles | `CandidateCreate`, filters | 201/200/422 |
| POST | `/api/v1/candidates/ingest-applicants` | recruiter+ | `IngestApplicantsIn` | 200/422 |
| GET | `/api/v1/candidates/quality-issues` | session | `limit` | 200/422 |
| POST | `/api/v1/candidates/reengage-role` | recruiter+ | query params | 200/422 |
| POST | `/api/v1/candidates/backfill-names` | recruiter+ | `confirm`, `llm_limit` | 200/422 |
| POST | `/api/v1/candidates/cleanup-no-contact` | admin/hr | `confirm` | 200/422 |
| GET | `/api/v1/candidates/duplicates` | session | `limit` | 200/422 |
| GET/PATCH/DELETE | `/api/v1/candidates/{candidate_id}` | read/write/admin | path plus `CandidateUpdate` | 200/204/422 |
| GET | `/api/v1/candidates/{candidate_id}/duplicates` | session | path | 200/422 |
| GET | `/api/v1/candidates/{candidate_id}/conversation` | session | path | 200/422 |
| POST | `/api/v1/candidates/{candidate_id}/contact` | recruiter+ | path | 200/422 |
| POST | `/api/v1/candidates/{candidate_id}/merge` | admin/hr | `duplicate_id` | 200/422 |
| GET | `/api/v1/candidates/{candidate_id}/profile` | session | path | 200/422 |
| GET | `/api/v1/cron/status` | public | none | 200 |
| GET | `/api/v1/cron/ai-selftest` | public | none | 200 |
| POST | `/api/v1/cron/source` | cron secret | header | 200/422 |
| POST | `/api/v1/cron/outreach` | cron secret | header | 200/422 |
| POST | `/api/v1/cron/schedule` | cron secret | header | 200/422 |
| POST | `/api/v1/cron/reminders` | cron secret | header | 200/422 |
| POST | `/api/v1/cron/followup` | cron secret | header | 200/422 |
| POST | `/api/v1/cron/post-interview` | cron secret | header | 200/422 |
| POST | `/api/v1/cron/digest` | cron secret | header | 200/422 |
| POST | `/api/v1/cron/watchdog` | cron secret | header | 200/422 |
| POST | `/api/v1/cron/daily` | cron secret | header | 200/422 |
| POST | `/api/v1/import/csv` | recruiter+ | multipart file, job_id, source, auto_outreach | 200/422 |
| POST | `/api/v1/import/apna` | recruiter+ | multipart Excel, job_title, company, auto_outreach | 200/422 |
| POST | `/api/v1/import/batch` | recruiter+ | candidate batch body, query params | 200/422 |
| POST | `/api/v1/import/url` | recruiter+ | URL body | 200/422 |
| POST | `/api/v1/import/url/bulk` | recruiter+ | bulk URL body | 200/422 |
| POST | `/api/v1/import/enrich` | recruiter+ | query params | 200/422 |
| POST/GET | `/api/v1/import/apna-token` | write/read roles | token body or none | 200/422 |
| POST | `/api/v1/import/apna-token-extension` | public connector key | token payload | 200/403/422 |
| POST | `/api/v1/import/apna-search` | recruiter+ | `ApnaSearchRequest` | 200/401/502/422 |
| POST | `/api/v1/import/apna-unlock` | recruiter+ | `ApnaUnlockRequest` | 200/401/422 |
| POST | `/api/v1/import/apna-import` | recruiter+ | `ApnaImportRequest` | 200/422 |
| POST | `/api/v1/import/ai-screen/{job_id}` | recruiter+ | path | 200/404/422 |
| POST/GET | `/api/v1/interviews` | write/read roles | `InterviewDirect` or filters | 201/200/422 |
| POST | `/api/v1/interviews/propose` | recruiter+ | `InterviewCreate` | 201/422 |
| GET | `/api/v1/interviews/confirm/{token}` | public | token, `slot` | 200/404/422 |
| GET/POST | `/api/v1/interviews/calendar-settings` | hr+ | settings body for POST | 200/400/422 |
| POST | `/api/v1/interviews/calendar-settings/test` | hr+ | none | 200 |
| POST | `/api/v1/interviews/reminders` | recruiter+ | none | 200 |
| GET/PATCH | `/api/v1/interviews/{interview_id}` | read/write roles | path plus `InterviewUpdate` | 200/422 |
| POST | `/api/v1/interviews/{interview_id}/outcome` | recruiter+ | `InterviewOutcome` | 200/404/422 |
| GET | `/api/v1/jd-bank` | session | `q` | 200/422 |
| POST/GET | `/api/v1/jobs` | write/read roles | `JobCreate`, filters | 201/200/422 |
| POST | `/api/v1/jobs/analyze-jd` | recruiter+ | raw_jd query/body param | 200/422 |
| POST | `/api/v1/jobs/analyze-jd-file` | recruiter+ | multipart file | 200/400/422 |
| POST | `/api/v1/jobs/from-jd` | recruiter+ | raw_jd | 201/422 |
| POST | `/api/v1/jobs/create-with-auto-source` | recruiter+ | `JobCreate` | 201/422 |
| GET/PATCH/DELETE | `/api/v1/jobs/{job_id}` | read/write/admin | path, `JobUpdate`, `force` | 200/204/409/422 |
| GET | `/api/v1/jobs/{job_id}/keyword-preview` | session | path | 200/422 |
| POST | `/api/v1/jobs/{job_id}/toggle-active` | recruiter+ | `ToggleActiveRequest` | 200/409/422 |
| POST | `/api/v1/jobs/{job_id}/archive` | recruiter+ | path | 200/422 |
| POST | `/api/v1/jobs/{job_id}/reopen` | recruiter+ | path | 200/422 |
| POST | `/api/v1/jobs/{job_id}/source` | recruiter+ | path, outreach flag | 200/422 |
| POST | `/api/v1/jobs/{job_id}/source-mixed` | recruiter+ | path | 200/422 |
| GET | `/api/v1/jobs/{job_id}/outreach-status` | session | path | 200/422 |
| GET | `/api/v1/jobs/{job_id}/source-debug` | session | path | 200/422 |
| POST | `/api/v1/jobs/{job_id}/contact-all` | recruiter+ | path, options | 200/422 |
| GET | `/api/v1/jobs/{job_id}/stats` | session | path | 200/422 |
| GET | `/api/v1/jobs/{job_id}/candidates` | session | filters | 200/422 |
| GET/DELETE | `/api/v1/logs/errors` | admin/management or admin | filters, older_than_days | 200/422 |
| GET | `/api/v1/logs/errors/stats` | admin/management | none | 200 |
| PATCH | `/api/v1/logs/errors/{error_id}/resolve` | admin/management | path, note | 200/422 |
| PATCH | `/api/v1/logs/errors/resolve-all` | admin/management | none | 200 |
| GET | `/api/v1/memory/tree` | admin/management | none | 200 |
| GET | `/api/v1/memory/morning-brief` | admin/management | hours | 200/422 |
| POST | `/api/v1/memory/sync` | bridge or session path allowed | none | 200 |
| GET/POST | `/api/v1/memory/ai-engine` | admin/management or admin | `AIEngine` for POST | 200/400/422 |
| GET/POST | `/api/v1/memory/google-credentials` | admin/management or admin | `GoogleCreds` for POST | 200/400/422 |
| POST | `/api/v1/memory/external-snapshot` | admin | `ExternalSnapshot` | 200/422 |
| GET/POST | `/api/v1/orchestrator/today`, `/plan` | admin/management | none | 200 |
| POST | `/api/v1/outreach/send` | recruiter+ | query params | 200/422 |
| POST | `/api/v1/outreach/bulk/{job_id}` | recruiter+ | path/options | 200/422 |
| POST | `/api/v1/outreach/run-all` | recruiter+ | none | 200 |
| POST | `/api/v1/outreach/queue-direct` | recruiter+ | `DirectEmailRequest` | 200/422 |
| GET | `/api/v1/outreach` | session | filters | 200/422 |
| POST/GET | `/api/v1/resumes/ingest`, `/resumes` | bridge/recruiter or session | multipart file or filters | 200/422 |
| GET | `/api/v1/resumes/{resume_id}` | session | path | 200/404/422 |
| POST/GET | `/api/v1/shortlist` | write/read roles | `ShortlistEntryCreate`, filters | 201/200/422 |
| GET | `/api/v1/shortlist/triage` | session | filters | 200/422 |
| GET | `/api/v1/shortlist/compare` | session | params | 200/422 |
| GET/PATCH | `/api/v1/shortlist/{entry_id}` | read/write roles | path, `ShortlistEntryUpdate` | 200/422 |
| POST | `/api/v1/shortlist/score/{job_id}/{candidate_id}` | recruiter+ | path | 200/404/422 |
| GET | `/api/v1/shortlist/{entry_id}/history` | session | path | 200/422 |
| POST/GET | `/api/v1/sourcing/naukri-resdex*` | recruiter/session depending route | cookies/search/contact payloads | 200/401/402/422/502/503 |
| POST | `/api/v1/sourcing/{job_id}` | recruiter+ | path | 200/404/422 |
| POST/GET/PUT | `/api/v1/users*` | admin except own change-password | user/password schemas | 200/201/204/404/409/422 |
| GET/POST | `/api/v1/wa/*` | bridge key for bridge operations; dashboard routes session/public as coded | queue/status/body payloads | 200/401/404/422/502 |
| GET/POST | `/api/v1/webhook/whatsapp*` | webhook signature/test public as coded | request payload | 200/400/401/422/502 |

Detailed request/response bodies are generated by FastAPI at `/openapi.json` from the schemas in `app/schemas/` and inline Pydantic models in `app/api/*.py`.

### Sample Requests

```http
GET /health
```

```json
{"status":"ok","env":"development"}
```

```http
POST /api/v1/jobs
Cookie: kg_owner_session=...
Content-Type: application/json

{
  "title": "HR Recruiter",
  "company": "K. Girdharlal",
  "skills": ["recruitment", "communication"],
  "location": "Surat"
}
```

```http
POST /api/v1/shortlist/score/1/10
Cookie: kg_owner_session=...
```

```http
GET /api/v1/wa/poll
x-bridge-key: <configured bridge secret>
```

## Security Analysis

| Control | Status |
|---|---|
| Authentication | Implemented through owner login and signed session cookie |
| Authorization | Implemented through `require_role` dependencies |
| Password encryption | bcrypt hashing implemented |
| JWT | Not Found in Project for app auth |
| OAuth | Not Found in Project for app auth |
| Role-based access | Implemented |
| Input validation | Pydantic schemas, file-size checks, phone/email utilities |
| SQL injection protection | ORM-based queries used in routes/services inspected; raw SQL exists for schema migration/PRAGMA, not user-built queries |
| XSS protection | Jinja2 templates escape by default; custom login page uses `html.escape` for error/next fields |
| CSRF protection | Not Found in Project |
| Rate limiting | Not Found as HTTP middleware; outreach delay/caps exist |
| Logging | Global error logging, app logging, error log APIs |
| Secret management | Environment variables used; `.env.example` documents keys |
| CORS | Configured through `cors_origins` |
| Bridge API security | `x-bridge-key` HMAC compare |
| Cron security | `x-cron-secret` |

## Performance Optimization

| Optimization | Evidence |
|---|---|
| Caching | `get_settings()` uses `lru_cache`; LLM runtime settings cache exists |
| Lazy schema setup | `ensure_schema()` runs once per process |
| Pagination/limits | many list endpoints use `limit` filters; logs limit max 500 |
| Query optimization | indexes on FK/status/email/token fields; unique indexes |
| Code splitting | UI uses templates and `app/static/app.js`; no frontend bundler found |
| Compression | Not Found in Project |
| Image optimization | Static images exist; automated optimization pipeline Not Found |
| Background jobs | APScheduler and cron endpoints |
| Serverless DB pooling | `NullPool` for PostgreSQL serverless |
| SQLite concurrency | WAL, busy_timeout, synchronous NORMAL |
| LLM performance | 9-second hard timeout and retry/failover |
| Outreach throttling | random delay and max outreach per run settings |

## Demo Endpoints

| Item | Status |
|---|---|
| Demo Login | Not Found in Project as fixed demo credentials. Login uses DB users or `OWNER_USERNAME`/`OWNER_PASSWORD` bootstrap when configured. |
| Demo APIs | `/health`, `/docs`, `/api/v1/jobs`, `/api/v1/candidates`, `/api/v1/shortlist`, `/api/v1/interviews` |
| Demo Credentials | Not Found in Project. `.env.example` leaves `OWNER_PASSWORD` blank. |
| Swagger Documentation | Implemented at `/docs` and `/openapi.json` |
| Postman Collection | Not Found in Project |
| Sample Data | `sample_data/sample_jd.txt`, `sample_data/sample_candidates.json` |

Testing steps:

```bash
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
uvicorn main:app --reload
```

Open:

```text
http://127.0.0.1:8000/docs
http://127.0.0.1:8000/ui/
```

## Testing

| Test Type | Evidence |
|---|---|
| Unit testing | JD analyzer, scoring, phone, names, duplicates, data quality |
| Integration testing | API tests, DB tests, sourcing/outreach/scheduling tests |
| API testing | `tests/test_api.py`, `tests/test_rbac.py`, `tests/test_ui.py` |
| Manual testing | Not Found in Project as formal manual test cases; screenshots/logs exist |
| Performance testing | Not Found in Project |
| Security testing | RBAC/session tampering/expiry tests in `tests/test_rbac.py` |
| Bug tracking | `error_log` model and logs API; external issue tracker Not Found |
| Edge cases | no-contact gates, duplicate handling, LLM outage, bridge queue idempotency |

Test suite includes 29 test files. The report did not run the full test suite; it analyzed test source files.

## Challenges Faced

| Challenge Type | Evidence |
|---|---|
| Technical | SQLite locking handled with WAL/busy timeout; PostgreSQL serverless connection handling with NullPool |
| Business | Apna locked contact/unlock-credit workflow in data-quality comments |
| Development | passlib/bcrypt incompatibility noted in `password.py`; LLM provider timeout concerns in `llm.py` |
| Deployment | Vercel serverless startup/lifespan unreliability handled by lazy schema setup |
| Messaging | WhatsApp bridge offline fallback to email and queued delivery |
| Data quality | invalid phone/email, duplicate candidate, missing contact, suspicious salary checks |

Formal lessons-learned document is `Not Found in Project`.

## Future Scope

| Area | Current Project Status |
|---|---|
| AI Integration | Implemented for JD extraction, scoring/personalization, conversation, daily plan |
| Automation | Implemented for sourcing/outreach/reminders/watchdog/daily cron |
| Analytics Dashboard | Implemented through analytics routes/UI and job intelligence |
| Cloud Migration | Vercel/Railway/Docker/Neon support exists |
| Microservices | Not Found in Project; current design is modular monolith plus Node bridge |
| CI/CD | Manual GitHub Actions Vercel deploy exists |
| Scalability | Serverless/Neon support exists; formal load plan Not Found |
| Multi-tenancy | Not Found in Project |
| Notifications | Email, WhatsApp, SMS placeholder, digest implemented |
| Mobile App | Not Found in Project |
| Offline Mode | Not Found in Project |
| Machine Learning | External LLM integration exists; custom trained ML model Not Found |
| Predictive Analytics | Not Found in Project |
| Recommendation System | Candidate scoring exists; recommendation engine Not Found |
| Voice Support | Call placeholder exists; real voice integration Not Found |
| Internationalization | Not Found in Project |

## Conclusion

The project is a working recruitment operations platform implemented as a FastAPI modular monolith with a Jinja admin UI, SQLAlchemy persistence, background automation, sourcing/import integrations, AI-enhanced parsing and communication, WhatsApp bridge support, and a broad pytest suite.

Business impact supported by source code: automation of repetitive recruitment workflow stages, centralized candidate/job/interview/outreach data, and operational visibility through logs, watchdog, dashboards, and memory.

Technical achievements supported by source code: async database access, schema bootstrapping across local/serverless modes, RBAC, signed sessions, deterministic fallbacks for AI failures, queue-based WhatsApp delivery, file ingestion, duplicate detection, and deployment configurations for several platforms.

Quantified performance improvement and formal ROI are `Not Found in Project`.

## Appendix

### Glossary

| Term | Meaning |
|---|---|
| JD | Job Description |
| Shortlist | Candidate-job fit and pipeline record |
| WA | WhatsApp |
| Bridge | Local Node/Baileys process that sends/receives WhatsApp |
| LLM | Large Language Model |
| RBAC | Role-Based Access Control |
| OCR | Not implemented/found; resume parsing extracts text from supported files |

### Abbreviations

| Abbreviation | Expansion |
|---|---|
| API | Application Programming Interface |
| ORM | Object Relational Mapper |
| DB | Database |
| UI | User Interface |
| SMTP | Simple Mail Transfer Protocol |
| CORS | Cross-Origin Resource Sharing |
| WAL | Write-Ahead Logging |
| SLA | Not Found in Project |

### Libraries Used

Major packages from `requirements.txt`: FastAPI, Uvicorn, Pydantic, SQLAlchemy, aiosqlite, asyncpg, APScheduler, httpx, curl_cffi, python-multipart, python-jose, bcrypt/passlib dependency, tenacity, Jinja2, aiofiles, aiosmtplib, python-dotenv, google-auth, requests, openpyxl, apify-client, anthropic, qrcode, alembic, pytest, pytest-asyncio, pytest-cov, pypdf, python-docx.

Node packages:

| Package Area | Evidence |
|---|---|
| WhatsApp bridge | `@whiskeysockets/baileys`, `axios`, `express`, `form-data`, `pino`, `qrcode-terminal` |
| Apna sync | `playwright` |

### Environment Variables

Environment variable names are documented in `.env.example` and `app/config.py`. Secret values are intentionally not reproduced here.

| Category | Variables |
|---|---|
| App | `APP_ENV`, `SECRET_KEY`, `LOG_LEVEL`, `OWNER_AUTH_ENABLED`, `OWNER_USERNAME`, `OWNER_PASSWORD`, `CORS_ORIGINS` |
| Database | `DATABASE_URL`, `DATABASE_URL_UNPOOLED`, `POSTGRES_URL_NON_POOLING` |
| AI | `AI_PROVIDER`, `GEMINI_API_KEY`, `GEMINI_MODEL`, `ANTHROPIC_API_KEY`, `CLAUDE_MODEL` |
| Email | `USE_SHEETS_EMAIL_QUEUE`, `APPS_SCRIPT_WEB_APP_URL`, `APPS_SCRIPT_WEBHOOK_SECRET`, `SMTP_*`, `EMAIL_FROM_*` |
| WhatsApp | `BRIDGE_API_SECRET`, `OPENCLAW_API_URL`, `OPENCLAW_API_KEY`, `OPENCLAW_SESSION`, `OPENCLAW_WEBHOOK_SECRET` |
| Sourcing | `APIFY_API_TOKEN`, `APIFY_APOLLO_ACTOR`, `APIFY_APOLLO_SEARCH_URL`, `APNA_SEARCH_URL`, `NAUKRI_RESDEX_COOKIES` |
| Scheduling | `INTERVIEW_CONFIRMATION_BASE_URL`, `OFFICE_ADDRESS`, `CALENDAR_ORGANIZER_EMAIL` |
| Google | `GOOGLE_SA_CREDENTIALS_JSON`, `GOOGLE_SA_CREDENTIALS_FILE`, `SHEETS_EMAIL_QUEUE_ID` |
| Cron | `CRON_SECRET` |
| Feature Flags | `USE_MOCK_ADAPTERS`, `AUTO_OUTREACH_ENABLED`, `IMPORTS_ENABLED`, outreach delay/cap variables |

### Configuration Files

| File | Purpose |
|---|---|
| `.env.example` | Local/prod environment template |
| `vercel.json` | Vercel function, cron, routing, env defaults |
| `Dockerfile` | Python container image |
| `railway.toml` | Railway deployment |
| `nixpacks.toml` | Nixpacks setup/start |
| `Procfile` | process command |
| `pytest.ini` | pytest config |
| `.github/workflows/deploy.yml` | manual production deploy to Vercel |

### Deployment Guide

Local:

```bash
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
uvicorn main:app --reload
```

Docker:

```bash
docker build -t recruitment-system .
docker run -p 8000:8000 --env-file .env recruitment-system
```

Vercel:

| Step | Evidence |
|---|---|
| Serverless app export | `api/index.py` |
| Route all traffic to function | `vercel.json` |
| Cron schedules | `/api/v1/cron/daily`, `/api/v1/cron/watchdog` |
| Manual GitHub deployment | `.github/workflows/deploy.yml` |

WhatsApp bridge:

```bash
cd waha-bridge
npm install
node bridge.js
```

The bridge must use the same configured bridge secret as the FastAPI app.

### References

No external academic or web references are present in the repository. Project references are the local source files listed in the Evidence Index.
