# K. Girdharlal AI Recruitment System

## Simple Project Documentation for Presentation

This document explains the project in easy language so it can be used for a college presentation, client demo, or viva. It is based only on the project files available in the source code.

---

# 1. Project Introduction

The **K. Girdharlal AI Recruitment System** is a web-based recruitment management system.

It helps the HR team manage the full hiring process from one place:

- Creating job openings
- Reading job descriptions
- Finding candidates
- Scoring candidates
- Shortlisting candidates
- Sending WhatsApp or email messages
- Scheduling interviews
- Tracking interview status
- Managing resumes
- Checking system errors and reports

In simple words:

> This system helps HR reduce manual work and manage recruitment faster, more accurately, and in an organized way.

---

# 2. Project Summary

| Item | Explanation |
|---|---|
| Project Name | K. Girdharlal AI Recruitment System |
| Type | Recruitment / HR Management System |
| Main Purpose | Automate and organize recruitment work |
| Backend | FastAPI using Python |
| Database | SQLite locally, PostgreSQL/Neon supported |
| Frontend | Web dashboard using HTML templates |
| AI Usage | JD analysis, candidate scoring support, messages, daily plan |
| Communication | WhatsApp, Email, SMS placeholder |
| Deployment | Local PC, Docker, Vercel, Railway supported |

---

# 3. Why This Project Was Needed

Before using this type of system, recruitment work is usually done manually.

For example:

1. HR reads job descriptions manually.
2. HR searches candidates on job portals.
3. Candidate details are copied into sheets.
4. HR checks resumes one by one.
5. Messages are sent manually.
6. Interview dates are discussed manually.
7. Follow-ups are tracked manually.
8. Duplicate candidates may be added again.

This creates many problems.

| Manual Problem | Effect |
|---|---|
| Too much manual data entry | Takes more time |
| Candidate data scattered in many places | Difficult to manage |
| Manual shortlisting | Can be inconsistent |
| Manual WhatsApp/email follow-up | Easy to miss candidates |
| No proper tracking | HR may forget status |
| Duplicate candidates | Confusion and repeated work |
| Wrong phone/email data | Candidate cannot be contacted |

The project was created to solve these problems using automation and a single dashboard.

---

# 4. Main Objective

The main objective of the project is:

> To provide an AI-assisted recruitment platform that helps HR manage jobs, candidates, shortlisting, outreach, interviews, and reports from one dashboard.

## Business Objectives

| Objective | Meaning |
|---|---|
| Save HR time | Reduce repetitive recruitment work |
| Improve accuracy | Use scoring and validation |
| Improve follow-up | Track candidate communication |
| Centralize data | Keep all recruitment data in one system |
| Reduce missed candidates | Use reminders and status tracking |
| Improve decision-making | Provide analytics and summaries |

## Technical Objectives

| Objective | Meaning |
|---|---|
| Web-based dashboard | HR can use it from browser |
| Secure login | Only allowed users can access |
| Database storage | Jobs, candidates, interviews stored properly |
| API-based design | Frontend and backend communicate through APIs |
| AI support | Helps with analysis and messages |
| Background automation | Cron jobs and scheduler handle repeated tasks |

---

# 5. Target Users

| User | Role in System |
|---|---|
| Admin | Manages full system and users |
| HR Manager | Manages recruitment workflow |
| Team Leader | Reviews candidates and pipeline |
| Recruiter | Adds candidates, contacts candidates, schedules interviews |
| Read-only User | Can view data but cannot make major changes |
| Candidate | Receives messages and confirms interview slots |

---

# 6. Project Scope

## Included in the Project

| Feature | Available |
|---|---|
| Job creation | Yes |
| Job description analysis | Yes |
| Candidate management | Yes |
| Candidate import | Yes |
| Resume bank | Yes |
| Candidate scoring | Yes |
| Shortlist pipeline | Yes |
| WhatsApp outreach | Yes |
| Email outreach | Yes |
| Interview scheduling | Yes |
| User login and roles | Yes |
| Analytics dashboard | Yes |
| Error logs | Yes |
| Daily planning / memory | Yes |

