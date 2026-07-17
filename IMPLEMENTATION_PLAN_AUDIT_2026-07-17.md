# Kairos — Full Application Audit & Implementation Plan
**Date:** 2026-07-17  **Scope:** Complete app — UI/UX, validation, API, business logic, data integrity, workflows/integrations, security/RBAC.
**Method:** Six parallel read-only audits (frontend wiring, backend/validation, services/business-logic, data/dashboards with live DB queries, workflows/integrations, security/RBAC). Live DB (`recruitment.db`, 537 candidates / 10 jobs / 489 shortlist / 452 outreach / 4 interviews) inspected read-only.
**Nothing was modified.** This is a plan only. Findings are tagged **[C]** Confirmed, **[L]** Likely, **[NV]** Needs Verification.

---

## A. Executive Summary

The application is **functionally rich but structurally unsafe for autonomous operation**. Core CRUD, sourcing, WhatsApp conversation, and dashboards work in the demo/manual path, but the moment automation (cron, scheduler, bulk import, webhook) drives the pipeline end-to-end, multiple **guard bypasses, silent-failure paths, and data-integrity holes** combine into exactly the incident classes this project already lived through (the 597-credit Naukri burn, the 2026-07-06 bounce storm, the wrong-candidate WhatsApp attribution).

**The five systemic problems, in order of business risk:**

1. **Automation can act on candidates without a human gate, and the guards that exist are not on every entry path.** Bulk import auto-contacts with *all* guards disabled; `cron/schedule` runs a fully-automated "keyword 'ok' → interview on Google Calendar" chain; a WhatsApp message containing a bare "1", "2" or "3" books an interview; auto-rejection messages are machine-sent on an LLM-blended score. (Business-logic audit, §1–2.)

2. **Nothing that detects failure actually runs on the live box, and one detector reports a dead bridge as "OK".** The watchdog, digest, and the interview-advance cron are **not scheduled** by APScheduler; the Vercel crons that would run them return 405/401. So every silent-failure path below stays silent. (Workflow audit §3/§5.)

3. **Money/credit spend is automated with no audit trail or reuse-check on the Apna path** — the exact structural pattern behind the Naukri credit burn, un-applied to Apna: 6-hourly + daily unlock batches, no `log_credit_event`, no known-contact reuse, no per-day budget. (Business §2, Workflow §2.)

4. **Data integrity: SQLite foreign keys are OFF, candidate identity has no uniqueness, and the status enum drifted away from every dashboard.** Ghost rows are insertable; deletes orphan history; duplicate-phone candidates already exist live (2 groups); 30 of 489 shortlist rows are in statuses no dashboard renders, and the "Interview Scheduled" KPI shows 0 while real interviews exist. Score is displayed on three different scales (0–10 vs 0–100 vs bands). (Data audit §1–8, API audit §0.)

5. **Security: candidate PII is in git history and served unauthenticated; several destructive endpoints have no role check or no auth at all.** Real resumes/CSV committed to the repo; resumes served via public `/static`; an **unauthenticated "send arbitrary WhatsApp message" endpoint**; WhatsApp send/relink/credentials endpoints callable by a READ_ONLY user; sessions are not revocable. (Security audit C1, H1–H3, M1.)

**Bottom line:** Before any cloud/multi-tenant rollout, the app needs (a) a single enforced eligibility/human-approval gate on **every** send/spend path, (b) the failure-detection layer actually scheduled and honest, (c) FK enforcement + identity uniqueness + one shared status/score model, and (d) the security holes in §5 closed. Visual polish is secondary and mostly deferred to P2/P3.

---

## B. Critical Issues (data corruption / security / financial / wrong automation / misleading reports / workflow failure)

| # | Critical Issue | Class | Tag | Source |
|---|---|---|---|---|
| CR-1 | **Unauthenticated WhatsApp send**: `POST /api/v1/webhook/whatsapp/test` matches public prefix — anyone on the network sends messages from the company number, no auth/signature. | Security | [C] | Sec H2 / API 0.5 |
| CR-2 | **Real candidate PII committed to git** (`surat_candidates.csv`, 11 resumes under `app/static/resumes/*`, `seed_data_backup` in history) and resumes served via public `/static` mount. | Security / PII | [C] | Sec C1, H1 |
| CR-3 | **Bulk import auto-contacts with every guard bypassed**: `POST /candidates/ingest-applicants` + `outreach=true` loops `contact_candidate_now()` (eligibility/location/active-job all OFF) across *all* jobs. A 200-row outstation CSV messages 200 people instantly. | Wrong automation | [C] | Biz §2 |
| CR-4 | **Apna contact-unlock spend has no audit trail, no reuse-check, no budget**, runs every 6h + daily — structurally identical to the 597-credit Naukri burn. | Financial | [C] | Biz §2, Wf §2 |
| CR-5 | **`cron/schedule` fully-automated interview chain** (auto-`INTERESTED` on "ok" → auto slot proposal, no cap/guard) + **any message with a bare 1/2/3 confirms an interview** and writes Google Calendar. | Wrong automation | [C] | Biz §2, API 5.x |
| CR-6 | **Auto-sent rejection messages** on LLM-blended score <40, on regex/LLM-extracted age outside 18–45, and on `location_comfort=no` — contradicts the stated "reject = draft only" rule; an LLM hallucination or "my son is 12" triggers a live rejection. | Wrong automation | [C] | Biz §2/§6, API 6.4 |
| CR-7 | **Failure-detection layer never runs on the live box**; watchdog can report a disconnected bridge as "OK"; Vercel crons 405/401. Every silent-failure path stays silent. | Workflow failure | [C] | Wf §3/§5 |
| CR-8 | **Duplicate candidate messaging is structurally possible**: initial contact has no idempotency key; `/wa/poll` claim + ACK-failure resend + no cross-trigger scheduler lock + send-before-commit. | Wrong automation | [C]/[L] | API 7.1, Biz §3/§8, Wf W1 |
| CR-9 | **Webhook drags advanced/terminal candidates backwards**: a confirmed-interview candidate asking "what time?" drops to `QUERY_PENDING`; a REJECTED one saying "yes" → `RESUME_REQUESTED`. Transition validation exists at only 1 of ~8 write sites. | Data integrity | [C] | Biz §1, API 6.5 |
| CR-10 | **SQLite foreign keys are OFF** (`PRAGMA foreign_keys` never set): ghost shortlist/interview rows insertable against missing candidates/jobs; every delete path orphans `shortlist_status_history` (6 orphans live). | Data integrity | [C] | API 0.1, Data §7 |
| CR-11 | **Status enum drifted from dashboards**: 30/489 shortlist rows in statuses no page renders; "Interview Scheduled" KPI shows 0 while 2 CONFIRMED interviews exist; "Shortlisted now" can never be non-zero. | Misleading reports | [C] | Data §1 |
| CR-12 | **Score shown on 3 scales** (dashboard 0–10, everywhere else 0–100, discover bands) — a 65 renders a 650%-wide always-green bar on the dashboard flagship table. | Misleading reports | [C] | UI D2, Data §2 |
| CR-13 | **READ_ONLY role can send WhatsApp, relink the company device, and overwrite Meta credentials** — `/wa/dashboard/*` and `/wa/cloud-settings` have no role check. | Security | [C] | Sec M1, API 7.3 |
| CR-14 | **Live Naukri session cookies exposed to any session** via `GET /sourcing/naukri-resdex/captured-calls` (stores/returns raw request headers incl. Cookie). | Security | [C]/[NV] | API 8.2 |
| CR-15 | **Location gate defeated by substring aliases** ("pal" ⊂ "Palanpur" → outstation classified local) — the load-bearing check for "outstation never auto-contacted". | Wrong automation | [C] | Biz §5 |
| CR-16 | **Timezone skew end-to-end**: slots generated from `utcnow()` but labelled "IST", stored naive, written to calendar as `Z` — candidate told a time ~5.5h off what lands on the calendar; parse-failure silently books "now + 2 days". | Data integrity | [C] | Biz §5, Wf G8 |
| CR-17 | **`seed_real_data.py` unconditionally DELETEs all candidates/jobs/shortlist** against the live DB with no env gate/confirm — one accidental run wipes 537 candidates. | Data loss | [C] | Data §11 |
| CR-18 | **Shortlist create bypasses the transition guard**: `POST /shortlist {status:"HIRED"}` creates an entry directly at HIRED; re-score endpoint demotes an INTERVIEW_CONFIRMED candidate to REJECTED with no guard. | Data integrity | [C] | API 3.2/3.3 |

