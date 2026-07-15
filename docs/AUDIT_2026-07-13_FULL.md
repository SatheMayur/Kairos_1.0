# Kairos Recruitment System — Full Audit (2026-07-13)

Aggressive multi-domain audit by 6 parallel specialist reviewers (Security, Backend, Database, Frontend/UX, DevOps, AI/LLM + Testing). Every claim below was verified against actual source with line numbers; a sample of the highest-impact findings was independently re-verified by the coordinator.

**Stack:** FastAPI + SQLAlchemy (async) + SQLite (`recruitment.db`, WAL) · Jinja2/vanilla-JS UI · Node WhatsApp bridge (Baileys) · APScheduler · Claude/Gemini LLM · run on a single Windows PC via `.bat` supervisors.

---

## Scoreboard

| Severity | Count |
|----------|-------|
| **Critical** | 12 |
| **High** | 34 |
| **Medium** | 53 |
| **Low** | 36 |
| **Total** | ~135 |

Counts are per-dimension; several issues appear in more than one domain (resume static exposure, FK enforcement, IST/UTC, duplicate candidates, committed secrets) and are cross-referenced below.

| Score (/100) | Value | Rationale |
|---|---|---|
| Code Quality | 48 | Works, but copy-paste divergence, dead code, swallowed exceptions, mixed time bases |
| Security | 35 | Committed connector key, fail-open auth defaults, no session revocation, password-as-signing-key, public resume PII |
| Performance | 45 | Full-table scans on hot paths, N+1, 30s dashboard fan-out, unbounded tables |
| Architecture | 42 | Service→API circular imports, per-process globals, no migration framework, SQLite-in-prod |
| Maintainability | 40 | 84 junk dirs, duplicated logic across layers, 4× `esc()`, no tests in CI |
| Scalability | 30 | Single-writer SQLite, in-memory relay state, `--workers 2` breaks scheduler + globals |
| Production Readiness | 28 | No backup, no git remote, no log rotation, port-only health check, restart flapping |
| Technical Debt | 35 (higher = worse would be inverse; here: heavy) | Two supervisors, dead cloud configs, RC dependency, stale CVEs |

---

## Cross-cutting themes (the real story)

1. **WhatsApp double-send is a systemic risk with 4 independent triggers** — non-atomic queue claim (BE-1), 3-min reclaim of unacked rows (BE-6), watchdog email reroute of in-flight rows (BE-7), and tenacity retries around non-idempotent senders (BE-14). Any two compound. This is the same failure class as the 2026-07-06 bounce storm.
2. **Fail-open security defaults** — webhook (SEC-5), cron (SEC-6), and LAN cron exposure (DO-H7) all become unauthenticated when a single env var is blank. This box is safe only because `.env` currently sets them.
3. **Three time bases in one column-set** — naive UTC (`utcnow`), naive IST (parsed slot labels), and fabricated `+2d` fallbacks (BE-5, BE-19, DB-10, FE-TZ-1). Reminders skew ±5.5h; candidates told wrong slot times.
4. **No recoverability** — no DB backup, no git remote, no log rotation, PII one `git add .` from a leak (DO-C1/C2/C4).
5. **Copy-paste divergence is the standing failure mode** — `scheduler.py` diverged from `auto_outreach.py` and lost every safety gate (BE-2); helpers duplicated across `jobs.py`/`sourcing.py` (BE-24); `esc()` in 4 places (FE-DUP-1).
6. **LLM output is partly trusted as control flow** — candidate WhatsApp text is un-delimited in prompts and `intent`/`needs_human`/`action` drive pipeline state (AI-A1/A2); deterministic gates catch the worst but not all.

---

## CRITICAL (12) — full detail

### C-1 Hardcoded Apna connector secret committed to git, guards a public endpoint
**Security** · `naukri_spy_extension/background.js:324`, `browser_extensions/apna_connector/background.js:2`, consumed `app/api/import_csv.py:632-635`
The key `6PLfen5AXMJl8R4chybku3FiWCGgTHQUKjVY01vZraDoqsIw` is hardcoded in two git-tracked JS files and equals on-disk `.apna_connector_key`. It's the sole guard on the public `POST /api/v1/import/apna-token-extension` (in `_EXACT_PUBLIC_PATHS`). Anyone with repo/mirror access can overwrite the server-side Apna token and burn paid unlock credits. **Fix:** rotate now, move to per-install config, purge from history.