## Not Found in Project

| Feature | Status |
|---|---|
| Mobile app | Not Found in Project |
| Multi-company tenant system | Not Found in Project |
| Voice call integration | Only placeholder found |
| Offline mobile mode | Not Found in Project |
| Public candidate portal | Not Found in Project, except interview confirmation link |

---

# 7. System Workflow

The project follows this recruitment flow:

```mermaid
flowchart TD
    A[HR Logs In] --> B[Create Job]
    B --> C[Analyze Job Description]
    C --> D[Add or Source Candidates]
    D --> E[Score Candidates]
    E --> F[Shortlist Good Candidates]
    F --> G[Send WhatsApp or Email]
    G --> H[Candidate Replies]
    H --> I[Schedule Interview]
    I --> J[Candidate Confirms Slot]
    J --> K[Interview Completed]
    K --> L[Final Decision]
```

## Easy Explanation

1. HR logs into the dashboard.
2. HR creates a job opening.
3. The system reads the job description and extracts important details.
4. Candidates are added through import, sourcing, or resume upload.
5. The system gives each candidate a score.
6. HR shortlists suitable candidates.
7. The system sends WhatsApp or email messages.
8. Candidate replies are tracked.
9. Interview slots are proposed.
10. Candidate confirms the interview.
11. HR records the final result.

---

# 8. Main Modules

## 8.1 Login and User Management

This module controls who can access the system.

| Point | Explanation |
|---|---|
| Purpose | Protect the dashboard and APIs |
| Login Method | Username and password |
| Security | Passwords are stored using bcrypt hashing |
| Roles | Admin, Management, HR Manager, Team Leader, Recruiter, Read Only |
| Evidence | `app/security.py`, `app/models/user.py`, `app/api/users.py` |

Simple explanation:

> Users cannot directly access the dashboard unless they are logged in. Different users get different permissions.

---

## 8.2 Job Management Module

This module handles job openings.

| Feature | Explanation |
|---|---|
| Create Job | HR can add a new job |
| Edit Job | Job details can be updated |
| Archive Job | Old jobs can be closed |
| Reopen Job | Closed jobs can be reopened |
| JD Analysis | System extracts title, skills, salary, experience, location |

Evidence:

- `app/models/job.py`
- `app/api/jobs.py`
- `app/services/jd_analyzer.py`

Example:

If HR pastes a job description, the system can detect:

- Job title
- Required skills
- Experience
- Salary range
- Location
- Education

---

## 8.3 Candidate Management Module

This module stores candidate information.

| Stored Information | Example |
|---|---|
| Name | Candidate full name |
| Email | Candidate email |
| Phone / WhatsApp | Contact number |
| Skills | Python, Excel, HR, etc. |
| Experience | Years of work experience |
| Current salary | Current CTC |
| Expected salary | Expected CTC |
| Location | Candidate city |
| Source | Manual, Apna, Naukri, LinkedIn, etc. |

Evidence:

- `app/models/candidate.py`
- `app/api/candidates.py`

Simple explanation:

> Candidate data is stored in one place so HR does not need to depend only on Excel sheets or scattered notes.

---

## 8.4 Candidate Scoring Module

The system scores candidates based on job requirements.

| Criteria | Weight |
|---|---:|
| Skills match | 40 |
| Experience fit | 25 |
| Salary fit | 15 |
| Location fit | 10 |
| Role fit | 10 |
| Total | 100 |

Evidence:

- `app/services/scoring.py`

## Scoring Result

| Score | Meaning |
|---|---|
| 65 or above | Auto shortlist |
| 40 to 64 | Manual review |
| Below 40 | Reject |

Simple explanation:

> The system compares a candidate with the job and gives a score out of 100. This helps HR quickly identify strong candidates.

---

## 8.5 Shortlist and Pipeline Module

This module tracks where each candidate is in the hiring process.

Example statuses:

- Pending
- Contacted
- Interested
- Resume Requested
- Resume Received
- Interview Pending
- Interview Confirmed
- Interview Completed
- Selected
- Rejected
- Joined

Evidence:

- `app/models/shortlist.py`
- `app/api/shortlist.py`