---

## C. Module-Wise Findings

> Priorities: **P0** immediate risk to security/data/finance/core ops · **P1** major workflow/business-logic failure · **P2** important validation/UI/ops · **P3** cosmetic/consistency.

### C.1 Authentication, RBAC & Security

| Module/Page | Issue | Type | Current | Expected | Business Impact | Prio | Root Cause | Fix |
|---|---|---|---|---|---|---|---|---|
| `webhook.py:211` `/webhook/whatsapp/test` | Unauth arbitrary WA send [C] | Security | Public-prefix match → no auth | Auth+role, or delete | Spam/ban from company number; abuse | P0 | Prefix whitelist too broad (`security.py:60`) | Remove test route or exact-path auth it; tighten prefix |
| git repo / `app/static/resumes/*`, `surat_candidates.csv` | PII in history + served public [C] | Security | Tracked + `/static` public | Purge history; auth'd resume route | GDPR-class PII leak on any repo/backup access | P0 | Committed before `.gitignore` fix; static mount | `git filter-repo`/BFG + `git rm --cached`; serve resumes via authed endpoint |
| `wa_bridge.py:513,915,933,989` `/wa/*`, `/wa/cloud-settings` | No role check [C] | Security | Any session (incl READ_ONLY) can send/relink/set creds | RECRUITER+/ADMIN only | Low-priv staff can hijack WA, change number | P0 | Missing `require_role` | Add `require_role` to all mutating WA endpoints |
| `sourcing.py:752,782` captured-calls | Live Naukri cookie exposure [C] | Security | Stores/returns raw request headers | Never store/echo Cookie header | Recruiter's Naukri session stealable | P0 | Debug endpoint left in | Strip Cookie header on store; role-gate; or remove |
| `security.py:108-128` sessions | Not revocable [C] | Security | Cookie trusted to expiry (≤30d); deactivate/demote/reset don't invalidate | Re-check `is_active`+role from DB, or token-version | Offboarded staff keep access | P0 | Stateless cookie, no DB recheck | Add token-version bumped on reset/deactivate; recheck in middleware |
| `webhook.py:1070` `/webhook/meta` | Unsigned + auth-blocked [C]/[NV] | Security | No `X-Hub-Signature-256`; not in public list → Meta 401'd | Signature-verified + reachable | Cloud inbound silently lost OR spoofable | P0 | Missing sig check + path list | Add sig verify; add to public list only with sig |
| `security.py:437` `/login` | No brute-force protection [C] | Security | Unlimited attempts, known user `kirti` | Rate-limit/lockout | Online password guessing | P1 | No throttle | Add attempt counter + lockout/backoff |
| `import_csv.py:578`, extensions | Apna connector key hardcoded in committed extension JS [C] | Security | Shared secret in `background.js` | Secret from config, rotated | Forged Apna token poisoning | P1 | Secret in tracked source | Move to env; rotate; untrack |
| `security.py:117-121` | Legacy 2-field token defaults to ADMIN [C] | Security | 2-part payload → ADMIN | Reject legacy tokens | Priv-escalation if secret leaks | P1 | Back-compat branch | Remove ADMIN default |
| `users.py:60-80` | Last-admin / self-lockout unguarded [C] | Security/Logic | Can deactivate/demote only admin | Block last-admin change | Total lockout | P1 | No guard | Guard against demoting/deactivating last ADMIN & self |
| `main.py:57-63` CORS | Wildcard-subdomain inert; `allow_credentials` + `*` methods [C] | Security | Railway origin never matches (glob unsupported) | Exact origins only | Intended origin blocked | P3 | Starlette exact-match | Use explicit origins; drop glob |

### C.2 Backend API & Validation