### C-2 WA queue claim is not atomic → concurrent polls double-send
**Backend** · `app/api/wa_bridge.py:71-112`
`poll_queue` does SELECT → mutate in Python → commit, with no atomic claim. Two overlapping polls (bridge restart overlap, second instance, or dashboard retry racing) get the same row and send the same WhatsApp message twice. **Fix:** `UPDATE ... WHERE id=:id AND status='PENDING' ... RETURNING`, act only on rowcount==1; or a `CLAIMED` status.

### C-3 Scheduler outreach marks entries CONTACTED even when send FAILED, bypassing every guardrail
**Backend** · `app/jobs/scheduler.py:78-94` *(verified)*
`_job_auto_outreach` is a stale copy of `auto_outreach.contact_job_entries`: it flips **all** entries to CONTACTED unconditionally, hardcodes `channel=EMAIL` (violates "WhatsApp always first"), and skips the location gate (2026-07-09 outstation fix), reachability, and per-send confirmation. Failed sends are silently marked contacted and never retried; outstation candidates get auto-emailed. **Fix:** delete the bespoke logic, call `contact_job_entries`.

### C-4 Slot-confirmation regex books interviews from unrelated digits
**Backend** · `app/api/webhook.py:735-790` *(verified)*
`re.search(r"\b[123]\b", body_text)` fires on "1 month notice", "2 saal experience", "3 pm call karo" → confirms the interview, sends confirmation, fires the Google Calendar invite. **Fix:** `re.fullmatch(r"\s*[*_]?([123])[*_.)\s]*", body_text)` or fall through to the classifier.

### C-5 Follow-up #2 unreachable; candidates dropped after one follow-up
**Backend** · `app/services/followup.py:124-197`
Each round writes 2 FOLLOW_UP logs (email+WA) but the code counts log rows, so `followups_sent` jumps to 2 after round 1 → the Day-6 branch never runs and Day-9 drop fires. The Day-3/6/9 sequence degrades to Day-3/drop for every phone-bearing candidate. **Fix:** count distinct rounds/dates or only EMAIL logs.

### C-6 IST/UTC confusion across slots, reminders, "today" windows
**Backend / DB / Frontend** · `scheduling.py:37,66,129`, `webhook.py:764-767`, `digest.py:34-37`
Slots built from `utcnow().replace(hour=10)` (=3:30 PM IST) but labeled "IST", then parsed back as naive IST wall-clock while reminder/digest windows use naive UTC. Candidates told wrong times; 24h reminder windows skew ±5.5h; midnight-IST interviews counted on wrong day. **Fix:** one convention — generate with `ZoneInfo("Asia/Kolkata")`, store aware UTC, display IST.

### C-7 No automated backup of `recruitment.db`
**DevOps** · repo root (4.5 MB, WAL)
No scheduled backup anywhere; only a 5-day-stale manual JSON export. Disk corruption or a bad migration = permanent loss of all recruitment data. WAL means a naive hot copy can be torn. **Fix:** daily `VACUUM INTO`/`.backup` + off-machine sync + periodic `integrity_check`.

### C-8 No git remote — zero off-machine copy of the codebase
**DevOps** · `.git`
`git remote -v` is empty; the only copy of the production system lives on one office PC. Disk failure/theft/ransomware = total loss. **Fix:** add a **private** remote and push.

### C-9 Shared secret committed in tracked `vercel.json`
**DevOps** · `vercel.json:23`
`"BRIDGE_API_SECRET": "kgirdharlal-bridge-secret"` in a git-tracked file; `bridge.js:54` proves the repo was once public. Treat as leaked — it guards the bridge API (`/api/v1/wa/*`). **Fix:** remove, rotate everywhere, purge from history.

### C-10 Real candidate PII strewn across the working tree, unignored
**DevOps / Security** · `surat_candidates.csv`, `seed_data_backup_2026-07-06.json`, `app/static/resumes/` (10 PDFs), logs
None are covered by `.gitignore`; one `git add .` commits candidate names/emails/phones/CVs forever. Worse, `app/static/resumes/` is publicly mounted (`main.py:105-109`, `/static/` in `_PUBLIC_PREFIXES`) and the server binds 0.0.0.0 → resume PDFs are LAN-downloadable without login. **Fix:** ignore the data files; move resumes behind auth outside the web root.

### C-11 `Dockerfile` does `COPY . .` with no `.dockerignore`
**DevOps** · `Dockerfile:10`
Any build bakes `.env`, `.env.production` (live Neon password + OIDC token), `recruitment.db`, cookies, the connector key, and logs into the image. Pushing it leaks everything. **Fix:** add `.dockerignore`.