Simple explanation:

> HR can see the complete journey of each candidate from first contact to final hiring decision.

---

## 8.6 Outreach Module

This module sends messages to candidates.

Supported channels found in the project:

| Channel | Status |
|---|---|
| Email | Implemented |
| WhatsApp | Implemented through bridge/queue |
| SMS | Placeholder / mock support |
| Call | Placeholder |
| Platform message | Logged for manual sending |

Evidence:

- `app/services/outreach.py`
- `app/services/auto_outreach.py`
- `app/models/outreach.py`

Simple explanation:

> Instead of manually typing the same message again and again, HR can send structured messages through the system.

---

## 8.7 WhatsApp Module

The system has a WhatsApp bridge.

It works like this:

```mermaid
flowchart LR
    A[Recruitment App] --> B[WhatsApp Queue]
    B --> C[Bridge Running on PC]
    C --> D[WhatsApp]
    D --> E[Candidate]
```

Evidence:

- `app/models/wa_queue.py`
- `app/models/wa_connection.py`
- `app/api/wa_bridge.py`
- `waha-bridge/bridge.js`
- `waha-bridge/package.json`

Simple explanation:

> The app does not directly send WhatsApp messages. It places messages in a queue. The bridge reads the queue and sends messages through WhatsApp.

This helps track:

- Pending messages
- Sent messages
- Failed messages
- Delivery/read status
- Inbound candidate replies

---

## 8.8 Interview Scheduling Module

This module helps HR propose interview slots.

```mermaid
flowchart TD
    A[HR Proposes Interview Slots] --> B[System Creates Confirmation Link]
    B --> C[Candidate Opens Link]
    C --> D[Candidate Selects Slot]
    D --> E[Interview Status Becomes Confirmed]
    E --> F[Reminder Can Be Sent]
```

Evidence:

- `app/models/interview.py`
- `app/api/interviews.py`
- `app/services/scheduling.py`

Simple explanation:

> HR can propose interview slots and the candidate can confirm a slot through a link.

---

## 8.9 Resume Bank Module

This module stores resume text and links it with candidates.

Supported files:

- PDF
- DOCX
- DOC
- TXT

Evidence:

- `app/models/resume_doc.py`
- `app/services/resume_bank.py`
- `app/api/resumes.py`

Important point:

> The project stores extracted resume text, not the original binary file.

Benefits:

- Duplicate resumes can be detected
- Candidate profile can be enriched
- Resume text can be searched or reviewed

---

## 8.10 Data Quality and Duplicate Detection

This module checks bad or incomplete candidate data.

It can detect:

- Missing phone/email
- Invalid email
- Bad phone number
- Suspicious salary
- Missing skills or experience
- Duplicate candidates
- Same resume text

Evidence:

- `app/services/data_quality.py`
- `app/services/duplicates.py`

Simple explanation:

> The system helps HR clean candidate data so wrong records do not affect recruitment.

---

## 8.11 Analytics and Reports

The system has dashboard and analytics pages.

Evidence:

- `app/api/analytics.py`
- `app/templates/analytics.html`
- `app/services/job_intelligence.py`

Simple explanation:

> HR can view recruitment status, candidate pipeline, job statistics, and useful insights.

---

## 8.12 Status History and Recruiter Audit Trail

This module tracks every candidate stage transition in the system for accountability and auditing.

| Point | Explanation |
|---|---|
| Tracked Details | Former status, new status, change timestamp, actor (SYSTEM, CANDIDATE, or specific recruiter username), and reason |
| Layer | Implemented at the SQLAlchemy Database ORM level using transaction event triggers (`after_insert` and `before_update`) so no state moves are missed, regardless of how they are triggered |
| UI Rendering | Displayed as a clean, chronological timeline with color-coded badges directly in the Candidate Profile Activity Feed |

Evidence:

- `app/models/shortlist.py` (event listeners & model `ShortlistStatusHistory`)
- `app/api/shortlist.py` (GET `/shortlist/{id}/history` and manual recruiter metadata context)
- `tests/test_status_history.py` (automated tests verifying database logging and API integrity)

Simple explanation:

