# Before the Build: The Case for Kairos

*Why K. Girdharlal International cannot hire at scale without it — a study of the manual alternative, its risks, and the road ahead.*

---

## 01 · A Tuesday Without Kairos

It is 9:40 on a Tuesday morning in Ichchhapor, Surat. The HR desk at K. Girdharlal International — a diamond manufacturing house that also hires sales managers, automation engineers, and CAD designers — has been open for forty minutes, and the recruiter is already behind.

Naukri's employer portal is open in one browser tab. Apna's database in another. A WorkIndia listing from last week sits unread in a third. The recruiter types "sales manager lithium battery Surat" into Naukri for the fourth time this month, because there is no record of what the last three searches returned, who was contacted, or what they said. Somewhere in a WhatsApp thread on a personal phone, a promising candidate asked about salary two days ago. Nobody replied. He has since accepted an offer elsewhere — though the team will not learn this for another week, when someone finally scrolls back far enough.

An Excel sheet named `candidates_FINAL_v3 (2).xlsx` holds 180 rows. Forty of them are duplicates. Eleven have phone numbers with a digit missing. Three are the same person under different spellings. The sheet says one candidate is "interested"; the WhatsApp thread says he withdrew a week ago. Both are treated as true, depending on who is looking.

This is not a caricature. It is the standard operating reality of small and mid-sized hiring teams across India, and it was the reality this project set out to replace. Before a single line of Kairos was written, this document existed to answer one question honestly: **what does it cost to keep working this way?**

## 02 · The Manual Operation and Its Pain Points

Absent a system, the hiring workflow at KGL decomposes into six manual loops, each owned by memory and goodwill rather than by process.

**Sourcing by hand.** Each open role means logging into Naukri Resdex, Apna, WorkIndia, and LinkedIn separately, running near-identical searches, and copying names into a spreadsheet. A single thorough search-and-shortlist pass for one role consumes the better part of a morning. Repeat for every role, every week. Portal search results expire; unlocked contact details (which cost real credits on Apna) are noted on paper or lost.

**Screening by conversation.** Every candidate must be asked the same twelve things — name, designation, experience, current company, current and expected salary, notice period, joining month, reason for change, city, comfort with the Ichchhapor location, age. Asked by hand, this takes fifteen to twenty minutes of WhatsApp back-and-forth per candidate, is frequently left half-done, and the answers live only in the chat scroll.

**Tracking by spreadsheet.** Pipeline status ("contacted", "interested", "interview scheduled") is retyped into Excel after the fact, when someone remembers. The sheet and the reality drift apart within days. No one can answer "how many candidates are waiting on us right now?" without an hour of archaeology.

**Scheduling by negotiation.** Interview slots are proposed over calls and chats, double-booked against the owner's calendar, forgotten, and rescheduled. No-shows are discovered when the candidate simply does not arrive.

**Following up by conscience.** Candidates who go quiet are re-pinged only if the recruiter happens to remember. In practice, silence after first contact is where most of the pipeline dies — not from rejection, but from neglect.

**Reporting by anecdote.** "How is hiring going?" is answered with an impression, not a number. Time-to-hire, source quality, drop-off stages — none of it is measurable, so none of it improves.

The pain points compound. Duplicate candidates get contacted twice by different people, which reads as disorganised to the market. The same résumé is re-screened from scratch because nobody knew it was already in the bank. And the entire operation lives inside one recruiter's phone and memory — when that person is on leave, hiring stops.

## 03 · Risk Analysis

The risks of the manual state are not hypothetical; several were observed directly during the research phase.