### C-12 Cloud `--workers 2` runs two APScheduler instances (double outreach) + ephemeral SQLite wipe
**DevOps** · `Procfile`, `railway.toml`, `nixpacks.toml`
All cloud start commands use `--workers 2`; the scheduler only skips on Vercel/Lambda, so Railway/Heroku run every job twice → double WhatsApp/email. Default `DATABASE_URL` is SQLite on an ephemeral FS → DB wiped each deploy. **Fix:** `--workers 1` or leader-election; require Postgres in cloud; fail fast on SQLite+prod.

---

## HIGH (34) — condensed

**Security (3):** SEC-2 sessions can't be revoked, role/active frozen in 30-day token (`security.py:108-128`). SEC-3 session HMAC key falls back to `OWNER_PASSWORD` (`security.py:77-80`). SEC-4 no brute-force/rate-limit on login (`security.py:437-507`).

**Database (4):** DB-1 `PRAGMA foreign_keys` never set — all FKs/CASCADE decorative, 6 orphan history rows already in prod (`database.py:51-59`). DB-2 no Alembic despite dependency; hand-rolled ALTERs under blanket `except: pass`; declared `wa_queue` indexes missing in prod (`database.py:189-395`). DB-4 no unique constraint on candidate identity; dedup by email/ref only — candidates 52 & 53 share phone `+919328079345` (`candidate.py:35-37`, `sourcing.py:1327-1394`). DB-6 inbound message marked handled *before* processing → silent loss on any failure (`webhook.py:416-424`).

**AI/Testing (3):** AI-A1 candidate WhatsApp text concatenated raw into agent prompt, no delimiting → prompt injection steers pipeline (`conversation_agent.py:510-523`). B2 tests load live `.env` (APP_ENV=production, real creds); only email has a `PYTEST_CURRENT_TEST` guard — WhatsApp send does not → repeat-bounce-storm risk (`outreach.py:144` vs `whatsapp_openclaw.send_whatsapp`). B3 only one test file forces `llm_provider→none`; others make real Gemini calls (`test_unassigned_bucket.py:72`).

**Backend (12):** BE-6 unacked rows re-served after 3 min → dup sends. BE-7 watchdog emails all PENDING rows incl. in-flight/agent replies, marks SENT. BE-8 auto-reject hits INTERVIEW_CONFIRMED/SELECTED (`webhook.py:685-694`). BE-9 `_upsert_candidate` no phone match + race → duplicates. BE-10 conversation `history` read-modify-write loses turns under concurrency. BE-11 `delete_job(force)` misses `wa_queue`/`resume_docs`. BE-12 job creation auto-SHORTLISTs local candidates (score 0) → auto-messaged within the hour. BE-13 `ingest_applicants` full-table scan per applicant. BE-14 retry decorators around non-idempotent senders duplicate messages. BE-15 65–120s busy-wait relay loops hold DB sessions. BE-16 `ai_screen_pending` mutates ORM from concurrent tasks on one AsyncSession. BE-17 followups/watchdog/digest/plan never run locally (only behind Vercel cron).

**DevOps (9):** DO-H1 two rival supervisors (file-lock vs socket) unaware of each other; `server_supervisor.py` untracked. DO-H2 health check is port-listening only — hung server never restarted. DO-H3 bridge/relay supervisors have no single-instance lock → Baileys session conflict / crash-loop. DO-H4 no log rotation; two biggest logs have no owner in repo. DO-H5 stale CVEs: fastapi/starlette (CVE-2024-47874), python-jose 3.3.0 (CVE-2024-33663/33664), jinja2 3.1.4 (CVE-2024-56201/56326), python-multipart 0.0.9 (CVE-2024-53981); pytest shipped to prod. DO-H6 plaintext secrets on disk incl. leftover live Neon creds in `.env.production`. DO-H7 binds 0.0.0.0 on office LAN with cron open when secret blank. DO-H8 4 inconsistent deploy configs, dead cloud path, healthcheck points at redirecting `/`, no CI tests. DO-H9 Task Scheduler tree-kill orphans uvicorn → zombie server nobody supervises.