> This ensures there is a complete audit trail of how and why a candidate moved stages (e.g. from PENDING to CONTACTED automatically, or to REJECTED manually by a recruiter with a specified reason).

---

# 9. Database Design in Simple Words

The database stores all important recruitment data.

## Main Tables

| Table | Stores |
|---|---|
| `jobs` | Job openings |
| `candidates` | Candidate details |
| `shortlist` | Candidate score and job pipeline status |
| `shortlist_status_history` | Audit log of candidate pipeline status transitions |
| `outreach_log` | Messages sent to candidates |
| `interviews` | Interview information |
| `users` | Login users and roles |
| `resume_docs` | Resume text |
| `jd_docs` | Job description text |
| `wa_queue` | WhatsApp messages waiting to send |
| `wa_inbound` | Incoming WhatsApp messages |
| `conversation` | Candidate conversation history |
| `error_log` | System errors |

## Simple ER Diagram

```mermaid
erDiagram
    JOBS ||--o{ SHORTLIST : has
    CANDIDATES ||--o{ SHORTLIST : appears_in
    CANDIDATES ||--o{ OUTREACH_LOG : receives
    JOBS ||--o{ OUTREACH_LOG : belongs_to
    CANDIDATES ||--o{ INTERVIEWS : attends
    JOBS ||--o{ INTERVIEWS : schedules
    CANDIDATES ||--o{ RESUME_DOCS : has
    SHORTLIST ||--o{ SHORTLIST_STATUS_HISTORY : tracks
```

Easy explanation:

> One job can have many candidates. One candidate can apply for many jobs. The shortlist table connects jobs and candidates.

---

# 10. API Explanation in Simple Words

The project has many APIs. APIs allow the dashboard to communicate with the backend.

## Important API Groups

| API Group | Purpose |
|---|---|
| `/api/v1/jobs` | Manage jobs |
| `/api/v1/candidates` | Manage candidates |
| `/api/v1/shortlist` | Manage shortlist and scoring |
| `/api/v1/outreach` | Send and view messages |
| `/api/v1/interviews` | Schedule and manage interviews |
| `/api/v1/resumes` | Upload and manage resumes |
| `/api/v1/wa` | WhatsApp bridge communication |
| `/api/v1/users` | Manage system users |
| `/api/v1/logs` | View and resolve errors |
| `/api/v1/cron` | Run scheduled background tasks |

## Example APIs

| Method | API | Meaning |
|---|---|---|
| GET | `/health` | Check if system is running |
| POST | `/api/v1/jobs` | Create a job |
| POST | `/api/v1/jobs/analyze-jd` | Analyze job description |
| GET | `/api/v1/candidates` | View candidates |
| POST | `/api/v1/shortlist/score/{job_id}/{candidate_id}` | Score candidate |
| POST | `/api/v1/outreach/bulk/{job_id}` | Send messages to shortlisted candidates |
| POST | `/api/v1/interviews/propose` | Propose interview slots |
| GET | `/api/v1/interviews/confirm/{token}` | Candidate confirms interview |

Swagger documentation is available at:

```text
/docs
```

---

# 11. Security Features

| Security Feature | Explanation |
|---|---|
| Login system | Users must log in |
| Password hashing | Passwords are stored securely using bcrypt |
| Role-based access | Different users have different permissions |
| Session cookie | Login is maintained using a signed cookie |
| Bridge secret | WhatsApp bridge uses `x-bridge-key` |
| Cron secret | Scheduled jobs use `x-cron-secret` |
| Error logging | Server errors are recorded |

Not Found in Project:

- JWT-based login for main app
- OAuth login
- CSRF protection middleware
- HTTP rate-limiting middleware

---

# 12. Deployment

The project can run in different ways.

| Deployment Type | Evidence |
|---|---|
| Local PC | `run.bat`, `run.sh`, README |
| Docker | `Dockerfile` |
| Vercel | `vercel.json`, `api/index.py` |
| Railway | `railway.toml`, `nixpacks.toml` |
| GitHub Actions | `.github/workflows/deploy.yml` |

## Simple Deployment Diagram