| # | Risk | Likelihood | Impact | What it looks like in practice |
|---|------|-----------|--------|-------------------------------|
| R1 | Candidate leakage through slow response | High | High | Good candidates accept elsewhere while messages sit unread; in this market, response windows are measured in hours, not days. |
| R2 | Duplicate and inconsistent records | High | Medium | The same person contacted twice with different offers; effort wasted re-screening known profiles; credibility eroded. |
| R3 | Key-person dependency | High | High | All pipeline knowledge in one person's phone and memory. Leave, attrition, or a lost device stalls all hiring. |
| R4 | Wrong-identity communication | Medium | High | Messages addressed to the wrong name (e.g., trusting a WhatsApp display name that belongs to a relative's phone) — observed in the field, and corrosive to trust. |
| R5 | Policy applied inconsistently | Medium | Medium | Age and location screening criteria enforced from memory, differently by different people on different days. |
| R6 | Spend without measurement | Medium | Medium | Apna unlock credits and job-board subscriptions consumed with no record of yield per source. |
| R7 | Data loss and compliance exposure | Low | High | Candidate personal data scattered across personal devices and unversioned spreadsheets, impossible to audit or delete on request. |

Two of these deserve emphasis because the pilot surfaced them as *live incidents*, not projections.

> **Field note — the wrong-name greeting.** During the pilot, a job-seeker messaged from a family member's phone. The WhatsApp display name on that phone belonged to someone else, and the greeting went out addressed to that stranger's name. The candidate later supplied his real name and number in chat — creating a second, duplicate record. Every part of this failure mode (identity by display name, duplicate identity across two numbers) exists silently in the manual workflow too; the difference is that a system can be taught to never repeat it, and was.

> **Field note — unmeasured outbound.** A separate incident demonstrated what un-gated automation looks like: a batch of invalid test records was mass-emailed for a paused role, producing a storm of bounces overnight. The lesson generalises to the manual world, where "who did we contact, for which role, and should we have?" is unanswerable by design. The fix — hard gates on job status and contact validity, and a full audit log of every outbound message — is precisely what a spreadsheet can never provide.

## 04 · Research Methodology

The requirements for Kairos were not gathered in a workshop; they were extracted from the work itself, in four passes.

**Workflow shadowing.** The recruiter's actual day was observed end to end — every portal login, every copy-paste, every WhatsApp thread — to map where hours actually went, as opposed to where they were assumed to go. Sourcing and repetitive screening dominated; decision-making, the part humans are actually needed for, was squeezed into the margins.

**Artefact analysis.** Existing spreadsheets, chat exports, and portal histories were treated as archaeological evidence. Duplicate rates, stale statuses, and half-completed screenings were counted rather than estimated. The candidate bank that seeded the system — 420 profiles across seven requisitions — came from this excavation.

**Iterative prototyping in production.** Rather than a long specification phase, a thin working system was placed in the recruiter's hands early and reshaped weekly against real candidates, real portals, and real interviews. Features earned their place by surviving contact with actual hiring.

**Incident-driven hardening.** Every failure observed during the pilot — the wrong-name greeting, duplicate identities across two phone numbers, the bounce storm — was traced to root cause and converted into a permanent, tested safeguard. The system's audit trail is what made these incidents *visible* at all; the manual process fails in the same ways but leaves no evidence.

## 05 · Data Sources

The system draws candidates and signals from every channel the team already used, plus the ones it could not previously afford the time to work.

| Source | Type | How it is used |
|--------|------|----------------|
| Naukri Resdex | Live portal search | Primary white-collar sourcing; searched via an operator-driven browser relay with per-candidate contact unlock. |
| Apna | Live portal API | High-volume operational roles; token-based search with credit-metered contact unlocking. |
| WorkIndia, Indeed, Foundit, LinkedIn | Portal / scraper | Supplementary sourcing and profile enrichment. |
| CSV / Excel imports | Bulk upload | Historical candidate lists and agency-supplied sheets, deduplicated on entry. |
| Inbound WhatsApp | Organic | Job-seekers who message the company directly are received by an AI front desk, qualified, and pipelined. |
| Résumé bank | Internal | Every résumé ever received, parsed and searchable, so no profile is screened twice. |
| Conversation history | Internal | Structured facts extracted from candidate chats (salary, notice, location…) feed scoring and deduplication. |

## 06 · The Solution, End to End

What follows is the demonstration Kairos gives in its own defence — one candidate's journey, as it actually runs.

**Day 0, 09:12.** A recruiter pastes a job description for *Sales Manager – Lithium Battery*. The system parses it into skills, experience bands, salary range, and location, banks the JD, and immediately runs a first sourcing pass across the connected portals. Local matches already in the résumé bank are pulled in and scored the same minute.

**Day 0, 09:31.** Nineteen candidates sit in the pipeline, each with an AI fit score and reasoning the recruiter can read and overrule. She shortlists eleven. WhatsApp introductions go out — personalised, correctly named, and paced with human-like delays. Every message is logged.

**Day 0, 14:05.** A candidate replies "interested, what is the salary?" The conversation agent answers from the actual job record, then continues the screening: twelve required details, collected conversationally in Hindi-English, extracted into structured fields as they arrive. Nothing is asked twice. A candidate whose message names no role is parked in an *Unassigned* bucket and asked which opening they mean — never guessed into the wrong pipeline.

**Day 1, 10:20.** Screening complete, the agent proposes three interview slots. The candidate replies "2". The interview is confirmed, placed on the company calendar, and the face-to-face venue with map link is sent automatically. A reminder will go out the evening before, unprompted.

**Day 3 and Day 6.** Candidates who went quiet receive graded follow-ups automatically; those who decline are marked closed, politely, and never nagged again.

**Every morning, 08:00.** The owner receives a briefing: new candidates, replies waiting, interviews today, pipeline movement, and anything the AI has flagged for human judgement. The question "how is hiring going?" now has a numerical answer — time-to-hire, source yield, stage-by-stage drop-off — refreshed daily on the analytics board.

Behind that journey run the safeguards the manual world lacks: duplicate detection across email, phone, résumé text, and even phone numbers typed inside chats; a data-quality monitor that flags unreachable or malformed records; role-based access so six kinds of staff see exactly what their job requires; and an outbound gate that refuses to message anyone for a paused role, at an invalid address, or from test data — with an audit line for every refusal.

## 07 · Future Scope

The near horizon is conversational depth. The screening agent today reads and writes; the next step is that it *speaks* — voice screening calls in Hindi and Gujarati for roles where typing is a barrier, with the same structured extraction feeding the same pipeline. Multilingual chat is a smaller step and will land first.

Beyond that, the system's own data becomes its next feature. With every hire it records which source produced the candidate, what they were asked, how they answered, and whether they joined and stayed. That corpus supports source-yield optimisation (spend credits where hires actually come from), offer-acceptance prediction (flag the candidates likely to ghost before the offer is drafted), and eventually attrition signals for the roles hired through it.

Operationally, the roadmap runs toward the rest of the employee lifecycle: digital offer letters and document collection flowing from the same pipeline that scheduled the interview; onboarding checklists; and integration with payroll and HRMS so a "hired" candidate becomes an employee record without retyping. A vendor portal would let staffing agencies submit into the same deduplicated bank under the same rules, ending the parallel-spreadsheet economy entirely.

The furthest ambition is the quietest one: that the system's audit trail becomes the company's institutional memory of hiring. Not a report written after the fact, but the fact itself — every search, every conversation, every decision, queryable years later. The Tuesday described at the start of this document becomes not just obsolete but *unimaginable*, the way hiring without email now is.

---

*Prepared as the pre-development justification for Kairos — the AI recruitment system of K. Girdharlal International, Surat. The incidents cited are real pilot observations; the safeguards described are implemented and tested.*