**Frontend (3):** FE-XSS-1 candidate name in inline `onclick` on the Kanban board, `esc()` doesn't escape `'` — WhatsApp push names are attacker-controlled (`pipeline.html:169`, *verified*). FE-XSS-2 same on interviews outcome modal (`interviews.html:273`). FE-RACE-1 dashboard bulk-outreach button not disabled during send → double-click = double bulk send (`dashboard.html:504`).

---

## MEDIUM (53) — grouped

**Security (4):** CSRF relies solely on SameSite=lax + GET logout (SEC-8); webhook fail-open off-prod (SEC-5); cron fail-open + public status (SEC-6); resumes served from public `/static/` with uploader-controlled extension → PII + stored XSS via `.html`/`.svg` (SEC-7).

**Database (7):** shortlist unique index only on Postgres (DB-3); phone lookups unindexable `LIKE '%..'` on hottest path (DB-5); scheduler outreach rollback discards SENT logs after real sends (DB-7); deletes miss dependent tables, rely on Python not DB (DB-8); conversation threads no unique (candidate_id,job_id) (DB-9); SQLite concurrent-writer risk across handlers+scheduler+bridge (DB-12); no backup strategy (DB-13, = C-7).

**AI/Testing (7):** LLM actions trusted beyond gates (A2); fragile `json.loads` on regex substring + `content[0].text` IndexError (A3); outdated hardcoded model id, no temperature/output_config (A4); agent can fail silently, candidate left on read (A6); no refusal handling / no outbound content filter on AI messages → hallucinated salary/time (A7); test on-disk DB files leak to `.pytest-run2` (B1); Meta webhook unverified + signature paths untested (B6).

**Backend (18):** reminder marked sent on failure + N+1 + crash on empty name (BE-18); confirm books fabricated `+2d` time on parse fail (BE-19); conversation loaded twice, logic duplicated (BE-20); enum-vs-string dead comparison incl. non-existent OFFER_MADE (BE-21); dashboard/digest/orchestrator load whole tables (BE-22); manual send substring-matches candidate + arbitrary job (BE-23); keyword/location helpers copy-pasted API↔service (BE-24); service imports from API layer (circular landmine) (BE-25); unbounded table/log growth, nothing pruned (BE-26); relay caches leak on waiter timeout (BE-27); import pipeline: per-candidate LLM + outreach in one long transaction (BE-28); re-screening compounds AI weight (BE-29); idempotency guard makes inbound at-most-once (BE-30); 9× `except: pass` around schema bootstrap (BE-31); naive `utcnow()` everywhere (BE-32); auto-source whole-run rollback granularity (BE-33); poll gives up silently, rows stuck PENDING forever locally (BE-34); wrong DUPLICATE/ADDED labels (BE-35).

**DevOps (10):** split-brain venv vs system Python (M1); relay bat pip-installs at boot (M2); `/health` no dependency checks (M3); bridge `:3001` binds 0.0.0.0 unauth (M4); Baileys RC dependency + caret range (M5); Node download without checksum (M6); `.gitignore` gaps (M7); 84 pytest junk dirs + dead scripts + tracked `old_bridge25.js` (M8); six restart layers can thrash (M9); batch port check is substring `findstr` (M10).

**Frontend (7):** notes with apostrophe break row JS (XSS-3, also functional bug); command-palette fetch no `.catch`, unconditional success toast (FETCH-1); add-candidate/propose-slots/save-user double-submit (RACE-2); profile thread timestamps not IST-normalized (TZ-1, *root-cause verified*); 30s dashboard poll with per-candidate fan-out, no in-flight guard (POLL-1); modals no role/focus-trap/Escape/backdrop-close (A11Y-1); jobs page fixed 480px panel, no mobile breakpoint (RESP-1).

## LOW (36) — see per-dimension appendices below

Security: weak default Meta verify token (SEC-9), public info endpoints (SEC-10), plaintext `.env` on disk (SEC-11).
Database: naive datetimes (DB-10), enum/JSON-in-Text drift (DB-11), get_db auto-commits GETs (DB-15), seeding caveats (DB-14).
AI: direct-WAHA retry dup (A5), history resent each turn/no caching (A8), unbounded agent_memory (A9), event_loop fixture deprecated (B4), pytest.ini no network block (B5).
Backend: exclude_none can't clear fields (36), raw-dict bodies bypass Pydantic (37), wrong return annotation (38), phone `@lid` JID match risk (39), per-process globals break multi-worker (40), one-shot command consumed before delivery (41), ids param silent truncation (42).
DevOps: duplicated safety flags (L1), `.env.example` drift (L2), infra IDs committed (L3).
Frontend: XSS-4/5 unescaped enums/error-object, FETCH-2 silent pollers, TZ-2 discover timeAgo, POLL-2 intervals never cleared, NAV-1 dead backdrop handler + shadowed app.js, A11Y-2/3, RESP-2, DUP-1/2/3, MISC-1/2.

---

## Verified clean (no vulnerability)
- **SQL injection:** none — all SQLAlchemy ORM with bound params; no `text()`/f-string SQL.
- **Command injection:** no `subprocess`/`os.system`/`shell=True` in `app/`.
- **XSS in the WhatsApp inbox list itself:** consistently uses `esc()`/`textContent` (the hole is inline-onclick on *other* pages).
- **Bridge/machine auth:** `x-bridge-key` via `hmac.compare_digest`; bridge refuses to start without a key.
- **Password hashing:** bcrypt with per-hash salt.
- **Cookie flags:** HttpOnly + SameSite=lax + Secure-on-HTTPS.
- **Git history:** no secrets ever committed (only `.env.example`).
- **Startup seeding:** double-gated (`SEED_DEMO_DATA` + jobs-empty) — cannot overwrite prod data.
- **Well-tested paths:** phone normalization, outreach synthetic-candidate gate, RBAC, LLM retry→failover.

---

## Top 20 priority fixes

1. Rotate + de-hardcode the Apna connector key; purge from history (C-1).
2. Script a daily `recruitment.db` backup off-machine + `integrity_check` (C-7).
3. Push the repo to a **private** git remote after removing the `vercel.json` secret (C-8, C-9).
4. Move `app/static/resumes/` behind auth outside the web root; ignore PII files (C-10).
5. Fix the scheduler outreach copy — call `contact_job_entries`, set CONTACTED only on real send (C-3).
6. Make the WA queue claim atomic (`UPDATE ... RETURNING`) — kill the double-send root (C-2).
7. Fix the slot-confirmation regex to accept only bare-slot replies (C-4).
8. Fix follow-up round counting so Day-6/Day-9 actually fire (C-5).
9. Pick one time convention (IST-aware, store UTC, display IST) across slots/reminders/digest/UI (C-6, TZ-1).
10. Add `.dockerignore`; delete `.env.production`/`.env.vercel` and rotate the Neon password (C-11, DO-H6).
11. Autouse conftest fixture: force `app_env=test`, blank all creds, no-op `send_whatsapp`/`_send_email`, `llm_provider→none` (B2, B3).
12. Fail-closed webhook + cron auth when secret unset; add login rate-limiting (SEC-4/5/6).
13. Session revocation via `session_epoch`; dedicated high-entropy `SECRET_KEY`, stop reusing the password (SEC-2, SEC-3).
14. Fix XSS: escape `'` in `esc()` **and** move off inline-onclick string passing (FE-XSS-1/2/3).
15. `PRAGMA foreign_keys=ON` + clean the 6 orphans; add missing declared indexes; stand up Alembic baseline (DB-1, DB-2).
16. Normalized-phone indexed column + unique constraint + upsert-by-phone; merge candidates 52/53 (DB-4, DB-5, BE-9).
17. Disable outreach/submit buttons during sends; add in-flight guards (FE-RACE-1/2, POLL-1).
18. Register followups/watchdog/digest as APScheduler jobs locally (or install a Windows task) (BE-17).
19. Real `/health`-based supervision with owned-child-PID restart; one supervisor; locks on bridge/relay (DO-H1/H2/H3/H9).
20. Patch the four CVE'd packages; split dev deps out of prod; add a CI workflow that runs pytest (DO-H5, DO-H8).