| Module/Page | Issue | Type | Current | Expected | Impact | Prio | Root Cause | Fix |
|---|---|---|---|---|---|---|---|---|
| `database.py:56-64` | FKs never enabled on SQLite [C] | Database | Ghost rows insertable; CASCADE decorative | `PRAGMA foreign_keys=ON` | Orphans, ghost joins | P0 | Missing pragma | Enable FK pragma on connect; clean 6 orphans |
| `candidate.py:35-37` | No unique on email/normalized phone [C] | Database | App-level dedupe only; 2 dup groups live | Unique constraint + normalize | Duplicate people, double outreach | P0 | No constraint | Add normalized-phone unique / dedupe key |
| `shortlist.py:21-26` `POST /shortlist` | No existence check; HIRED-jump; dup→500 [C] | Validation | Accepts any status/ids; unique→500 | Validate ids+transition; 409 on dup | Fake progress, crashes | P0 | No schema/transition guard on create | Enforce transition; verify FKs; map IntegrityError→409 |
| `shortlist.py:296-299` re-score | Demotes advanced candidates [C] | Business Logic | Overwrites status unconditionally | Guard `ADVANCED_STATUSES` | Confirmed interview → REJECTED | P0 | Missing guard (present elsewhere) | Add advanced-status guard |
| `outreach.py:23-42` `/outreach/send` | Bypasses all guards [C] | Business Logic | Raw `send_outreach`, no gate/dedupe | Route via gated path | Message REJECTED/closed-job candidates | P0 | Legacy raw path | Gate through `contact_job_entries`; add idempotency |
| `import_csv.py:255,337` uploads | No size cap [C] | Validation | `file.read()` unbounded | 5MB cap like resumes | OOM DoS | P1 | Missing cap | Add byte cap |
| `import_csv.py:152-171` import dedupe | Email/source_ref only, case-sensitive, not phone [C] | Data Integrity | Dup candidates by phone/case | Phone-normalized dedupe | The live dup groups | P1 | Inconsistent dedupe | Unify on normalized-phone dedupe |
| `webhook.py:58-74`, `889-895` | Salary heuristic (<100→LPA) writes ORM directly, no cap [C] | Business Logic | "50" → 50 LPA | Bounds + review bucket | Corrupted salary gate | P1 | Naive parse | Cap + route ambiguous to review |
| `interviews.py:27,46` | `scheduled_at` str→`fromisoformat`→500; past dates; no dup check [C] | Validation | Bad date 500s; double-book | 422 + dedupe + future-only | Double interviews/invites | P1 | Loose typing | Use datetime type; dedupe (cand,job,round) |
| `interviews.py:176` outcome | Free-text outcome; NO_SHOW logged COMPLETED; send-before-commit [C] | Business Logic | Any string; analytics undercount; re-send on retry | Enum + set NO_SHOW + commit-then-send | Wrong analytics, double msgs | P1 | No enum/order | Validate enum; reorder commit; set NO_SHOW |
| `candidates.py:673-716` | PATCH `exclude_none` un-clearable + no reachability recheck; DELETE orphans history [C] | Validation/DB | Can't null bad email; orphans | Allow clear + recheck; soft-delete | Bad contacts stuck; orphans | P1 | `exclude_none`; FK off | Explicit clear semantics; cascade/soft-delete |
| List endpoints (candidates/shortlist/outreach/interviews/jobs) | Unbounded/negative `limit` [C] | Performance | `?limit=1e7` streams table | Cap + `ge=0` | DoS/latency | P2 | No bounds | Clamp limit; reject negatives |
| `jobs.py:233,305` | JD as query param [C] | API | Multi-KB JD in URL | `Body(...)` | 414 on big JD; JD in logs | P2 | Scalar binding | Move to request body |
| `jobs.py:12-46` job ranges | No min≤max validation [C] | Validation | `salary_min>salary_max` inverts gate | Cross-field validator | Wrong shortlisting | P2 | No validator | Add range validators |
| `cron.py`, several | Failures return HTTP 200 `{"error":..}` [C] | API | Monitors see success on crash | Proper status codes | Blind to failures | P2 | Inconsistent shapes | Standardize error envelope + status |
| `database.py:284-427` | `ensure_schema` swallows all exceptions [C] | Database | Failed migration silent | Log + fail loud | Missing idempotency index etc. | P2 | Bare `except: pass` | Log failures; surface critical |
| Missing indexes (`candidates.phone/whatsapp`, `shortlist.status`, `outreach_log.status`) | Full scans [C] | Performance | Unindexed webhook LIKE per msg | Add indexes | Latency at scale | P2 | No indexes | Add indexes |

### C.3 Business Logic / Services