```mermaid
flowchart TD
    A[User Browser] --> B[FastAPI App]
    B --> C[Database]
    B --> D[AI Provider]
    B --> E[Email Service]
    B --> F[WhatsApp Bridge]
    F --> G[WhatsApp]
```

---

# 13. Testing

The project contains a large test folder.

Testing files cover:

| Test Area | Evidence |
|---|---|
| API tests | `tests/test_api.py` |
| Login and roles | `tests/test_rbac.py` |
| JD analysis | `tests/test_jd_analyzer.py` |
| Candidate scoring | `tests/test_scoring.py` |
| Sourcing | `tests/test_sourcing.py` |
| Outreach | `tests/test_outreach.py` |
| Scheduling | `tests/test_scheduling.py` |
| Resume bank | `tests/test_resume_bank.py` |
| WhatsApp queue | `tests/test_wa_queue.py` |
| Data quality | `tests/test_data_quality.py` |
| Duplicate detection | `tests/test_duplicates.py` |
| UI pages | `tests/test_ui.py` |

Simple explanation:

> Tests are written to check that important features work correctly and that changes do not break the system.

---

# 14. Risk Analysis

| Risk | Impact | How Project Handles It |
|---|---|---|
| Wrong candidate data | Candidate may not be reachable | Data quality module checks bad email/phone |
| Duplicate candidates | Confusion in hiring process | Duplicate detection module |
| WhatsApp bridge offline | Messages may not send | Bridge status and email fallback |
| AI provider failure | AI result may not come | Rule-based fallback exists |
| Unauthorized access | Data privacy issue | Login, signed cookie, roles |
| Database issue | Data may not load/save | SQLite WAL and PostgreSQL support |
| Server error | Feature may fail | Error logs and watchdog |
| Manual mistakes | Wrong status or missed follow-up | Pipeline status and history tracking |

---

# 15. Before vs After

| Area | Before System | After System |
|---|---|---|
| Job creation | Manual | Job + JD analysis |
| Candidate search | Manual portal work | Sourcing/import support |
| Candidate evaluation | Manual judgement | Score-based evaluation |
| Candidate contact | Manual WhatsApp/email | Automated outreach |
| Interview scheduling | Manual discussion | Confirmation link |
| Data tracking | Sheets/manual notes | Database and dashboard |
| Duplicate checking | Difficult | Duplicate detection |
| Error tracking | Hard to identify | Error log dashboard |
| Security | Not Found in Project for old system | Login and role-based access |

---

# 16. Challenges Faced

These challenges are visible from comments and code structure in the project.

| Challenge | Solution in Project |
|---|---|
| SQLite database locking | WAL mode and busy timeout |
| Serverless database connections | NullPool for PostgreSQL serverless |
| WhatsApp bridge dependency | Queue and bridge health tracking |
| AI timeout/failure | Timeout, retry, fallback provider |
| Bad candidate contact data | Phone/email validation |
| Duplicate candidate records | Duplicate detection and merge support |
| Resume duplicate upload | Resume text hash |
| Role-based permissions | RBAC implementation |

---

# 17. Future Scope

Some features already exist, and some can be future improvements.

| Future Feature | Current Status |
|---|---|
| Better AI recommendations | Basic AI support exists |
| Mobile app | Not Found in Project |
| Multi-company support | Not Found in Project |
| Advanced analytics | Basic analytics exists |
| CI/CD expansion | Manual GitHub deploy exists |
| Real SMS integration | Placeholder exists |
| Voice call support | Placeholder exists |
| Internationalization | Not Found in Project |
| Predictive hiring analytics | Not Found in Project |
| Candidate self-service portal | Not Found in Project |

---

# 18. Conclusion

The **K. Girdharlal AI Recruitment System** is a complete recruitment management platform.

It helps HR by:

- Reducing manual work
- Organizing candidate data
- Improving candidate shortlisting
- Automating communication
- Managing interview scheduling
- Tracking recruitment status
- Improving data quality
- Providing security through login and roles

The project successfully combines:

- Web dashboard
- Backend APIs
- Database
- AI support
- WhatsApp and email communication
- Resume management
- Interview scheduling
- Testing and deployment support