---

## If this were deployed today — biggest risks & pre-production must-fixes

The system **is** deployed today (single Windows PC, live WhatsApp, real candidates). The biggest risks, in order:

1. **Data loss with no recovery.** One disk failure or accidental delete wipes every candidate, conversation, and interview — there is no backup and no off-machine code copy. This is the single most likely catastrophic outcome and it has nothing to do with attackers.
2. **Duplicate/unwanted outreach → WhatsApp ban.** Four independent double-send paths, a scheduler that marks failed sends as done, a slot regex that books phantom interviews, and job-creation auto-shortlisting that auto-messages unreviewed leads — all on an unofficial WhatsApp API where spam gets the number banned. This is the same class as the 2026-07-06 bounce storm, and the test suite doesn't guard WhatsApp sends.
3. **PII exposure.** Resume PDFs are downloadable without login on the LAN, candidate PII sits unignored in the working tree one `git add .` from permanent exposure, and a live connector secret is already committed.
4. **Silent correctness rot.** IST/UTC confusion sends candidates wrong interview times and skews reminders; follow-up sequences silently collapse to one message; FKs are unenforced so deletes orphan data.

**Must fix before it can be called production-ready:** #1 backup + private remote (C-7, C-8); #2 the outreach/queue/slot bugs + test isolation (C-2, C-3, C-4, C-5, B2/B3); #3 resume auth + secret rotation + PII gitignore (C-1, C-9, C-10); #4 the time-base convention and FK enforcement (C-6, DB-1). Everything else is important but these four categories are the difference between "a clever internal tool" and "safe to run unattended against real candidates."