| Module/Page | Issue | Type | Current | Expected | Impact | Prio | Root Cause | Fix |
|---|---|---|---|---|---|---|---|---|
| `candidates.py:108-120` + `auto_outreach.py:260-269` | Bulk import auto-contact, guards OFF, all jobs [C] | Business Logic | 1-click messages whole CSV | Per-job, guarded, human-confirmed | Bounce-storm class | P0 | `contact_candidate_now` misused for bulk | Route bulk through gated per-job path; require confirm |
| `cron.py:175-257` `cron_schedule` | Auto interview proposals, no guard/cap [C] | Business Logic | INTERESTED→slots, unbounded | Guard + cap + human step | Uncontrolled scheduling | P0 | No guard on this path | Add eligibility guard + per-run cap + HR gate |
| `webhook.py:737` | Bare "1/2/3" confirms interview [C] | Business Logic | Regex `\b[123]\b` books slot | Require explicit confirm context | Mis-booked interviews | P0 | Over-broad regex | Require unambiguous confirmation token |
| `webhook.py:687-926` | Auto-rejection messages sent by machine [C] | Business Logic | Score/age/location auto-reject+msg | Draft-only, human sends | Wrongful rejection to real people | P0 | Contradicts stated rule | Make rejections draft-only |
| `sourcing.py:1216-1307` | Apna unlock: no audit/reuse/budget, 6h+daily [C] | Financial | Re-unlocks same profiles | `log_credit_event`+reuse+budget | Credit burn | P0 | Safeguards only on Naukri newest path | Port credit-event + known-contact reuse + daily cap |
| `location_match.py:50-56,114-122` | Substring alias match defeats outstation gate [C] | Business Logic | "pal"⊂"Palanpur"→local | Word-boundary match | Outstation auto-contacted | P0 | Substring `in` | Token/word-boundary matching |
| `webhook.py:107-154` + `shortlist.py:116-128` | Backward status regression; guard at 1 of ~8 sites [C] | Business Logic | Advanced→QUERY_PENDING etc. | Central guarded transition | Corrupt pipeline state | P0 | No central transition enforcement | Single `set_status()` w/ validation on all writers |
| `scheduling.py:36-131`, `calendar_invite.py:154` | UTC/IST skew; parse-fail books now+2d [C] | Business Logic | Wrong times told/stored | Coherent tz; fail loud | Missed interviews | P1 | utcnow labelled IST | Use tz-aware IST throughout; no silent fallback |
| `scheduler.py:76` vs `cron.py:143` | APScheduler outreach has no MAX_PER_RUN cap [C] | Business Logic | Backlog blasted in one run | Same cap as cron | Burst send | P1 | Missing arg | Pass `max_outreach_per_run` |
| `followup.py:162-172`, `webhook.py:474-499` | Cross-job reply doesn't stop other job's cadence; early returns never mark REPLIED [C] | Business Logic | Declined candidate still followed up | Reply stops all cadences | Repeat contact after "no" | P1 | Per-(cand,job) reply scope | Global reply suppression by phone |
| no suppression list | No permanent "never contact" opt-out [L] | Business Logic | "stop" only closes one job | Persistent phone suppression | Re-contact after opt-out | P1 | No suppression table | Add do-not-contact list |
| `sourcing.py:1357-1374` upsert | Dedupe on email/source_ref not phone [C] | Data Integrity | Naukri+Apna same phone → 2 rows | Phone-normalized dedupe | Double cadences | P1 | Inconsistent w/ ingest path | Unify dedupe |
| `jd_analyzer.py:211-221,451-463` | Monthly-salary `_to_monthly` mangles; LLM path drops `fresher_allowed`/notice [C] | Business Logic | ₹1.2L/mo→₹10k; freshers rejected | Plausibility + parity | Auto-reject real candidates | P1 | Heuristic + missing field | Plausibility check; parity across LLM/regex |
| `shortlist_rules.py:163-179` | Skill substring match false positives ("java"⊂"javascript") [C] | Business Logic | Wrong PASS | Token match | Wrong shortlist | P1 | `in` matching | Word-boundary skill match |
| `watchdog.py:70-117` | Email reroute bypasses queue validator; wrong-record by LIKE [C] | Business Logic | Paused-job queue emailed | Validate before reroute | Bounce storm via healing path | P1 | Validator skipped | Run `validate_queue_item` before reroute |
| `webhook.py:257-400` `_front_desk` | No per-phone rate limit; LLM call+candidate per msg [L] | Business Logic | Bot can spam LLM+rows | Per-phone daily cap | Cost/junk records | P2 | No cap | Add per-phone rate limit |
| Thresholds 65/40, 70/45, 80/60, 90/75 | 4 "good candidate" definitions [C] | Business Logic | Different sets per surface | One shared band model | Inconsistent decisions | P2 | Re-hardcoded | Centralize thresholds |

### C.4 Data Integrity & Dashboards

| Module/Page | Issue | Type | Current | Expected | Impact | Prio | Root Cause | Fix |
|---|---|---|---|---|---|---|---|---|
| pipeline/dashboard/analytics/digest | Status maps drifted; 30/489 invisible; "Interview Scheduled"=0 [C] | Data Integrity | Legacy 8-status subset | Shared full enum | HR can't see interview-stage people | P0 | Hardcoded subsets | Single shared STATUS list/rank consumed everywhere |
| dashboard flagship table | Score treated 0–10 [C] | Data Integrity | 650%-wide bars | 0–100 everywhere | Misleading scores | P1 | Wrong scale | Fix to 0–100 |
| analytics avg score | 479/489 rows score=0 → avg 1.14; two "avg" defs same page [C] | Data Integrity | Junk-driven KPI | Exclude 0 consistently | Meaningless metric | P1 | Legacy zeros | Backfill or exclude 0 uniformly |
| interviews 13/15 | Stale CONFIRMED past-dated, never completed; pair status INTERESTED [C] | Data Integrity | Stuck "awaiting outcome" | Complete/close + reconcile | Wrong dashboards | P1 | No completion path run | Complete + reconcile; schedule post-interview cron |
| candidates 630/631, 52/53 | Dup/shared phones unmerged; no dup flag column [C] | Data Integrity | Counted twice everywhere | Merge + persisted flag | Inflated counts | P1 | Detection-only dedupe | Merge; add flag column |
| candidate 427/job 9 | 7 INITIAL_CONTACT sends (cap breach via NULL attempt) [C] | Data Integrity | Legacy NULL bypasses cap | Backfill attempt_number | Over-messaging | P1 | Pre-cadence rows | Backfill + count NULLs in cap |
| `uq_outreach_idempotency` | May not exist on outreach_log (created in try/except) [NV] | Database | Guard maybe absent | Verify index exists | Duplicate follow-ups | P1 | Swallowed DDL | Verify/recreate index |
| pipeline `limit=500` | 489 rows now — 11 from silent truncation [C] | Data Integrity | Board will truncate soon | Server-side aggregate | Missing candidates on board | P2 | Client cap | Move counts server-side |
| wa_queue 7 FAILED | "Connection Closed", never retried, alerted daily [C] | Workflow | Perpetual digest noise | Retry/dead-letter | Noise + lost msgs | P2 | No auto-retry run | Schedule watchdog; dead-letter view |
| `seed_real_data.py:449` | Unconditional destructive DELETE on live DB [C] | Data Loss | One run wipes 537 | Env gate + confirm | Catastrophic loss | P0 | No guard | Add APP_ENV guard + prompt |

### C.5 Workflows & Integrations