Final summary:

> This project converts a manual recruitment process into a structured, secure, and AI-assisted digital recruitment workflow.

---

# 19. Short Presentation Script

You can say this during your presentation:

> Good morning everyone. My project is the K. Girdharlal AI Recruitment System. It is a web-based HR recruitment platform that helps manage the hiring process from job creation to interview scheduling.
>
> In a traditional recruitment process, HR teams manually read job descriptions, search candidates, shortlist resumes, send messages, schedule interviews, and track everything in sheets. This takes time and can create errors.
>
> My system solves this by providing one dashboard where HR can create jobs, analyze job descriptions, add candidates, score candidates, shortlist them, send WhatsApp or email messages, and schedule interviews.
>
> The system uses Python FastAPI for the backend, SQLAlchemy for the database, HTML templates for the dashboard, and AI support for job analysis, messages, and planning.
>
> It also includes security features like login, password hashing, and role-based access. The system has modules for candidates, jobs, shortlisting, outreach, interviews, resumes, WhatsApp bridge, analytics, logs, and users.
>
> The main benefit of this project is that it reduces manual HR work and makes recruitment faster, organized, and easier to track.

---

# 20. Possible Viva Questions and Answers

## Q1. What is your project?

It is an AI-assisted recruitment management system that helps HR manage jobs, candidates, shortlisting, outreach, interviews, and reports from one dashboard.

## Q2. What problem does it solve?

It reduces manual recruitment work such as reading JDs, tracking candidates, sending messages, scheduling interviews, and managing candidate status.

## Q3. Which technology is used?

The backend uses Python FastAPI, database uses SQLAlchemy with SQLite/PostgreSQL support, and the dashboard uses HTML templates.

## Q4. How is AI used?

AI support is used for job-description analysis, candidate-related messages, conversation handling, and daily planning. The system also has rule-based fallback if AI is unavailable.

## Q5. How are candidates scored?

Candidates are scored out of 100 using skills, experience, salary, location, and role fit.

## Q6. How does WhatsApp work?

The system stores WhatsApp messages in a queue. A separate WhatsApp bridge reads the queue and sends messages.

## Q7. Is the system secure?

Yes. It has login, password hashing, signed session cookies, role-based access, bridge secret, and cron secret.

## Q8. What database tables are important?

Important tables are jobs, candidates, shortlist, shortlist_status_history, outreach_log, interviews, users, resume_docs, wa_queue, and error_log.

## Q9. What is the main advantage?

The main advantage is that HR can manage the complete recruitment process in one system instead of using many manual tools.

## Q10. What is future scope?

Future scope includes mobile app, advanced analytics, real SMS/call integration, multi-company support, and candidate self-service portal.

## Q11. How does the candidate status history logging work?

When a candidate's pipeline status changes (either manually by a recruiter or automatically by webhooks/system triggers), an event listener catches the transition at the database level. It records the old status, new status, change timestamp, who made the change (actor), and why (reason) in the `shortlist_status_history` table.

## Q12. Why did you use SQLAlchemy database listeners instead of writing logging code in every API router?

By using database-level listeners (`after_insert` and `before_update` event hooks), the audit trail is completely bulletproof. No matter which API route, script, or automated background worker updates a candidate's status, the log is automatically created. This keeps code DRY (Don't Repeat Yourself) and prevents missing any status transitions.

## Q13. How does the WhatsApp Outreach Just-in-Time Validation prevent sending stale messages?

The system uses a **Just-in-Time (JIT) validation gate** at the poll endpoint (`GET /wa/poll`). When messages are queued in `wa_queue`, they are stamped with the originating `job_id` and `candidate_id`. Right before the WhatsApp bridge polls a pending message to send it, the server queries the database to check:
1. Is the job still **open and active** (not closed, paused, or draft)?
2. Is the candidate still in a **valid pipeline state** (not rejected, hired, or withdrawn)?

If the job was closed/paused or the candidate rejected in the meantime, the message status is automatically changed to `CANCELLED` and it is skipped. This prevents sending stale or irrelevant messages to candidates.



