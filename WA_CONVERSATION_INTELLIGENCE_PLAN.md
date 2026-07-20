# WhatsApp Conversation-Intelligence Layer — Implementation Plan

**Status:** DRAFT — architecture for approval, no code yet
**Date:** 2026-07-18
**Scope:** Kairos WhatsApp agent (webhook → conversation_agent → wa_queue → Baileys bridge)
**Authors:** Business Systems Architecture / Conversational AI / Recruitment Ops / Backend / QA

---

## A. Executive Summary

The Kairos WhatsApp agent currently treats every inbound candidate message as an independent, immediately-answerable event, and has no concept of *who owns a conversation*. The only human-takeover mechanism is the `Conversation.needs_human` flag, which silences the AI only **after** an escalation has already fired — a recruiter who simply starts typing in the dashboard has no way to stop an AI reply already in flight through `wa_queue`.

This plan adds a **conversation-intelligence layer** between the webhook and the send queue, built on three principles:

1. **Ownership is a database fact, not a prompt instruction.** A five-mode state machine (`AI_OWNED / HUMAN_OWNED / SHARED_ASSIST / ESCALATED / CLOSED`) lives on the `conversation` row, is changed only by deterministic backend rules, and is enforced by an **atomic pre-send gate** at the exact moment the bridge claims a message. The AI model can request actions; it can never bypass the gate.
2. **Batching and classification before generation.** Inbound messages enter a 20–45 s aggregation buffer, are classified (deterministic sensitive-topic lexicon first, AI classifier second — AI may only *raise* risk, never lower it), and only then is a single contextual reply generated — or routed to a recruiter as a suggested draft.
3. **Every decision is auditable.** A `conversation_event` ledger records every ownership change, cancellation, hold, classification, and send decision with actor, reason, and timestamp, feeding a business-intelligence dashboard that measures automation quality and risk.

**What this fixes, concretely:**

| Problem today | Mechanism that fixes it |
|---|---|
| AI and recruiter reply simultaneously | Atomic pre-send gate + optimistic `version` on conversation |
| AI keeps replying after manual takeover | Manual send → `HUMAN_OWNED` + `auto_reply_enabled=false` (rule 1) |
| Queued AI messages sent after human activity | Manual send cancels all `PENDING` AI-origin `wa_queue` rows in one atomic UPDATE |
| Per-message processing / duplicate replies | Aggregation buffer with debounced processing job |
| Asks for known info / repeats clarifications | Context-assembly checks profile + `collected` + `clarification_log` before any question |
| Answers salary disputes, termination, legal | Deterministic sensitive lexicon → `SHARED_ASSIST`/`ESCALATED`, draft-only, never auto-send |
| General queries force-linked to jobs | Job-association evidence rule (extends existing `job_confirmed` signal) |
| No audit trail | `conversation_event` ledger + BI dashboard |

**Delivery is phased:** Phase 1 (safety: ownership, cancellation, pre-send gate) ships first and alone eliminates the interruption problem; Phases 2–4 add aggregation/classification, context intelligence, and BI.

---

## B. Root-Cause Analysis

Mapped against the current code:

| # | Symptom | Root cause in code |
|---|---|---|
| 1 | AI and recruiter reply at the same time | `POST /wa/dashboard/send` (`wa_bridge.py:1046`) and the AI path (`webhook.py:_handle_inbound` → `send_whatsapp`) both write to `wa_queue` with **no shared ownership check**. Neither knows the other exists. |
| 2 | AI continues after manual takeover | The only silencer is `needs_human` + `status=="NEEDS_HUMAN"` (`webhook.py:1006-1010`), set by the **AI's own escalation** — a recruiter's manual message sets no flag at all. Follow-up cron (`scheduler.py:95-114`) and interview cron also keep messaging. |
| 3 | Queued AI messages sent after human activity | `wa_queue` just-in-time validation (`wa_queue_validator.py`, checked at `wa_bridge.py:126-143`) only checks job status and terminal candidate status — it has **no conversation-ownership dimension**. A PENDING AI reply survives a recruiter takeover and is sent up to 3 s later by the bridge poll. |
| 4 | Messages processed individually | `webhook.py:1172` schedules `_handle_inbound()` per message via `BackgroundTasks` — no debounce, no buffer. Three rapid candidate messages → three parallel `converse()` calls → three replies. |
| 5 | Asks for known information | `converse()` receives `collected` + `candidate`, but nothing **structurally prevents** a question about a field that is already populated — it is prompt-level guidance only. |
| 6 | Repeats clarification questions | No record of *which* clarifications were asked; `history` is a capped 20-turn JSON blob the model may or may not attend to. |
| 7 | Responds on sensitive topics | Intent set (`SALARY_QUERY`, etc.) has **no risk dimension**; a salary *dispute* ("aapne salary kaat li") classifies as `SALARY_QUERY` and gets an auto-reply quoting the job's salary band. |
| 8 | General queries linked to jobs | `Conversation` requires a `job_id` (`conversation.py:19`, non-nullable). Unknown context defaults to the latest shortlist link; the "General Inquiry" bucket (job 8) is itself a fake job. `job_confirmed` (webhook.py:829) softens the *prompt* but the *data model* still hard-links. |
| 9 | Unclear ownership | No `owner` field exists anywhere. `needs_human` is a one-way, one-bit signal with no actor, no reason, no way back. |
| 10 | No AI-action audit | `WatchdogLog(check_name="wa_inbound")` traces plumbing, and `ShortlistEntry._change_actor/_change_reason` audits status — but **no ledger of conversation decisions** (why AI replied / didn't / was cancelled / who took over when). |

**Architectural root cause:** the system has a *message pipeline* but no *conversation entity with authority*. All ten symptoms are downstream of that gap.

---

## C. Conversation Ownership State Machine

### C.1 Modes

Stored as `conversation.owner_mode` (enum, NOT NULL, default `AI_OWNED`).

| Mode | Meaning | AI may auto-send? | AI may draft? | Follow-up crons? |
|---|---|---|---|---|
| `AI_OWNED` | AI handles the thread end-to-end | ✅ (gate permitting) | ✅ | ✅ |
| `HUMAN_OWNED` | Recruiter has taken over | ❌ never | ✅ silent drafts only | ❌ paused |
| `SHARED_ASSIST` | Human decides, AI proposes | ❌ never | ✅ suggested replies surfaced in UI | ❌ paused |
| `ESCALATED` | HR/owner attention required (sensitive/legal) | ❌ never | ✅ draft flagged HIGH/CRITICAL | ❌ paused |
| `CLOSED` | Thread ended (hired/rejected/withdrawn/stale) | ❌ | ❌ | ❌ |

Two **transient overlays** exist alongside the mode (they do not change it):

- `ai_hold_until` (timestamp) — soft hold while a recruiter has the thread open (rule 2).
- `typing_hold_until` (timestamp) — hard hold while a recruiter is typing (rule 3).

### C.2 Transitions (deterministic — backend only; the AI model can *request* but never *execute* these)

| From | Event | To | Actor recorded |
|---|---|---|---|
| `AI_OWNED` | Recruiter sends manual message | `HUMAN_OWNED` | recruiter id, reason=`manual_send` |
| `AI_OWNED` | Classifier: MEDIUM_RISK topic | `SHARED_ASSIST` | system, reason=`risk:<topic>` |
| `AI_OWNED` | Classifier: HIGH_RISK / CRITICAL topic | `ESCALATED` | system, reason=`risk:<topic>` |
| `AI_OWNED` | AI requests `TRANSFER_TO_HUMAN` (needs_human) | `SHARED_ASSIST` | ai, reason=model's stated reason |
| `AI_OWNED` | Recruiter clicks "Take over" | `HUMAN_OWNED` | recruiter id, reason=`ui_takeover` |
| `HUMAN_OWNED` | Recruiter clicks "Hand back to AI" | `AI_OWNED` | recruiter id, reason=`ui_handback` |
| `HUMAN_OWNED` | Auto-handback conditions met (§F.2) | `AI_OWNED` | system, reason=`auto_handback` |
| `SHARED_ASSIST` | Recruiter approves/edits/sends a draft | `HUMAN_OWNED` | recruiter id |
| `SHARED_ASSIST` | Recruiter clicks "Resume AI" (topic resolved) | `AI_OWNED` | recruiter id |
| `SHARED_ASSIST` | Classifier: risk rises to HIGH/CRITICAL | `ESCALATED` | system |
| `ESCALATED` | HR/owner resolves + explicitly resumes | `AI_OWNED` or `HUMAN_OWNED` | resolver id — **never automatic** |
| any | Candidate terminal (hired/rejected/withdrawn) or recruiter closes | `CLOSED` | system/recruiter |
| `CLOSED` | Candidate sends new message | `AI_OWNED` *only if* prior close reason is benign AND new message is LOW_RISK; else `SHARED_ASSIST` | system, reason=`reopen` |

**Invariants (enforced in one place — a `transition()` function that is the sole writer of `owner_mode`):**

1. Every transition bumps `conversation.version` and appends a `conversation_event` row — same transaction.
2. `ESCALATED` can never be exited by the system alone; a human resolution event is required.
3. No transition may skip the audit write (the event insert and mode update are one atomic statement pair).
4. Illegal transitions raise and are logged — never silently coerced.

### C.3 Diagram

```
            candidate msg (LOW_RISK)                    recruiter manual send / takeover
   ┌─────────────────────────────────────┐   ┌──────────────────────────────────────────┐
   │                                     ▼   ▼                                          │
   │   ┌──────────┐  risk=MED   ┌───────────────┐  recruiter sends/approves  ┌──────────┴──┐
   │   │ AI_OWNED │────────────▶│ SHARED_ASSIST │───────────────────────────▶│ HUMAN_OWNED │
   │   └────┬─────┘             └──────┬────────┘◀──── "needs review" ───────└──────┬──────┘
   │        │ risk=HIGH/CRIT           │ risk↑                 auto/manual handback │
   │        ▼                          ▼                       (safe conditions §F.2)│
   │   ┌───────────┐  human resolves + resumes                                      │
   │   │ ESCALATED │──────────────────────────────────────────────────────────────▶ │
   │   └───────────┘                                                                │
   │        terminal status / manual close (from ANY mode)                          │
   └──────────────────────────────▶ ┌────────┐ ◀───────────────────────────────────┘
                 reopen on new msg  │ CLOSED │
                 (benign+LOW only)  └────────┘
```

---

## D. Risk-Classification Matrix

### D.1 Levels and permitted actions

| Level | Definition | Permitted system actions | Target mode |
|---|---|---|---|
| `LOW_RISK` | Routine screening: interest, availability, directions, interview logistics, resume receipt | `SEND`, `WAIT_FOR_MORE_MESSAGES`, `ASK_CLARIFICATION` | stay `AI_OWNED` |
| `MEDIUM_RISK` | Negotiation-adjacent or judgment calls: expected-CTC pushback, notice-period buyout question, reschedule of confirmed interview, mild dissatisfaction | `SUGGEST_TO_RECRUITER`, `NO_REPLY` (with notify) | `SHARED_ASSIST` |
| `HIGH_RISK` | Disputes and commitments: salary deduction/dispute, termination, resignation, penalty/bond, offer changes, policy exceptions, formal complaint | `SUGGEST_TO_RECRUITER` + `ESCALATE_TO_HR` | `ESCALATED` |
| `CRITICAL` | Legal threats, harassment allegations, threats of self-harm, media/labour-court mentions, anything naming a lawyer | `ESCALATE_TO_HR` + `NO_REPLY` (no AI draft sent; internal summary only) + immediate owner notification | `ESCALATED` |

### D.2 Topic → risk mapping (deterministic floor)

The sensitive topics from the business requirements map as:

| Topic | Floor risk | Notes |
|---|---|---|
| Salary question (band, "kitni salary hai?") pre-offer | LOW | already handled; AI may quote configured band only |
| Compensation negotiation / counter-offer | MEDIUM | draft-only |
| Salary dispute / deduction ("salary kaat li", "paisa nahi mila", FnF) | HIGH | |
| Notice period *stated as fact* by candidate | LOW (it's slot-filling) | |
| Notice period *dispute/buyout/early-release request* | MEDIUM→HIGH | |
| Resignation (candidate resigning from a role we placed) | HIGH | |
| Termination (any direction) | HIGH | |
| Penalty / bond / recovery | HIGH | |
| Offer changes after offer sent | HIGH | |
| Policy exceptions ("can I skip…", "can you make an exception") | MEDIUM | |
| Complaints about company/recruiter/process | HIGH | |
| Legal matters, labour court, lawyer, harassment | CRITICAL | |

### D.3 Two-tier classification — who decides what

- **Tier 1 — deterministic lexicon (backend, cannot be overridden):** bilingual keyword/regex sets (English + Hindi/Hinglish/Devanagari: *"salary kata", "paise nahi mile", "notice period buyout", "court", "vakil", "FnF", "band bond", "complaint", "shikayat", "istifa", "nikal diya"*…). A Tier-1 hit sets the **risk floor**. Lexicon lives in a versioned config table so ops can extend it without deploys.
- **Tier 2 — AI classifier (structured output):** classifies `intent, topic, sentiment, urgency, confidence` and proposes a risk level. **Rule: `final_risk = max(tier1_floor, ai_risk)`** — the model may raise risk, never lower it below the deterministic floor.
- **Confidence rule:** AI classification with `confidence < 0.7` on a non-LOW proposal → treat as one level higher and route `SUGGEST_TO_RECRUITER`. Classifier unavailable (llm_provider == "none") → Tier 1 only; anything Tier 1 doesn't clear as LOW routes to `SHARED_ASSIST`.

### D.4 Classification output schema (per aggregated bundle)

```
{intent, topic, risk_level, sentiment, urgency, confidence,
 required_action ∈ {SEND, WAIT_FOR_MORE_MESSAGES, ASK_CLARIFICATION,
                    SUGGEST_TO_RECRUITER, ESCALATE_TO_HR, NO_REPLY},
 evidence: [phrases that triggered]}
```

Persisted per bundle in `message_classification` (§I) — this is what the BI dashboard aggregates.

---

## E. Message-Processing Workflow

Replaces the current "one webhook → one `converse()` → one send" with a staged pipeline:

```
Inbound (webhook / /wa/inbound)
  1. Idempotency (WaInbound.message_id — unchanged)
  2. Identify candidate + conversation (or front-desk path)
  3. APPEND to inbound_buffer  ─┐  process_after = now + AGG_WINDOW (default 30 s,
  4. Return 200                 │  config 20–45 s; each new msg pushes it out,
                                │  capped at max 90 s from first message)
  ══ debounce tick fires ═══════╛  (§E.2)
  5. CLAIM the bundle atomically (UPDATE … WHERE state='OPEN' AND process_after<=now)
     → duplicate ticks find nothing to claim → duplicate jobs self-cancel
  6. Combine messages → one bundle text (ordered, timestamped)
  7. TIER-1 lexicon scan → risk floor
  8. TIER-2 AI classification → final_risk, intent, required_action
  9. OWNERSHIP CHECK: mode ≠ AI_OWNED, or hold/typing active?
       → store classification, NO generation, notify owner if risk ≥ MEDIUM, stop.
 10. Risk routing:
       LOW      → continue to generation
       MEDIUM   → transition SHARED_ASSIST, generate DRAFT, notify recruiter, stop
       HIGH     → transition ESCALATED, generate DRAFT, notify HR/owner, stop
       CRITICAL → transition ESCALATED, NO draft, internal summary, page owner, stop
 11. CONTEXT ASSEMBLY (§G): profile + job + collected + clarification_log + history
 12. converse() generates ONE reply for the whole bundle
 13. ANTI-REPEAT GATE (deterministic): if reply asks for a field already known or a
     clarification already asked twice → strip/regenerate once → else SUGGEST_TO_RECRUITER
 14. Queue to wa_queue with origin='AI', conversation_id, conversation_version snapshot
 15. ATOMIC PRE-SEND GATE at bridge claim time (§H) — last line of defence
 16. Bridge sends; ack/receipts unchanged
```

### E.2 Debounce mechanics (works on both runtimes)

- **Local (APScheduler alive):** a lightweight 10 s job scans `inbound_buffer WHERE state='OPEN' AND process_after <= now` under the existing `run_lock` pattern.
- **Vercel/serverless (no APScheduler):** piggyback the tick on `GET /wa/poll` — the bridge already calls it every 3 s, giving a free, reliable heartbeat; plus the existing `/cron/*` minute-tick as backstop.
- Duplicate-job cancellation is **structural**: processing requires winning the atomic claim UPDATE; losers exit silently. No cross-process coordination needed beyond the DB row.

### E.3 `WAIT_FOR_MORE_MESSAGES` semantics

If the classifier judges the bundle *incomplete* (e.g., "Sir mera ek sawal…" then silence), it may return `WAIT_FOR_MORE_MESSAGES` **once**: the bundle re-opens with `process_after = now + AGG_WINDOW`, flagged `waited=true`. A second expiry forces processing regardless — candidates must never be ignored indefinitely.

---

## F. Automatic Takeover and Handback Rules

### F.1 Takeover (deterministic, in `wa_manual_send` and new endpoints)

**Rule 1 — recruiter sends a manual message** (`POST /wa/dashboard/send`):
Atomically, in one transaction:
1. `owner_mode → HUMAN_OWNED`; `auto_reply_enabled = false`; `version += 1`.
2. Record `human_takeover_at`, `taken_over_by` (from RBAC session), `takeover_reason='manual_send'`.
3. Cancel queued AI output: `UPDATE wa_queue SET status='CANCELLED', cancel_reason='human_takeover' WHERE conversation_id=? AND origin='AI' AND status='PENDING'`.
4. Void open `inbound_buffer` bundles' *generation* (classification still runs for the record; no reply generated).
5. Pause follow-ups/retries: follow-up + interview crons gain a mandatory join on `owner_mode='AI_OWNED' AND auto_reply_enabled` (see §H).
6. Append `conversation_event(HUMAN_TAKEOVER, actor, reason)`.

**Rule 2 — recruiter opens a conversation** (detail fetch in whatsapp.html):
`ai_hold_until = now + HOLD_OPEN_SECONDS` (default 120 s, refreshed on refetch). **Mode does not change.** Expiry needs no job — the pre-send gate simply compares against `now`.

**Rule 3 — recruiter is typing:** UI sends `POST /wa/dashboard/typing {conversation_id}` heartbeat every 5 s while the compose box has focused keystrokes → `typing_hold_until = now + TYPING_HOLD_SECONDS` (default 20 s). Blocks both *generation start* (step 9) and *send* (gate). No WebSocket needed — fits the existing polling UI.

### F.2 Automatic handback (`HUMAN_OWNED → AI_OWNED`) — ALL must hold

Evaluated by a periodic sweep and on new candidate messages:

1. `now - last_human_activity_at > HANDBACK_IDLE_HOURS` (default 4 working hours; configurable).
2. `typing_hold_until < now` and `ai_hold_until < now`.
3. No unsent recruiter draft, no open task/interview action pending on this candidate.
4. Last classification for the thread is `LOW_RISK` **and** the takeover reason was not risk-driven.
5. Mode is not `ESCALATED` (escalations never auto-handback — invariant C.2.2).
6. A **new candidate message** classified LOW_RISK has arrived since takeover (AI resumes to answer something; it never resumes into silence and never "resumes" by sending a follow-up as its first act).

On handback: `conversation_event(AUTO_HANDBACK, actor='system', conditions_snapshot)`, notify the recruiter who owned it. Recruiters can pin **"Keep human"** on a thread to veto auto-handback entirely.

Manual controls always available: **Take over**, **Hand back to AI**, **Resume AI** (from SHARED_ASSIST), **Close** — each an explicit endpoint writing an audit event.

---

## G. Context-Engineering Structure

`converse()` today receives loose kwargs; it will receive a structured **ConversationContext** assembled by one function (single source of truth, unit-testable without the model):

```
ConversationContext
├── identity:   name (+ name_trusted from name_source), phone, language pref
├── profile:    KNOWN_FACTS — every populated candidate field, each tagged
│               (value, source: PROFILE|COLLECTED|RESUME, confidence, updated_at)
├── job:        only if association evidence exists (§G.2): title, salary band,
│               location, shift; else explicit "NO CONFIRMED JOB CONTEXT"
├── conversation: last N turns; mode; days_since_last_contact
├── asked_log:  clarifications already asked (field, times_asked, answered?)
├── DO_NOT_ASK: computed = fields already in KNOWN_FACTS
│               ∪ clarifications asked ≥2× unanswered
├── boundaries: risk topics detected; forbidden actions for current mode/risk
└── task:       required_action from classifier + aggregated bundle text
```

**G.1 Anti-repeat is enforced twice:** (a) prompt-level — `DO_NOT_ASK` list injected with the instruction to confirm rather than re-ask ("Aapka notice period 30 din hai, sahi hai?" is allowed; "Notice period kitna hai?" is not); (b) **deterministic post-generation gate** — a field-mention detector over the draft reply; a hit on a DO_NOT_ASK field triggers one regeneration with explicit feedback, then falls back to `SUGGEST_TO_RECRUITER`. We do not rely on the prompt alone.

**G.2 Job-association evidence rule (fixes root cause 8).** `conversation.job_id` becomes **nullable**; a new `job_association_source` enum records *why* a job is linked:

| Evidence | `job_association_source` |
|---|---|
| Candidate applied (ShortlistEntry `relationship_type=APPLIED`) | `APPLICATION` |
| Candidate selected/advanced by recruiter | `SELECTION` |
| Recruiter explicitly assigned in UI | `RECRUITER_ASSIGNED` |
| Candidate's own message names the role | `CANDIDATE_STATED` |
| Verified workflow rule (e.g. outreach for job X started this thread) | `WORKFLOW` |

No evidence → `job_id = NULL`, agent operates in general mode (may present `other_active_jobs`, never asserts a role). This **replaces** the "job 8 = General Inquiry" fake-job hack; a migration moves job-8 conversations to `job_id NULL, source NULL`. The existing `job_confirmed` prompt flag remains but becomes derived: `job_confirmed = (job_association_source IN (APPLICATION, SELECTION, RECRUITER_ASSIGNED, CANDIDATE_STATED))`.

---

## H. Business-Policy Validation Layer

A single deterministic module — `conversation_policy.py` — consulted at **three checkpoints**. The AI model never sees or touches it.

**Checkpoint 1 — before generation** (pipeline step 9): mode is AI_OWNED, auto-reply enabled, no holds, risk routing done. Cheap; avoids wasted tokens.

**Checkpoint 2 — before queueing** (inside `send_whatsapp` for `origin='AI'`): re-check + snapshot `conversation_version` onto the queue row.

**Checkpoint 3 — atomic pre-send gate at bridge claim** (extends the existing just-in-time pattern at `wa_bridge.py:126-143`). The claim becomes one conditional UPDATE so validation and claiming are indivisible:

```sql
UPDATE wa_queue SET status='CLAIMED', claimed_at=now()
WHERE id = :id AND status = 'PENDING'
  AND (origin != 'AI' OR EXISTS (
    SELECT 1 FROM conversation c WHERE c.id = wa_queue.conversation_id
      AND c.owner_mode = 'AI_OWNED'
      AND c.auto_reply_enabled = true
      AND c.human_takeover_at IS NULL_OR_BEFORE_reset
      AND c.typing_hold_until < now() AND c.ai_hold_until < now()
      AND c.version = wa_queue.conversation_version      -- staleness check
      AND NOT EXISTS (pending human draft for c.id)
      AND wa_queue.requires_approval = false))
```

Zero rows updated → not sent; a sweep marks such rows `CANCELLED / stale_pre_send_gate` with the failed condition recorded. This satisfies requirement 9's atomic checklist: owner is AI ✓ auto-reply on ✓ no takeover ✓ not typing ✓ no pending draft ✓ not cancelled ✓ version unchanged ✓ no approval required ✓.

**Layer separation (explicit):**

| Layer | Owns | Examples |
|---|---|---|
| **Deterministic backend** | Ownership transitions, holds, cancellation, aggregation claims, pre-send gate, anti-repeat gate, Tier-1 lexicon, job-evidence rule | Cannot be overridden by model output, prompts, or UI race |
| **AI classification** | intent/topic/sentiment/urgency/confidence; risk *proposals* (raise-only); reply and draft text | Advisory — consumed by policy, never executes |
| **Business policy (config)** | Risk→action matrix, thresholds (AGG_WINDOW, HOLD, HANDBACK_IDLE), lexicon content, notification routing, per-topic owner | Editable by owner in UI, versioned, no deploy |
| **UI controls** | Take over / hand back / resume / close, draft approve-edit-send, typing heartbeat | Issues events; never mutates mode directly |
| **Reporting** | Read-only over `conversation_event` + `message_classification` | No side effects |

Existing validations (closed/paused job, terminal candidate — `wa_queue_validator.py`) remain and compose with the new gate. Follow-up/interview crons (`scheduler.py`) add the ownership join from F.1.5 so scheduled sends obey the same law.

---

## I. Database Changes

**`conversation` — new columns** (SQLite + Postgres migrations, following the `database.py` ensure-column pattern):

```
owner_mode           VARCHAR(16) NOT NULL DEFAULT 'AI_OWNED'
auto_reply_enabled   BOOLEAN NOT NULL DEFAULT true
version              INTEGER NOT NULL DEFAULT 0        -- optimistic lock
risk_level           VARCHAR(12) DEFAULT 'LOW_RISK'    -- current thread risk
human_takeover_at    TIMESTAMP NULL
taken_over_by        VARCHAR(64) NULL                  -- RBAC username
takeover_reason      TEXT NULL
last_human_activity_at TIMESTAMP NULL
ai_hold_until        TIMESTAMP NULL
typing_hold_until    TIMESTAMP NULL
keep_human           BOOLEAN NOT NULL DEFAULT false    -- auto-handback veto
escalated_at / escalated_reason / resolved_at / resolved_by
closed_at / close_reason
job_id               → NULLABLE (migration; job-8 rows → NULL)
job_association_source VARCHAR(24) NULL                -- §G.2 enum
```

**New tables:**

- **`conversation_event`** (append-only audit ledger): `id, conversation_id, event_type (TAKEOVER|HANDBACK|MODE_CHANGE|HOLD_SET|AI_REPLY_SENT|AI_REPLY_CANCELLED|DRAFT_CREATED|DRAFT_APPROVED|DRAFT_EDITED|ESCALATED|RESOLVED|CLASSIFIED|GATE_BLOCKED|...), actor_type (AI|RECRUITER|SYSTEM|CANDIDATE), actor_id, from_mode, to_mode, reason, payload JSON, created_at`. Indexed on `(conversation_id, created_at)` and `(event_type, created_at)`.
- **`inbound_buffer`**: `id, conversation_id, candidate_id, phone, state (OPEN|CLAIMED|PROCESSED|VOIDED), messages JSON [{message_id,text,ts}], first_message_at, process_after, waited BOOLEAN, claimed_at, processed_at`. Partial index on `(state, process_after)`.
- **`message_classification`**: `id, conversation_id, buffer_id, intent, topic, risk_level, tier1_floor, sentiment, urgency, confidence, required_action, evidence JSON, model, created_at`.
- **`clarification_log`**: `id, conversation_id, field_key, question_text, asked_at, answered_at NULL, answer_value NULL, times_asked`. Unique `(conversation_id, field_key)` with counter increments.
- **`suggested_reply`**: `id, conversation_id, buffer_id, draft_text, risk_level, status (PENDING|APPROVED|EDITED|DISMISSED|EXPIRED), created_by='AI', reviewed_by, reviewed_at, final_text, sent_queue_id NULL`.

**`wa_queue` — new columns:** `conversation_id FK NULL, conversation_version INTEGER NULL, origin VARCHAR(8) NOT NULL DEFAULT 'HUMAN' (AI|HUMAN|SYSTEM), requires_approval BOOLEAN DEFAULT false, claimed_at TIMESTAMP NULL`. (`SYSTEM` = cron follow-ups; they pass the same gate as AI.) Backfill: existing rows `origin='SYSTEM'`, nullable columns pass the gate via the `origin != 'AI'` branch — deploy-safe.

**Config table `policy_setting`:** key/value+version for AGG_WINDOW_SECONDS, HOLD_OPEN_SECONDS, TYPING_HOLD_SECONDS, HANDBACK_IDLE_HOURS, lexicon terms, risk→action overrides, notification routing.

---

## J. Queue and Race-Condition Prevention

The five races and their closures:

| # | Race | Closure |
|---|---|---|
| 1 | Recruiter sends while AI reply is PENDING in queue | Takeover transaction cancels PENDING AI rows (F.1.3); anything it misses dies at the pre-send gate (H-3) because `owner_mode` no longer matches |
| 2 | AI generation in flight (30–90 s of LLM latency) when recruiter takes over | Generation completes but queueing hits Checkpoint 2 with a **changed `version`** → discarded, event `AI_REPLY_CANCELLED/stale_version`. The version snapshot is taken *before* generation starts |
| 3 | Two debounce ticks claim the same bundle (APScheduler + poll piggyback) | Atomic claim UPDATE on `inbound_buffer` — one winner, losers no-op (E.2) |
| 4 | Two processes transition the same conversation | All mode writes via `UPDATE … SET version=version+1 WHERE id=? AND version=?`; zero-row result → reload and re-evaluate. Works identically on SQLite (WAL, 30 s busy_timeout) and Postgres — no `SELECT FOR UPDATE` dependency |
| 5 | Bridge already claimed the message (post-gate) when recruiter takes over | ~≤3 s + send-gap window; genuinely unrecallable once handed to Baileys. Mitigate: order takeover UI action → cancel → *then* enable compose (natural sequencing); measure as `crossed_messages` metric (§L). This is the honest residual risk and it is seconds wide, not minutes |

Additional guards: `wa_queue` claim-expiry/dead-letter (3 min, `wa_bridge.py:106-117`) unchanged; run_lock decorator on the buffer sweep; idempotent takeover (re-taking an owned thread is a no-op event, not an error); all timestamps UTC from DB `now()` — never client clocks (the typing heartbeat sends no timestamps, the server stamps).

---

## K. UI and Recruiter Controls (whatsapp.html + endpoints)

**Per-thread header:** mode badge (🤖 AI / 👤 HUMAN / 🤝 ASSIST / 🚨 ESCALATED / ✔ CLOSED) with owner name + takeover time; risk chip when ≥ MEDIUM.

**Controls:** `Take over` · `Hand back to AI` · `Resume AI` (assist mode) · `Keep human` pin · `Close conversation` — each a small POST endpoint that calls `transition()`.

**Draft panel (SHARED_ASSIST/ESCALATED):** suggested reply with classification evidence ("flagged: salary deduction — 'salary kaat li'"), buttons **Approve & send / Edit & send / Dismiss / Escalate**. Approve/edit routes through the manual-send path → thread becomes HUMAN_OWNED.

**Live-state plumbing (polling, no WebSocket):** opening a thread refreshes `ai_hold_until` (rule 2); compose-box keystrokes drive the 5 s typing heartbeat (rule 3); a "⏳ AI reply pending — Cancel" indicator appears when a PENDING AI row exists for the thread; the inbox list shows mode badges and a "needs review" filter (drafts waiting, escalations open).

**Notifications:** MEDIUM → assigned recruiter (dashboard badge + optional digest); HIGH → recruiter + owner; CRITICAL → owner immediately (existing digest/notification channel). Routing table lives in `policy_setting`.

**RBAC:** takeover/handback = any `_WA_SENDER_ROLES`; resolving ESCALATED = owner/HR roles; policy editing = OWNER.

---

## L. Business-Intelligence Dashboard and Metrics

All computed read-only from `conversation_event` + `message_classification` + `wa_queue`:

**Automation quality:** automation rate (% threads fully AI-handled); first-response time AI vs human; aggregation efficiency (msgs per bundle; % single-reply-for-multi-message); repeat-question rate (anti-repeat gate trips / AI replies — should trend → 0); handback success (% auto-handbacks not re-taken within 24 h).

**Risk & safety:** sensitive-topic catch rate (Tier-1 vs Tier-2 vs missed — missed measured by recruiter takeovers on threads classified LOW, the key leading indicator); escalation volume by topic; escalation response SLA (ESCALATED → first human action); CRITICAL count + time-to-owner-ack.

**Operational integrity:** gate blocks by reason (stale version / takeover / typing / approval) — each block is a prevented incident; cancelled-AI-message count; crossed-messages count (§J-5, target ~0); takeover rate by recruiter/job/topic (which topics the AI loses — feeds lexicon and prompt tuning).

**Business outcomes:** conversion by ownership path (AI-only vs assisted vs human threads → interview/hire); candidate wait time in SHARED_ASSIST (drafts aging unreviewed = candidates being ignored — surfaced as an alert, not just a chart).

Surfaced as a "Conversation Intelligence" section on the existing dashboard + a daily line in the digest ("3 escalations open, 1 draft > 4 h old, 0 crossed messages").

---

## M. Edge Cases

1. **Bridge already holds the message at takeover** — residual ≤ 3 s window; measured, not hidden (§J-5).
2. **Multiple recruiters on one thread** — first typer/sender becomes owner; second sees "owned by Kirti since 14:02"; takeover of an owned thread requires explicit confirm and is audited.
3. **Candidate messages during HUMAN_OWNED** — buffered + classified (audit + risk alerts still fire), never AI-answered; unanswered > SLA → reminder to owner.
4. **Recruiter opens thread and walks away** — `ai_hold_until` lapses (no job needed); AI resumes only within AI_OWNED rules.
5. **WhatsApp offline backlog** — on reconnect, PENDING AI rows re-face the gate with *current* state; anything stale dies there. Also: AI rows older than MAX_AI_MSG_AGE (default 2 h) auto-cancel as `stale_backlog` — a 2-hour-late AI answer is worse than none.
6. **One phone, multiple jobs/conversations** — ownership is per-conversation; UI shows all threads for the phone; new general inbound with no evidence → `job_id NULL` thread, no force-link.
7. **Unknown sender (front-desk path)** — front-desk gets a lightweight ownership check too (`front_desk_enabled` + Tier-1 scan); CRITICAL from an unknown number still escalates.
8. **Reopen after CLOSED** — benign close + LOW_RISK new message → AI_OWNED; close reason REJECTED/dispute → SHARED_ASSIST (a rejected candidate asking "why" is sensitive by construction).
9. **Serverless vs local runtime divergence** — both debounce paths (APScheduler and poll-piggyback) always installed; claim atomicity dedupes if both fire.
10. **Classifier/LLM outage** — fail-safe posture: Tier-1 only; unlexiconed non-trivial messages → SHARED_ASSIST draft-less notification. AI outage degrades to "recruiter notified", never to "unfiltered auto-reply".
11. **Aggregation starvation** (candidate sends every 25 s forever) — 90 s hard cap from first message forces processing.
12. **Recruiter edits a HIGH-risk draft to something worse** — human-sent content is human responsibility; logged `DRAFT_EDITED` with diff for audit.
13. **Legacy rows** — conversations get `AI_OWNED` + version 0 via backfill *except* `status='NEEDS_HUMAN'` rows → `SHARED_ASSIST` (preserve current escalations); legacy `wa_queue` rows pass the gate via the non-AI branch.
14. **Typing heartbeat lost (tab crash)** — hold self-expires in 20 s; worst case one AI reply delayed, never a stuck thread.

---

## N. Testing Plan

**Unit — state machine:** every legal transition writes event + bumps version; every illegal transition raises; ESCALATED cannot auto-exit; CLOSED-reopen matrix (benign×risk).

**Unit — policy gate:** all 8 pre-send conditions individually violated → block with correct reason; all satisfied → pass; legacy/null rows pass via non-AI branch.

**Unit — Tier-1 lexicon:** fixture corpus of real-pattern phrases in English, Hinglish, Devanagari per topic ("salary katti hai", "FnF nahi mila", "court jaunga", "istifa de diya") + benign near-misses ("salary kitni milegi?" = LOW) — precision *and* recall assertions.

**Unit — anti-repeat gate:** drafts asking known fields blocked; confirmation phrasing allowed; regenerate-once-then-suggest fallback path.

**Race/concurrency (asyncio tests, both SQLite and Postgres):**
- Manual send concurrent with pending AI queue row → row CANCELLED, never sent.
- Takeover *during* simulated LLM latency → stale-version discard at Checkpoint 2.
- Two simultaneous buffer claims → exactly one processes.
- Two simultaneous takeovers → one owner, one no-op, two audit events max.
- Typing heartbeat expiry mid-generation → gate blocks at send.

**Aggregation:** 3 messages in 15 s → 1 bundle → 1 reply; message #4 during processing → new bundle; 90 s cap; WAIT_FOR_MORE re-open fires at most once.

**Integration (mock bridge, pattern of `tests/test_wa_resend_fixes.py`):** end-to-end inbound→buffer→classify→generate→queue→poll-gate→ack; sensitive inbound → draft created, nothing queued to candidate, notification recorded; general inbound with no evidence → `job_id NULL`; follow-up cron on HUMAN_OWNED thread sends nothing.

**Migration tests:** column backfills on both engines; job-8 conversations → NULL; NEEDS_HUMAN → SHARED_ASSIST; legacy wa_queue rows still deliverable.

**Regression:** entire existing suite green; existing JIT validation (closed job / rejected candidate) still cancels independently of ownership.

**Manual UAT script (with Kirti):** live takeover during an AI conversation; typing-hold observation; draft approve flow on a scripted "salary kaat li" message; auto-handback after idle window; dashboard numbers reconcile with the event ledger.

---

## O. Acceptance Criteria

Each maps to an automated test (T) and/or a measurable dashboard signal (D):

1. **AI never sends during HUMAN_OWNED** — gate blocks 100% of AI-origin sends when mode ≠ AI_OWNED (T: race suite; D: gate-blocks metric, `crossed_messages ≈ 0`).
2. **Manual recruiter message auto-cancels pending AI replies** — takeover transaction cancels all PENDING AI rows atomically (T; D: cancellation events per takeover ≥ pending count).
3. **Consecutive candidate messages get one contextual response** — N messages within window → exactly 1 reply referencing the full bundle (T; D: msgs-per-bundle > 1 on rapid senders, duplicate-reply rate 0).
4. **Sensitive topics never auto-sent** — Tier-1 hit ⇒ no wa_queue row with origin=AI reaches SENT; draft + notification instead (T: lexicon corpus e2e; D: sensitive auto-send count = 0, hard alert if ever > 0).
5. **Known candidate information is not re-requested** — anti-repeat gate blocks profile-known fields (T; D: repeat-question rate trending to ~0).
6. **General queries not force-linked to jobs** — no evidence ⇒ `job_id NULL`; every non-null link carries a `job_association_source` (T + migration test; D: % conversations with evidence-backed links = 100).
7. **Every ownership change and AI action auditable** — invariant: no mode change or AI send/cancel without a same-transaction `conversation_event` row (T: transactional assertion; D: ledger completeness check in watchdog).
8. **Stale/duplicate AI responses cannot be delivered** — version-snapshot mismatch or duplicate bundle claim ⇒ CANCELLED/no-op (T: latency-race tests; D: stale-cancel count visible, delivered-stale = 0).
9. **AI handback only under approved safe conditions** — all six F.2 conditions required; ESCALATED never auto-handbacked; `keep_human` veto honoured (T: condition-matrix tests; D: handback re-takeover rate < 10%).
10. **Dashboards accurately measure automation quality and risk** — every metric in §L reproducible from the ledger by SQL; spot-audit of 20 threads matches dashboard within 0% tolerance (UAT).

**Sign-off gate:** Phase 1 ships only when criteria 1, 2, 7, 8 pass; Phases 2–3 unlock 3, 4, 5, 6, 9; Phase 4 delivers 10.

---

## Implementation Phasing (for approval)

| Phase | Content | Depends on |
|---|---|---|
| **1 — Safety core** | Ownership fields + state machine, takeover-on-manual-send, cancellation, holds (open/typing), atomic pre-send gate, cron ownership join, audit ledger, minimal UI (badge + take over/hand back) | — |
| **2 — Intelligence** | Inbound buffer + debounce, Tier-1 lexicon, Tier-2 classifier, risk routing, SHARED_ASSIST drafts + notifications | 1 |
| **3 — Context** | ConversationContext assembly, clarification_log, anti-repeat gate, job-evidence rule + job-8 migration, auto-handback | 1, 2 |
| **4 — BI** | conversation-intelligence dashboard, digest lines, policy-setting UI | 1–3 |

No code will be written until this architecture and the business rules above are approved.