| Module/Page | Issue | Type | Current | Expected | Impact | Prio | Root Cause | Fix |
|---|---|---|---|---|---|---|---|---|
| `scheduler.py:132-155` | Watchdog/digest/schedule/post-interview NOT scheduled locally [C] | Workflow | Only manual button runs them | Register all jobs | No failure detection | P0 | Not registered | Register jobs (+ leader lock) |
| `vercel.json` crons | POST routes hit by GET + wrong secret header → 405/401 [L] | Workflow | Vercel crons never fire | Match method+header | Cloud automation dead | P1 | Method/header mismatch | Fix method + `Authorization: Bearer` |
| `wa_bridge.py:71-111` `/wa/poll` | Read-then-write claim, no lock [C] | Workflow | Duplicate sends under overlap | Atomic claim `FOR UPDATE SKIP LOCKED` | Double messages | P0 | No locking | Atomic claim; per-process throttle→shared |
| `bridge.js:183-194` ACK | Send ok + ACK fail → resend [C] | Workflow | Delivered msgs re-sent on restart | Idempotent send / ack retry | Duplicate candidate msgs | P0 | No idempotency | Idempotency key on send; retry ACK |
| `webhook.py:418-426` inbound | Dedup committed before processing; exception → msg lost, dedup burned [C] | Workflow | Reply silently lost | Process-then-commit / DLQ | Candidate never answered | P0 | At-most-once ordering | Commit dedup after success; log_error; DLQ |
| `watchdog.py:46-66` | Disconnected bridge reported OK [C] | Workflow | No alert when DISCONNECTED | Alert on any non-CONNECTED | Blind to outage | P0 | Alert only if still CONNECTED+stale | Alert on disconnect too; 2nd channel |
| `calendar_invite.py:88-101` | Calendar failures invisible; candidate still told "confirmed" [C] | Workflow | Silent no-calendar | Verify + alert on fail | Missed interviews | P1 | Return discarded, no retry | Check result; retry; alert |
| `webhook.py:771-772` | SCREENING silently promoted to FACE_TO_FACE → onto calendar [C] | Workflow | Policy bypass by conversion | Keep round; block calendar | Screening calls on calendar again | P1 | Round rewrite | Remove promotion |
| `email_queue_sheets.py`, `outreach.py:139` | Sheet double-append on retry (no idempotency) [C] | Workflow | Candidate emailed twice | Idempotency column | Double emails | P1 | Retry w/o key | Add idempotency to row |
| `sourcing.py:28,289,343` relay | In-memory queues break multi-worker/serverless [C] | Workflow | Permanent timeouts if scaled | DB/redis-backed | Sourcing broken in cloud | P1 | Module globals | Externalize state |
| calendar cleanup | No cancel/delete path; stale events accumulate [C] | Workflow | 29-event mess recurs | Cancel on interview cancel | Calendar clutter | P2 | No delete path | Add cancel/METHOD:CANCEL |
| `Dockerfile:18` / compose | SQLite fallback path in container not persisted [C] | Deployment | Data vanishes on rebuild if fallback | Refuse SQLite in prod / mount vol | Data loss | P1 | Unpersisted `/app/data` | Guard + volume |
| `config.py:52` confirm links | Default LAN IP / paused Vercel host [C]/[NV] | Workflow | Candidate confirm links dead off-network | Public base URL | Candidates can't confirm | P1 | Unset base URL | Set `INTERVIEW_CONFIRMATION_BASE_URL` |
| `registry.py:43-49` mock adapter | `.env` could set `USE_MOCK_ADAPTERS=true` in prod [C] | Workflow | Mock data could leak | Hard block in prod | Fake candidates | P2 | Env-driven | Refuse mock when APP_ENV=production |

### C.6 Frontend UI / UX

| Module/Page | Issue | Type | Current | Expected | Impact | Prio | Root Cause | Fix |
|---|---|---|---|---|---|---|---|---|
| base.html:774, dashboard/system cron buttons | Cron UI buttons omit `X-Cron-Secret` → 401; command-palette shows false "success" toast [C] | Unwired Function | System page actions dead; dishonest toast | Send secret / server proxy; check `res.ok` | Owner thinks tasks ran | P1 | Missing header + no ok-check | Proxy crons via authed endpoint; honest toasts |
| dashboard vs 5 pages | Status badge colors disagree; score scale differs [C] | UI/UX | Same status different colors | Shared badge+scale map | Confusing/misleading | P2 | Per-page maps | Central badge+score module |
| shortlist/resumes/system inline onclick | Data with `'`/traceback in onclick string breaks handler; `esc()` doesn't escape quotes [C] | UI/UX | Notes/folders/errors break controls | Event listeners / proper escaping | Broken buttons | P2 | Inline onclick + weak esc | Use addEventListener/dataset |
| import.html:11 | CSV card functional while banner says "disabled" [C] | UI/UX | Contradictory | Match copy to state | Confusing/risky import | P2 | Stale copy | Hide card or fix copy |
| shortlist/interviews/users | Mass/sensitive actions (bulk outreach, reminders, pw reset) no confirm [C] | UI/UX | One click mass-sends | Confirm dialog | Accidental blasts | P1 | Missing confirm | Add confirm dialogs |
| jobs.html:689,562 | Chips use non-existent CSS vars (`--bg-card`/`--text`/`--border`) [C] | UI/UX | Blank/fallback colors | Use real vars | Broken styling | P3 | Wrong var names | Fix var names |
| candidates/shortlist/pipeline/outreach/resumes/wa | Client-side search/filter over capped fetch (500–2000) [C] | UI/UX | Search misses records past cap | Server-side search/paginate | Silent data loss in UI | P2 | Client filtering | Server-side query |
| naukri_search.html:335 | "Save Selected" re-runs search → selection/result mismatch [C] | Unwired Function | Saves possibly-different set | Save fetched rows | Wrong candidates saved | P2 | Re-fetch to save | Save from loaded set |
| users.html | No self-service change-password UI (endpoint exists) [C] | Missing Feature | Only admin reset | Add change-pw screen | Users can't rotate pw | P2 | No UI | Add screen |
| — | No Naukri credit-visibility UI despite burn history [C] | Missing Feature | No cost dashboard | Credit report page | Blind to spend | P2 | No UI | Add credit dashboard |
| modals/inputs/toasts | a11y: `✕` no aria-label; inputs placeholder-only; toast no `aria-live` [C] | UI/UX | Screen-reader gaps | Labels + aria-live | Accessibility | P3 | Missing attributes | Add labels/aria |
| dashboard/system polling | 8–60s polling no backoff/teardown [L] | Performance | ~10 req/30s idle | Pause on hidden/error | Load | P3 | setInterval | Backoff + visibility API |

