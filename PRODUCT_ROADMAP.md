# Kairos — Product Roadmap & Future Scope
**Date:** 2026-07-17 · **Owner:** Kirti (K. Girdharlal) · **Status:** post-P0-hardening

Kairos is an AI recruitment pipeline (FastAPI + Claude + WhatsApp): sourcing (Naukri/Apna/WhatsApp) → deterministic shortlist rule engine → guarded outreach + 24h follow-up cadence → interview scheduling → Google Calendar. This doc captures where it is today and where it goes next.

---

## Where we are today

**Done (P0 security & data hardening — 2026-07-17):** unauthenticated WhatsApp-send closed; WhatsApp dashboard/credentials role-gated; captured-calls cookie exposure fixed; seed-wipe guard; SQLite foreign-key enforcement; outreach guard-bypass paths (bulk import + `/outreach/send`) gated; candidate PII removed from git history and put behind auth. Interview slot-scheduling + "Awaiting Outcome" flow shipped; Morning Brief workspace entries; honest Google-sync status.

**Reality check:** the app is feature-rich but **not yet safe for fully autonomous / multi-tenant operation**. The biggest structural gap: the failure-detection layer (watchdog, digest, schedule-advance) is not reliably scheduled on the live box, and several correctness bugs (timezone, reply-suppression) can still cause real business harm. These must close before scaling.

**Guiding principle:** *business correctness and data integrity first; automation only behind a human gate or an enforced guard; scale only after the trust layer is real.*

---

## Phased roadmap

Priority: **P1** major workflow/business-logic · **P2** important improvement · **P3** polish.
Effort: **S** ≤1 day · **M** ≤1 week · **L** >1 week.

### Phase 1 — Trust layer (finish the foundation) · ~2–4 weeks
*Precondition for any scale. These are active-harm fixes.*

| Item | Priority | Effort | Why |
|---|---|---|---|
| Interview timezone coherence (slots told = stored = calendar, in IST) | P1 | M | Candidates get wrong times → missed interviews (active harm) |
| Failure-detection actually runs (watchdog/digest/schedule scheduled; honest on bridge-down) | P1 | M | Without it, every silent failure stays silent |
| Cross-job reply suppression + global "do-not-contact" | P1 | M | Stop messaging people who declined (reputation/compliance) |
| Scheduler outreach cap (MAX_PER_RUN on APScheduler path) | P1 | S | Burst-send prevention |
| Credit-spend audit trail (Apna + Naukri): log every unlock, reuse stored contacts, daily budget | P1 | M | Prevent repeat of the 597-credit burn |
| One shared status/score model across dashboard/pipeline/analytics/digest | P1 | M | 30/489 entries invisible today; 3 score scales |
| Phone-normalized dedupe in all ingest paths | P1 | S | Duplicate candidates → double outreach |
| Login rate-limit + session revocation (deactivate/role-change takes effect) | P1 | S | Offboarded staff keep access today |
| Merge live duplicate candidates; backfill outreach attempt_number | P1 | S | Data cleanup; close the 3-attempt-cap legacy gap |

### Phase 2 — Product depth · ~1–3 months
*Build on what exists once Phase 1 makes it trustworthy.*

| Item | Priority | Effort | Notes |
|---|---|---|---|
| Offer + onboarding flow (offer letter, joining checklist) | P2 | M | HIRED currently only drafts |
| Structured interview scorecards (ratings, not free-text outcome) | P2 | M | Better hiring decisions + analytics |
| Decision-driven analytics: source quality, cost-per-hire (credits), funnel drop-off, time-to-hire | P2 | M | Turn data into hiring ROI |
| Candidate self-service portal (reschedule, doc upload, status) | P2 | L | Reduces recruiter load |
| Smarter WhatsApp agent: multi-turn (salary/notice negotiation), Gujarati/Hindi, voice notes | P2 | L | Higher response quality |
| Quiet-hours + per-phone rate limit on all outbound | P2 | S | Ban-risk + candidate experience |
| Server-side search/pagination on list pages (dashboard/candidates/pipeline) | P2 | M | Correctness past current fetch caps |

### Phase 3 — Multi-tenant SaaS · ~3–12 months
*The stated long-term vision (cloud brain + local connector, BYO portal accounts). Real, but gated on the below.*

| Item | Priority | Effort | Notes |
|---|---|---|---|
| Robust, monitored local-connector model | P2 | L | Today WhatsApp bridge + Naukri scout run on one Windows PC = single point of failure; cloud must see connector health |
| Per-tenant isolation (data, portal accounts, credits, rate-limits) | P2 | L | Core SaaS requirement |
| Self-serve tenant onboarding (connect own Naukri/Apna/WhatsApp) | P2 | L | Scale without founder in the loop |
| Usage metering + billing (messages/credits per tenant) | P3 | M | Monetization |

---

## Future scope — capability themes

- **AI leverage (Claude):** JD → sourcing strategy (boolean/keywords); explainable resume↔JD match; role-specific interview questions; bias/compliance checks on outreach & rejection wording; offer-drop / join-probability prediction.
- **Integrations:** more sourcing portals behind the same adapter/registry; email (Gmail) two-way sync when Workspace delegation is enabled; calendar cancellation/cleanup.
- **Governance:** full audit log (who/what/when) for every status change, message, and credit spend; role-scoped views.

---

## Success metrics (what "better" means)

- **0** messages to ineligible / declined / paused-job candidates (guard coverage).
- **0** silent failures — every failed send/sync surfaces to a human within the detection window.
- Interview no-show rate down (correct times, reminders).
- Credits spent per hire tracked and trending down (audit + reuse).
- Time-to-hire and source-quality visible per role.

## Prerequisites / risks (do not skip)

1. **Trust layer (Phase 1) before scale** — a bug that messages 1 wrong candidate becomes N wrong candidates at multi-tenant scale.
2. **Connector reliability** — the single-PC dependency for WhatsApp/Naukri must be monitored and, ideally, redundant before onboarding other locations.
3. **Credit safety** — automated portal spend is the highest financial risk; keep it audited and budgeted.
4. **PII/compliance** — candidate data handling (retention, access, consent) needs a policy as the tenant/candidate count grows.

---
*This is a living document. Effort/priority are estimates for planning, not commitments.*