---

## D. Missing / Unclear / Contradictory Business Rules

For each: **Current behaviour → Required business decision → Recommended rule → Modules affected.**

1. **Human approval before outreach.** Current: "SHORTLISTED = human-approved" is asserted but SHORTLISTED is set by automation; several paths send with no human. Decision: *Is a human review step mandatory before first contact?* Recommended: **Yes — no INITIAL_CONTACT without an explicit approve action or an owner-enabled "auto" flag per job.** Modules: `auto_outreach`, `cron`, `import_csv`, `candidates.ingest-applicants`, `outreach`.

2. **Permanent do-not-contact.** Current: "stop" closes one job only; re-sourcing re-contacts later. Decision: *Does opt-out apply forever and across jobs?* Recommended: **Global suppression by phone; never re-contact.** Modules: webhook reply handling, `followup`, `sourcing` upsert.

3. **Interview confirmation semantics.** Current: bare 1/2/3 or any "ok" advances toward a booked calendar interview with no human. Decision: *Can the bot auto-book, or only propose for HR confirmation?* Recommended: **Bot proposes; a bare digit must be in an unambiguous confirmation context; HR confirms calendar-eligible rounds.** Modules: `webhook`, `cron_schedule`, `scheduling`, `calendar_invite`.

4. **Rejection sending.** Current: auto-sent on score/age/location. Docs say draft-only. Decision: *Never auto-send rejections?* Recommended: **Rejections are drafts; a human sends.** Modules: `webhook`, `followup`, `post_interview`.

5. **Credit spend policy (Apna & Naukri).** Current: Apna auto-unlocks with no audit/budget. Decision: *Daily unlock budget + reuse rule + audit for all portals.* Recommended: **Per-portal daily cap; never re-unlock a stored contact; log every spend event.** Modules: `sourcing`, `naukri_credit`, `scheduler`, `cron`.

6. **Status lifecycle & legal transitions.** Current: only one writer validates; backward moves allowed. Decision: *Define the allowed transition graph and terminal states.* Recommended: **Single `set_status()` enforcing the graph on every writer; terminal states immutable except by explicit HR override.** Modules: `shortlist` model, `webhook`, `sourcing`, `followup`, `interviews`, all APIs.

7. **Salary interpretation.** Current: LPA-vs-monthly heuristics differ (`<100→LPA` in webhook, `≥100k→annual` in JD, 3k–300k rules window vs 1k–100M data-quality). Decision: *Canonical unit + plausibility window.* Recommended: **Store monthly INR; one plausibility window; ambiguous → review bucket, never auto-decision.** Modules: `jd_analyzer`, `webhook`, `shortlist_rules`, `data_quality`, `scoring`.

8. **Location matching.** Current: three different rules; substring aliases leak. Decision: *One classifier; how is "willing to relocate" handled?* Recommended: **Single word-boundary classifier; missing location = review, never assume local.** Modules: `location_match`, `sourcing`, `scoring`.

9. **Duplicate/identity.** Current: detection-only; no unique constraint; two dedupe paths. Decision: *Canonical identity key.* Recommended: **Normalized phone is the identity key with a persisted merged/duplicate flag.** Modules: candidate model, `duplicates`, `sourcing`, `import_csv`.

10. **Calendar policy scope.** Current: face-to-face-only enforced by filter but bypassed by round promotion; no cancellation. Decision: *Confirm exact calendar-eligible rounds and cancel behaviour.* Recommended: **Only FACE_TO_FACE/HR/FINAL; cancel event when interview cancelled; never promote screening.** Modules: `calendar_invite`, `interview_calendar`, `webhook`.

11. **"Good candidate" thresholds.** Current: 4 different band definitions. Decision: *One band scheme.* Recommended: **Single shared thresholds (e.g., ≥65 shortlist / <40 reject / else review) consumed by all UI + services.** Modules: `scoring`, `shortlist_rules`, `job_intelligence`, all templates.

12. **Quiet hours.** Current: none — messages can go at 3 AM IST. Decision: *Define send window.* Recommended: **09:00–20:00 IST send window for all outreach/reminders.** Modules: `auto_outreach`, `followup`, `scheduler`, `scheduling`.

---

## E. End-to-End Workflow Gaps (step → where it breaks)

**E.1 Sourcing → shortlist → contact**
Portal scrape → `_upsert_candidate` (dedupes by email/ref, *not phone* → dup rows) → `_score_and_shortlist` (auto-SHORTLIST ≥65; junk data can hit REJECT instead of review) → auto-`contact_job_entries` (guarded on cron/scheduler; **bypassed on bulk import**) → send. **Gaps:** phone dedupe missing; no human approval; Apna credit spend unaudited; partial-source run indistinguishable from complete.

**E.2 Outbound WhatsApp**
`send_whatsapp` → `wa_queue` row (or direct Cloud send with **no queue/tracking**) → bridge `/wa/poll` (**claim race, no lock**) → Baileys send → `/wa/ack` (**ACK fail → resend**; resurrects CANCELLED rows). **Gaps:** initial contact has no idempotency; retry≥3 strands PENDING with no dead-letter; throttle is per-process.

**E.3 Inbound WhatsApp**
Baileys → `/wa/inbound` (**posts once, no local buffer**) → `_handle_inbound` (**dedup committed before processing**; exception → message lost, dedup burned, no alert) → candidate match by **LIKE last-10 `.first()`** (wrong-record risk) → `converse()` (LLM writes profile fields straight to DB → drive auto-reject) → reply. **Gaps:** at-most-once loss; wrong-candidate attribution; LLM-hallucinated fields cause automated rejection; concurrent messages race on `conv.history`.

**E.4 Interview scheduling**
INTERESTED (auto from "ok") → `cron_schedule` proposes slots (**no guard/cap**) → candidate sends "1/2/3" (**or any message containing a digit**) → `confirm_interview_slot` (**tz skew; parse-fail books now+2d**) → `INTERVIEW_CONFIRMED` + calendar write (**failure invisible; screening promoted to FTF**). **Gaps:** no human gate; wrong times; silent calendar failures; no cancellation cleanup.

**E.5 Follow-up cadence**
CONTACTED → `send_followups` (24h/3-attempt, idempotency-keyed — solid) — **but** cross-job reply doesn't stop the other job; early-return webhook paths never mark REPLIED; legacy NULL-attempt rows evade the cap. **Gaps:** repeat contact after decline; cap bypass on legacy rows.

**E.6 Failure detection / recovery**
Watchdog should retry FAILED, reroute stuck, alert on bridge death — **but it isn't scheduled locally**, reports disconnected bridge as OK, alerts only via the (possibly-broken) email channel, and its reroute bypasses the queue validator. **Gaps:** the whole safety net is effectively off on the live box.

---

## F. Priority-Based Action Plan

### P0 — Critical (security, data, finance, core ops) — do first
1. Close CR-1 unauth WA send; CR-13 role-gate all `/wa/*` mutating + cloud-settings; CR-14 remove/redact captured-calls. *(security)*
2. Purge PII from git history + untrack resumes/CSV; serve resumes via authed route (CR-2). *(security)*
3. Add `seed_real_data.py` env guard + confirm (CR-17); back up DB now. *(data loss)*
4. Enable SQLite FK pragma + clean orphans (CR-10); add normalized-phone identity uniqueness.
5. Kill the guard-bypass send paths: bulk-import auto-contact (CR-3), `/outreach/send` raw (API 4.1), route everything through one gated `send`. *(wrong automation)*
6. Port Apna credit audit + reuse + daily budget (CR-4). *(finance)*
7. Central `set_status()` with transition validation on all writers (CR-9, CR-18); guard re-score.
8. Fix `/wa/poll` atomic claim + initial-contact idempotency + ACK idempotency (CR-8). *(dup messaging)*
9. Schedule the failure-detection layer + make watchdog honest on disconnect (CR-7). *(without this, nothing else's safety net runs)*
10. Location word-boundary matching (CR-15); disable auto-rejection sends (CR-6); neutralize the bare-digit interview confirm + cron_schedule auto-chain (CR-5).

### P1 — High (major workflow/business-logic)
Timezone coherence (CR-16); APScheduler outreach cap; cross-job reply suppression + global do-not-contact; phone dedupe in sourcing/import; salary + fresher parsing fixes; interview create/outcome validation + NO_SHOW; calendar failure surfacing + no screening promotion; email double-append idempotency; relay state externalization; login rate-limit; session revocation; confirm-link base URL; Docker SQLite guard; verify `uq_outreach_idempotency`; reconcile stale interviews 13/15; merge live dup candidates; backfill outreach attempt_number; missing-UI confirmations for mass actions.

### P2 — Medium (validation, UI, ops)
Upload size caps; list-endpoint limit clamps; JD in body not query; job range validators; standardized error envelope + status codes; missing DB indexes; unify status maps + score scale + badge colors across UI; server-side search/pagination; fix import.html copy; Naukri "Save Selected" from loaded set; front-desk rate limit; credit-visibility UI; self-service change-password UI; centralize thresholds; quiet-hours window; calendar cancellation path; mock-adapter prod block.

### P3 — Low (cosmetic/consistency)
CSS var fixes; inline-onclick → event listeners; a11y labels/aria-live; polling backoff; CORS glob cleanup; remove dead code (`scoreColor`, `arc`, `autoFetchAllContacts`, shadowed app.js); remove/hook up the ~20 orphaned endpoints; de-duplicate alias tables.

---

## G. Implementation Sequence (dependency-ordered)

**Phase 0 — Safety net & backups (before any change).**
Full DB + repo backup → add `seed_real_data.py` guard → enable FK pragma on a *copy* and verify → confirm current `.env` `APP_ENV`/secrets. (No dependencies; unblocks safe iteration.)

**Phase 1 — Data foundation.** Central status model + `set_status()`; normalized-phone identity + dedupe; clean orphans; merge live dups; verify/recreate idempotency index. *(Depends on Phase 0 FK pragma. Blocks Phases 2–4 because they rely on trustworthy status + identity.)*

**Phase 2 — Single guarded send/spend gate.** One `send_outreach` entry enforcing eligibility+location+active-job+idempotency+quiet-hours; route bulk import, `/outreach/send`, cron, scheduler, webhook through it; port Apna credit audit/budget. *(Depends on Phase 1 status/identity. Blocks re-enabling any automation.)*

**Phase 3 — WhatsApp reliability.** Atomic queue claim; ACK idempotency; inbound process-then-commit + DLQ; wrong-record match fix; watchdog scheduled + honest + validator-gated reroute. *(Depends on Phase 2 send gate for reroute correctness.)*

**Phase 4 — Interview/calendar correctness.** Timezone coherence; remove bare-digit/auto-chain; screening-promotion removal; calendar failure surfacing + cancellation; reconcile stale interviews. *(Depends on Phase 1 status + Phase 3 inbound.)*

**Phase 5 — Security hardening.** PII purge; route-protection sweep; session revocation; login rate-limit; secret rotation; captured-calls redaction. *(Mostly independent; can run parallel to 1–4 but PII purge should precede any push to a remote.)*

**Phase 6 — Validation & API hygiene.** Schema bounds, size caps, limit clamps, error-envelope standardization, indexes, JD-in-body. *(Independent; parallelizable.)*

**Phase 7 — UI consistency & UX.** Shared status/score/badge module; server-side search; confirm dialogs; cron-button auth; import copy; missing screens; a11y; dead-code removal. *(Depends on Phase 1 status model for the shared UI map.)*

---

## H. Testing Plan

**Unit** — `set_status()` transition graph (legal/illegal/terminal); salary parsers (LPA/monthly/junk→review); `classify_location` word-boundary (Palanpur≠local, Sikkim≠Kim); skill match (java≠javascript); score band thresholds; timezone slot generation (IST in/out).

**API** — every mutating endpoint: missing required fields → 422; bad email/phone/date/salary → 422 not 500; duplicate create → 409 not 500; unbounded/negative `limit` clamped; status writes validated; `/outreach/send`, `/shortlist`, `/interviews` cannot bypass guards.

**Validation** — email/phone format; salary/experience/date ranges; cross-field (min≤max); upload size caps; file type/path-traversal on resumes/CSV.

**Integration** — sourcing→shortlist→gated contact (guard blocks outstation/paused/rejected); Apna unlock logs a credit event + reuses stored contact + honors daily budget; import auto-outreach requires approval; email/sheet idempotency (retry → one row).

**Database** — FK enforcement (insert against missing candidate/job rejected); cascade/orphan behaviour on delete; normalized-phone uniqueness; index presence; migration parity SQLite↔Postgres.

**Role & permission** — each role × each endpoint matrix; READ_ONLY cannot send WA/relink/set creds/spend credits; unauthenticated cannot hit `/webhook/whatsapp/test`, resumes, captured-calls, cron; session revoked on deactivate/reset.

**End-to-end workflow** — full candidate journey (source→contact→reply→propose→confirm→interview→outcome) with correct status at each step and no duplicate messages; STOP → global suppression; ACK-failure restart → no resend; inbound handler exception → message not lost, alert raised.

**Regression** — the three historical incidents: (a) paused-job bounce storm (queue + reroute both blocked), (b) Naukri/Apna credit burn (spend capped + audited + reused), (c) wrong-candidate WhatsApp attribution (dup-phone match resolves to correct record).

**Responsive UI** — mobile/tablet/desktop for dashboard, candidates, pipeline, whatsapp; overflow/table scroll; modal behaviour.

**Negative / edge** — bare-digit message doesn't book interview; "my son is 12" doesn't reject; salary "50" routed to review; JD >14KB doesn't 414; concurrent inbound doesn't lose history; timezone parse-failure never books now+2d.

---

## I. Acceptance Criteria (P0 & P1)

**P0**
- **CR-1/13/14:** `/webhook/whatsapp/test` returns 401 unauthenticated; every `/wa/*` mutating endpoint and `/wa/cloud-settings` return 403 for READ_ONLY; captured-calls never returns a Cookie header. Verified by role-matrix test.
- **CR-2:** `git log --all -- surat_candidates.csv app/static/resumes` shows the files removed from history; resumes reachable only via an authenticated route (anonymous GET → 401).
- **CR-3/API4.1:** No code path calls `send_outreach` outside the single gated entry; bulk import with `outreach=true` requires an explicit approval and blocks outstation/paused-job/rejected; integration test sends **0** messages for a 200-row outstation CSV without approval.
- **CR-4:** Every Apna unlock writes a `NaukriCreditEvent`(or equivalent) row; a second unlock of a stored contact is skipped; daily unlock count never exceeds the configured budget (test asserts counts).
- **CR-5/6:** No message is sent for a rejection (draft only); a message body of "I have 2 years experience" does **not** create/confirm an interview; `cron_schedule` respects a per-run cap and an eligibility guard.
- **CR-8:** Under two concurrent `/wa/poll` calls, each queue row is claimed once (no duplicate send); restarting mid-drain re-sends **0** already-delivered messages.
- **CR-9/18:** A REJECTED/INTERVIEW_CONFIRMED entry cannot move to an illegal status via webhook, re-score, or `POST /shortlist`; illegal transition → rejected with audit entry.
- **CR-10:** FK pragma on; inserting a shortlist/interview row with a non-existent candidate/job is rejected; 0 orphaned `shortlist_status_history` rows after a candidate delete.
- **CR-7:** Watchdog, digest, and interview-advance jobs are registered and run on schedule; a disconnected bridge produces an alert within the configured window (test forces DISCONNECTED and asserts alert).
- **CR-15:** `classify_location("Palanpur", job_city="Surat")` = outstation; outstation candidate is never auto-contacted (test).
- **CR-17:** Running `seed_real_data.py` against a non-empty prod-mode DB aborts without deleting.

**P1**
- **CR-16:** A slot shown to the candidate, the stored `scheduled_at`, and the calendar event all represent the same instant in IST (±0); a parse failure raises, never books now+2d.
- **Scheduler cap:** APScheduler outreach run never sends more than `max_outreach_per_run` (test with a large backlog).
- **Cross-job reply:** a "not interested" reply stops follow-ups for **all** of that candidate's open jobs; a globally-suppressed phone is never contacted again.
- **Phone dedupe:** importing the same phone via two sources creates **1** candidate; `uq_outreach_idempotency` exists on `outreach_log`.
- **Interview validation:** bad `scheduled_at` → 422; duplicate (candidate,job,round) → 409; NO_SHOW sets `InterviewStatus.NO_SHOW`; side effects fire only after commit.
- **Calendar:** a failed calendar write does not tell the candidate "confirmed" and raises an alert; a cancelled interview removes its calendar event; a SCREENING round never lands on the calendar.
- **Email idempotency:** a retried queue append results in exactly one PENDING row / one email.
- **Session revocation:** deactivating a user invalidates their existing session on the next request.
- **Login:** N failed attempts trigger lockout/backoff (test).
- **Data reconciliation:** interviews 13 & 15 completed/closed with reconciled pair status; live duplicate candidates merged; dashboards render all 24 statuses (0 invisible entries); score shown 0–100 on every page.

---

### Appendix — Confirmed live data facts (from read-only DB queries)
537 candidates (149 with no contact method; 65 with no shortlist entry); 489 shortlist rows across 10 statuses with **0** in SHORTLISTED/INTERVIEW_SCHEDULED/HIRED; 479/489 rows score 0 (avg 1.14); 2 duplicate-phone groups (630/631, 52/53); candidate 427 got 7 INITIAL_CONTACT sends; 6 orphaned status-history rows; 7 FAILED wa_queue rows never retried; 188 error_log rows (98 unresolved, 94 from `/wa/poll`); interviews 13 & 15 CONFIRMED but past-dated & unreconciled; no schema drift vs models; no synthetic data currently in the live DB.
