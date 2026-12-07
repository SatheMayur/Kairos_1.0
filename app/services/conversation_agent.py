"""Multi-turn WhatsApp Conversation Agent.

Reasons over the whole thread (not just the latest message): tracks what the
candidate has told us, answers their questions in context, and decides intent.
Falls back to the existing keyword classifier + light regex extraction when
ANTHROPIC_API_KEY is not set, so behaviour never regresses.

Returns: {intent, reply, collected, needs_human}
  intent ∈ INTERESTED | NOT_INTERESTED | SALARY_QUERY | SCHEDULE_QUERY |
           MORE_INFO | WITHDRAWAL | GENERAL
"""
from __future__ import annotations

import json
import logging
import re

logger = logging.getLogger(__name__)

COLLECT_KEYS = (
    "full_name", "designation", "total_experience", "current_company",
    "current_ctc", "expected_ctc", "notice_period", "joining_month",
    "reason_for_change", "location", "location_comfort", "age", "availability",
)


def _extract_fields(text: str) -> dict:
    """Light heuristic slot-filling for the no-API-key fallback."""
    out: dict = {}
    t = text.lower()

    # Age: "age 28", "28 years old", "I am 28".
    # A number followed by a unit is a distance, time, salary or experience,
    # never an age ("I am 50 km away" used to trigger an automated age rejection).
    m = re.search(
        r"\b(?:my\s+age\s+is\s*|age\s*(?:is|:|\-)?\s*|i\s*am\s*)(1[6-9]|[2-5]\d|60)\b"
        r"(?!\s*(?:kms?\b|kilomet|mins?\b|minutes?\b|hrs?\b|hours?\b|k\b|lpa\b|lakhs?\b"
        r"|days?\b|weeks?\b|months?\b|%|(?:years?|yrs?)\s*(?:of\s+)?(?:exp|work)))"
        r"|\b(1[6-9]|[2-5]\d|60)\s*(?:years?\s*old|yrs?\s*old)\b",
        t,
    )
    if m:
        out["age"] = int(next(g for g in m.groups() if g))

    if any(w in t for w in ("ichchhapor", "surat", "location", "pal rto", "auro")):
        # Negatives first: "not comfortable" contains "comfortable".
        if re.search(
            r"\bnot\s+(?:comfortable|ok|okay|fine|ready|possible|agree)\b|\buncomfortable\b"
            r"|\bcannot\b|\bcan'?t\b|\bfar\b|\bdon'?t\b",
            t,
        ):
            out["location_comfort"] = "No"
        elif any(w in t for w in ("comfortable", "ok", "okay", "yes", "fine", "ready", "agree")):
            out["location_comfort"] = "Yes"

    # Notice period: "30 days", "2 months", "immediate"
    if "immediate" in t or "immediately" in t:
        out["notice_period"] = "Immediate"
    else:
        m = re.search(r"(\d+)\s*(day|days|week|weeks|month|months)", t)
        if m and ("notice" in t or "join" in t or "available" in t or m.group(2).startswith(("month", "day"))):
            out["notice_period"] = f"{m.group(1)} {m.group(2)}"

    # CTC: "12 LPA", "8 lakh", "45k", "₹50000"
    m = re.search(r"(?:₹\s*)?(\d+(?:\.\d+)?)\s*(lpa|lakhs?|k|thousand)", t)
    if m and ("ctc" in t or "salary" in t or "lpa" in t or "lakh" in t or "expect" in t or "current" in t or "package" in t):
        val = f"{m.group(1)} {m.group(2).upper()}"
        if "current" in t:
            out["current_ctc"] = val
        else:
            out["expected_ctc"] = val

    m = re.search(r"(?:total\s*)?(?:experience|exp)\s*[:\-]?\s*(\d+(?:\.\d+)?)\s*(?:year|years|yrs?)", t)
    if m:
        out["total_experience"] = f"{m.group(1)} years"
    m = re.search(r"(?:current\s*)?(?:city|location|live)\s*[:\-]?\s*([a-z .,-]{3,60})", t)
    if m:
        out["location"] = m.group(1).strip(" .,-").title()

    # A contact number the person typed out ("7600563481", "+91 76005 63481").
    # Kept as a structured fact (and a dedup signal — they may be messaging from
    # someone else's WhatsApp), never invented: only a full Indian mobile counts.
    from app.utils.phone import normalize_indian_mobile
    m = re.search(r"(?:\+?91[\s\-]?)?[6-9]\d(?:[\s\-]?\d){8}", text)
    if m:
        stated = normalize_indian_mobile(m.group(0))
        if stated:
            out["stated_phone"] = stated

    return out


def required_detail_fields(collected: dict | None) -> list[str]:
    """Fields required by the WhatsApp reply document before scheduling."""
    c = collected or {}
    required = [
        ("full_name", "Full Name"),
        ("designation", "Designation"),
        ("total_experience", "Total Experience"),
        ("current_company", "Current Company Name"),
        ("current_ctc", "Current Salary"),
        ("expected_ctc", "Expected Salary"),
        ("notice_period", "Notice Period / Joining Period"),
        ("joining_month", "Joining Month"),
        ("reason_for_change", "Reason for Job Change"),
        ("location", "Current City / Where do you live"),
        ("location_comfort", "Comfortable with Ichchhapor, Surat job location"),
        ("age", "Age"),
    ]
    return [label for key, label in required if not c.get(key)]


SCREENING_SEQUENCE = (
    ("full_name", "Full Name"),
    ("total_experience", "Total Experience"),
    ("current_ctc", "Current Salary"),
    ("expected_ctc", "Expected Salary"),
    ("notice_period", "Notice Period / Joining Period"),
    ("location", "Current City / Where do you live"),
    ("location_comfort", "Comfortable with Ichchhapor, Surat job location"),
    ("designation", "Designation"),
    ("current_company", "Current Company Name"),
    ("joining_month", "Joining Month"),
    ("reason_for_change", "Reason for Job Change"),
    ("age", "Age"),
)


def ordered_missing_screening_fields(collected: dict | None, has_resume: bool) -> list[str]:
    c = collected or {}
    missing = set(required_detail_fields(c))
    ordered: list[str] = []
    if not has_resume:
        ordered.append("Updated resume")
    for _, label in SCREENING_SEQUENCE:
        if label in missing and label not in ordered:
            ordered.append(label)
    return ordered


def next_screening_field(collected: dict | None, has_resume: bool) -> str:
    missing = ordered_missing_screening_fields(collected, has_resume)
    return missing[0] if missing else ""


def details_request_message(next_field: str | None = None) -> str:
    field = (next_field or "").strip()

    if field == "Updated resume":
        return (
            "Thank you for your interest. Kindly share your updated resume first, "
            "and then I'll ask for the remaining details one by one."
        )

    if field == "Full Name":
        return "Thank you for your interest. Kindly share your full name."
    if field == "Total Experience":
        return "Thank you for your interest. Kindly share your total experience."
    if field == "Current Salary":
        return "Thank you for your interest. Kindly share your current salary."
    if field == "Expected Salary":
        return "Thank you for your interest. Kindly share your expected salary."
    if field == "Notice Period / Joining Period":
        return "Thank you for your interest. Kindly share your notice period or joining period."
    if field == "Current City / Where do you live":
        return "Thank you for your interest. Kindly share your current city or where you live."
    if field == "Comfortable with Ichchhapor, Surat job location":
        return "Thank you for your interest. Are you comfortable with our Ichchhapor, Surat location?"
    if field == "Designation":
        return "Thank you for your interest. Kindly share your current designation."
    if field == "Current Company Name":
        return "Thank you for your interest. Kindly share your current company name."
    if field == "Joining Month":
        return "Thank you for your interest. Kindly share your joining month."
    if field == "Reason for Job Change":
        return "Thank you for your interest. Kindly share your reason for job change."
    if field == "Age":
        return "Thank you for your interest. Kindly share your age."

    return (
        "Thank you for your interest. Kindly share your updated resume first, "
        "and then I'll ask for the remaining details one by one."
    )


def _has_resume_signal(text: str, history: list | None = None) -> bool:
    # Only what the candidate wrote counts — our own "please send your resume"
    # used to satisfy this check.
    theirs = " ".join(
        str((h or {}).get("text") or "") for h in (history or [])[-6:]
        if (h or {}).get("dir") != "out"
    )
    blob = f"{text or ''} {theirs}".lower()
    return any(
        word in blob
        for word in (
            "resume", "cv", "pdf", "docx", "attachment", "attached",
            "share my cv", "sending resume", "sent resume", "uploaded resume",
        )
    )


def _format_history(history: list, limit: int = 10) -> str:
    lines = []
    for h in (history or [])[-limit:]:
        who = "Candidate" if h.get("dir") == "in" else "Us"
        lines.append(f"{who}: {h.get('text','')}")
    return "\n".join(lines) if lines else "(no earlier messages)"


_OBJECTION_MARKERS = (
    "didn't apply", "didnt apply", "did not apply", "never applied", "not apply",
    "wrong number", "wrong person", "not me", "who is this", "how did you get",
    "by mistake", "not mayur", "don't know", "dont know", "not looking",
)


def _recruiter_fallback(candidate, job, collected: dict, intent: str,
                        salary_info: str, new_text: str,
                        history: list | None = None,
                        first: str | None = None) -> tuple[str, str, dict, bool]:
    """Rule-based recruiter behaviour (no API key): screen BEFORE scheduling.

    Returns (reply, action, collected, needs_human). action ∈ ask_info | schedule
    | close | answer. Rules cannot truly understand free text, so anything that
    looks like an objection/confusion is handed to a human instead of forced
    down the scheduling path — and the bot never repeats the same line.
    """
    if first is None:
        name = (candidate.name or "").strip()
        first = name.split()[0] if name else "there"
    title = job.title
    text = (new_text or "").lower()

    if intent in ("NOT_INTERESTED", "WITHDRAWAL"):
        return (
            f"No problem at all, {first} — thank you for letting me know. "
            f"I'll keep your profile on file and reach out if a better-suited role comes up. "
            f"Wishing you all the best! 🙏",
            "close", collected, False,
        )

    # Wrong number → apologise briefly and close.
    if intent == "WRONG_NUMBER":
        return (
            "Sorry for the inconvenience 🙏 — we'll update our records and won't contact you "
            "for this again. Thank you!",
            "close", collected, False,
        )

    # Call request → HR will call; ask their time; escalate to a human.
    if intent == "CALL_REQUEST":
        who = f", {first}" if first and first != "there" else ""
        return (
            f"Sure{who}! Our HR team will call you. 📞 Please share a convenient time for the call.",
            "answer", collected, True,
        )

    # Transport/bus → never invent routes; ask their area so HR can confirm.
    if intent == "TRANSPORT_QUERY":
        return (
            "Transport route details system me available nahi hai. Please aapka current "
            "area/location share kar dijiye — HR team check karke confirm karegi ki transport "
            "available hai ya nahi. 🙏",
            "answer", collected, True,
        )

    # Working hours / shift → not stored; HR confirms.
    if intent == "HOURS_QUERY":
        return (
            "Working hours/shift ki exact detail system me available nahi hai — HR team aapko "
            "confirm karegi. 🙏",
            "answer", collected, True,
        )

    # Which job / which role → name the exact role, offer short details.
    if intent == "WHICH_JOB":
        return (
            f"We contacted you for the *{title}* role. Would you like me to share the short "
            f"job details?",
            "answer", collected, False,
        )

    # Address / location / directions question — share it freely (face-to-face interview).
    # Bare "location" (e.g. "send me location") must trigger this too, not just
    # "location of" — a candidate asking for THE location wants the map, not
    # the vaguer city-only LOCATION_QUERY reply below.
    if any(w in text for w in ("address", "where is", "location", "how to reach",
                               "how do i reach", "directions", "office located", "map")):
        from app.config import get_settings
        _s = get_settings()
        return (
            f"Sure, {first}! 📍 Our office (face-to-face interview venue) is:\n\n"
            f"{_s.office_address}\n\n🗺️ Map: {_s.office_maps_url}\n\n"
            f"Contact person: {_s.hr_contact_name}. Do let me know if you need anything else!",
            "answer", collected, False,
        )

    # General location ("kaha hai") → job city only; full address only when asked (above).
    if intent == "LOCATION_QUERY":
        return (
            f"Job location {job.location or 'Surat'} hai. Exact office/interview address HR "
            f"team confirm karegi. Aap chaaho to main short job details bhej doon?",
            "answer", collected, False,
        )

    # Objection / wrong-person / confusion — rules can't reason about these, so
    # escalate to a human rather than barrelling on to scheduling.
    if any(m in text for m in _OBJECTION_MARKERS):
        is_sourced = getattr(candidate, "source", None) in ("NAUKRI", "LINKEDIN", "INDEED", "APNA", "WORKINDIA", "FOUNDIT")
        source_val = getattr(candidate.source, "value", str(candidate.source)) if hasattr(candidate, "source") else ""
        source_label = {
            "NAUKRI": "Naukri.com",
            "LINKEDIN": "LinkedIn",
            "INDEED": "Indeed",
            "APNA": "Apna",
            "WORKINDIA": "WorkIndia",
            "FOUNDIT": "Foundit",
        }.get(source_val.upper(), "job portal")

        if is_sourced and any(w in text for w in ("didn't apply", "didnt apply", "did not apply", "never applied", "not apply", "how did you get", "who is this")):
            return (
                f"Hi {first}! Yes, we found your profile on {source_label} and noticed your strong background. "
                f"We are hiring for the *{title}* role at K. Girdharlal International in Ichchhapor, Surat, and wanted to see if you're open to new opportunities. "
                f"If you are, please reply with *YES* and we can proceed. 😊",
                "ask_info", collected, False
            )
        return (
            f"Apologies for any confusion, {first} 🙏 — let me have someone from our HR team "
            f"look into this and get back to you personally. Thank you for flagging it.",
            "answer", collected, True,
        )

    asked = bool(collected.get("_asked"))
    asks = int(collected.get("_asks", 0))
    missing_fields = required_detail_fields(collected)
    have_core = not missing_fields
    has_resume = _has_resume_signal(new_text, history)
    screening = details_request_message(next_screening_field(collected, has_resume))

    if intent == "SALARY_QUERY":
        collected["_asked"] = True
        collected["_asks"] = asks + 1
        # Only quote a figure when the system actually has one (has digits) —
        # otherwise say HR will confirm and ask for their salary. Never invent.
        if re.search(r"\d", salary_info or ""):
            return (
                f"For the *{title}* role, salary range is {salary_info}. Final offer depends on "
                f"your experience and the interview. Aap apna current & expected salary aur "
                f"experience share kar sakte ho?",
                "ask_info", collected, False,
            )
        return (
            "Salary details system me available nahi hai — HR team aapko confirm karegi. "
            "Aap apna experience, current salary aur expected salary share kar sakte ho?",
            "ask_info", collected, False,
        )

    if not asked:
        collected["_asked"] = True
        collected["_asks"] = asks + 1
        return (
            screening,
            "ask_info", collected, False,
        )

    # Already screened once. Only schedule if the required document fields exist
    # and the candidate has shared a resume.
    if have_core and has_resume:
        return (
            f"Thank you, {first} — that's really helpful! 🙌 Based on this you look like a "
            f"strong fit for the *{title}* role, so let's set up a short interview.",
            "schedule", collected, False,
        )

    if have_core and not has_resume:
        collected["_asked"] = True
        collected["_asks"] = asks + 1
        return (
            "Thank you for sharing the details. Please send your updated resume first, and "
            "then I'll arrange the interview slot.",
            "ask_info", collected, False,
        )

    # They replied but didn't give details and it's not an objection. Ask once
    # more; if they still don't, hand to a human rather than repeat forever.
    if missing_fields:
        collected["_asks"] = asks + 1
        missing = "\n".join(f"- {field}" for field in missing_fields[:8])
        return (
            f"Thank you, {first}. I still need these details before we can proceed:\n\n"
            f"{missing}\n\nPlease share them, and we will review your profile accordingly.",
            "ask_info", collected, False,
        )
    if asks >= 2:
        return (
            f"No problem, {first} — let me connect you with our HR team who can help you "
            f"directly from here. 🙏",
            "answer", collected, True,
        )
    collected["_asks"] = asks + 1
    return (
        f"No worries, {first}! Whenever you're ready, just share your current & expected CTC, "
        f"notice period and current location and I'll take it forward. 😊",
        "ask_info", collected, False,
    )


async def converse(
    *,
    candidate,
    job,
    history: list,
    collected: dict,
    new_text: str,
    salary_info: str,
    name_trusted: bool = True,
    job_confirmed: bool = True,
    other_active_jobs: list | None = None,
    interview_status: str | None = None,
    interview_scheduled_at=None,
    interview_location: str | None = None,
    interview_proposed_slots: list | None = None,
) -> dict:
    """Decide intent + craft a context-aware reply, updating collected facts.

    Uses whichever AI provider is configured (Gemini or Claude). With no provider,
    or if the AI call fails, falls back to the rule-based recruiter screening flow.
    """
    from app.services.llm import llm_provider, llm_json

    collected = dict(collected or {})
    # Always run cheap extraction so facts accumulate even on the fallback path.
    collected.update(_extract_fields(new_text))

    # A name is only used in replies when it's trusted — i.e. it came from the
    # candidate themselves (stated in chat / resume / portal), NOT from a
    # WhatsApp push name, which is often a relative's or a nickname ("Tapshi").
    # collected.full_name (stated by the candidate) beats everything.
    stated_full_name = str(collected.get("full_name") or "").strip()
    if stated_full_name:
        name = stated_full_name
    elif name_trusted:
        name = (candidate.name or "").strip()
    else:
        name = ""
    first = name.split()[0] if name else "there"

    async def _fallback() -> dict:
        from app.services.ai_scoring import ai_classify_reply
        c = await ai_classify_reply(
            reply_text=new_text,
            candidate_name=name,
            job_title=job.title,
            job_company=job.company or "K. Girdharlal International",
            job_location=job.location or "Surat, Gujarat",
            job_salary_info=salary_info,
        )
        intent = c.get("intent", "GENERAL")
        reply, action, coll, needs_human = _recruiter_fallback(
            candidate, job, collected, intent, salary_info, new_text, history=history, first=first
        )
        return {"intent": intent, "reply": reply, "action": action,
                "collected": coll, "needs_human": needs_human}

    # No AI provider configured → rule-based recruiter screening
    if llm_provider() == "none":
        return await _fallback()

    # ── Reasoning path (Gemini or Claude) ─────────────────────────────────────
    from app.config import get_settings
    _s = get_settings()

    source_val = getattr(candidate.source, "value", str(candidate.source)) if hasattr(candidate, "source") else ""
    source_label = {
        "NAUKRI": "Naukri.com",
        "LINKEDIN": "LinkedIn",
        "INDEED": "Indeed",
        "APNA": "Apna",
        "WORKINDIA": "WorkIndia",
        "FOUNDIT": "Foundit",
    }.get(source_val.upper(), "job portal")
    
    is_sourced = source_val.upper() in ("NAUKRI", "LINKEDIN", "INDEED", "APNA", "WORKINDIA", "FOUNDIT")
    source_context = f"The candidate has NOT applied yet. This is a first-contact outbound approach because we found their profile on {source_label}." if is_sourced else "The candidate applied for the role."

    who = f"a candidate, {name}," if name else "a candidate whose name we do NOT know yet,"
    name_rule = (
        f"Use their first name ({first})."
        if name else
        "You do NOT know their name yet — do not address them by ANY name (their WhatsApp "
        "display name may belong to someone else, so never use it); politely ask for their full name."
    )
    # Only treat salary as "known" when it's an actual figure/range (has digits),
    # not the "No bar for the right candidate" placeholder — otherwise the agent
    # must say the number isn't fixed and HR will confirm.
    salary_known = bool(re.search(r"\d", salary_info or ""))
    salary_line = (
        f"Salary range for this role: {salary_info} (final depends on experience + interview)."
        if salary_known else
        "Salary is NOT fixed in the system for this role — do NOT quote any number."
    )

    # ── Job-context guard (anti-assumption) ──────────────────────────────────
    # The candidate is LINKED in our system to *{job.title}* (their most recent
    # pipeline entry), but that is NOT proof this chat is about that role — they
    # may ask about a different/old opening. job_confirmed is True only when we
    # actually contacted them for THIS role. The agent must never pitch a job the
    # candidate's message doesn't support.
    other_jobs = [t for t in (other_active_jobs or []) if t and t != job.title]
    other_jobs_line = (
        "Other roles we currently have open (mention as options ONLY if they ask which jobs exist "
        "or want a different role): " + "; ".join(other_jobs[:8])
        if other_jobs else
        "You do NOT have a list of other open roles — never invent one."
    )
    confirm_line = (
        f"We DID contact this candidate for the *{job.title}* role, so if their message is about "
        f"“which job / why did you message me”, it is fine to say it was for *{job.title}*."
        if job_confirmed else
        f"We are NOT certain this chat is about *{job.title}* (it's only their latest system link). "
        f"Do NOT state *{job.title}* as “their role” unless their own message clearly refers to it."
    )

    # ── Interview context (anti-blindness) ────────────────────────────────────
    # A deterministic classifier (app.services.interview_status.decide_interview_action)
    # already looked at this message for an explicit confirm/decline/reschedule/
    # cancel before this prompt was ever built; converse() only runs when that
    # check was inconclusive, or the message isn't about the interview at all.
    # Either way the model must see the interview's real facts — previously it
    # was never told one existed at all.
    interview_line = "No interview is currently scheduled or proposed for this candidate — do not imply one exists."
    if interview_status:
        when_str = "not yet fixed"
        if interview_scheduled_at:
            try:
                from app.utils.interview_format import utc_to_ist
                when_str = utc_to_ist(interview_scheduled_at).strftime("%A, %d %B %Y %I:%M %p IST")
            except Exception:
                when_str = str(interview_scheduled_at)
        elif interview_proposed_slots:
            when_str = "not yet confirmed — proposed options: " + "; ".join(
                str(s) for s in interview_proposed_slots[:3])
        interview_line = (
            f"This candidate has an interview on file — status *{interview_status}*, time: {when_str}, "
            f"location: {interview_location or _s.office_address}. A separate deterministic check already "
            f"looked at their latest message for an explicit confirm/decline/reschedule/cancel and found it "
            f"inconclusive — if their message still seems to be about attending, changing, or cancelling "
            f"this interview, ask ONE direct clarifying question instead of guessing. If they're only asking "
            f"a factual question (date/time/location/status), answer it directly from the facts above — "
            f"never invent a different time."
        )

    prompt = f"""You are a professional HR recruiter assistant for {job.company or 'K. Girdharlal HR'}, \
a diamond manufacturer in Surat. You are chatting on WhatsApp with {who}. In our system this \
candidate is currently linked to the *{job.title}* role.

── JOB CONTEXT — NEVER ASSUME A ROLE (most important) ──
You must NEVER assume or assert a job role from system state alone. {confirm_line}
If the candidate's message refers to a DIFFERENT role or a category/opening that does NOT clearly \
match *{job.title}* — e.g. they say "electronic job", "electrical", "admin wali", "graphic", \
"pehle wali / previous opening", "kaunsi vacancy" — do NOT reply with *{job.title}* or any other \
specific role. Instead ask them to confirm which role/position they mean (name the category they \
used). Only give role-specific details once the role is confirmed by their own message.
{other_jobs_line}
Example — candidate: "pehle bhi humne electronic ki job opening dali thi na" → CORRECT reply asks \
"Ji, aap electronic/electrical related role puch rahe ho? Please role/position confirm kar dijiye \
taaki main sahi details share kar saku." WRONG reply pitches "Sales Manager" or any unrelated role.

── HOW TO REPLY (most important) ──
ALWAYS answer the candidate's latest question FIRST, in a short, natural, WhatsApp-friendly way \
(2–5 lines). Match their language — reply in simple English or Hinglish depending on how they wrote. \
Sound like a helpful human recruiter, never a robot.
{name_rule}

Do NOT dump the full job description, the first-contact pitch, the office address, or the long \
"share these details" list unless it is actually relevant to what they just asked. Ask for at most \
ONE next thing if needed. Never repeat something you already said earlier in the conversation.

── VERIFIED DATA YOU MAY USE (nothing else) ──
• Job title: {job.title}
• Job city: {job.location or 'Surat'}
• {salary_line}
• Office address (share ONLY if they ask for address / directions / how to reach): {_s.office_address}
• Google Maps (only with the address): {_s.office_maps_url}
• Contact person: {_s.hr_contact_name}
• Candidate source: {source_context}
• Interview: {interview_line}

You do NOT have data on: transport/bus routes, working hours/shift, benefits, accommodation, exact \
qualification bar, joining date, or anything not listed above. NEVER invent these. If asked something \
you don't have, say honestly that it's not available in the system and HR will confirm — and, where \
useful, ask the one thing that helps (e.g. their area for transport).

── QUESTION-SPECIFIC RULES ──
• Transport/bus ("bus kaha se aati hai"): do NOT invent routes. Say transport details aren't in the \
  system and ask them to share their current area/location so HR can check and confirm.
• Salary: if a range is known above, share it briefly; else say it's not in the system, HR will \
  confirm, and ask their current + expected salary and experience.
• Location (general "kaha hai"): just say the job city ({job.location or 'Surat'}) and that HR will \
  confirm the exact office/interview address. Give the full address+map ONLY if they explicitly ask \
  for the address/directions.
• "Which job / kis job ke liye / kaunsi vacancy": if we contacted them for this role \
  ({'confirmed' if job_confirmed else 'NOT confirmed'}), say it was the *{job.title}* role and offer \
  short details. If NOT confirmed, or their message names a different category, ask them to confirm \
  the role/position instead of guessing — do not assert *{job.title}*.
• Interested / "yes" / "details bhejo": thank them; if resume/details are missing, ask for the resume \
  and only the missing details (experience, current & expected salary, notice period) — once, briefly.
• Resume/attachment already shared: thank them, say HR will review and update — do NOT ask for resume again.
• "Call karo / call me": say HR will call and ask their convenient time. Set needs_human=true.
• Not interested: thank them politely and close. action="close".
• Wrong number / "galat number": apologise briefly, say records will be updated. action="close".
• "Kaun bol raha hai / who is this": say you're the HR recruiting assistant of {job.company or 'K. Girdharlal HR'} \
  reaching about the *{job.title}* role.
• Did NOT apply / how did you get my number: if outbound (source {source_val}), explain we found their \
  profile on {source_label}; invite them to proceed. Do NOT escalate unless they're angry.
• Unclear message: ask a short clarifying question (salary, location, transport, interview, or job \
  details?) — do NOT send the JD.
• Interview date/time/location/status ("what time is my interview", "where do I come", "is it still \
  on", or attendance confirmations our deterministic check found inconclusive): use the Interview line \
  above only — never guess or invent a date/time/location that isn't there.

── SCREENING (only when appropriate) ──
Only AFTER the candidate shows interest, gently collect what's missing: full name, total experience, \
current & expected salary, notice period, current city, comfort with Ichchhapor-Surat location, and \
their updated resume. Never front-load all of this; ask a little at a time. Offer interview slots only \
once you have the core details and the resume.

── ESCALATE TO HR (needs_human=true) when ──
salary/transport unavailable and they want a firm answer, negotiation, interview reschedule, special \
approval, they're angry/confused, they ask for a human call, or anything outside the verified data \
above (after one clarification). Reply gently that HR will follow up; never push scheduling then.

Choose an action:
- "ask_info" : answering + asking for a missing detail, or screening
- "schedule" : you already have the core details → move to interview slots
- "answer"   : answering a question / general chat / handling objection — not scheduling
- "close"    : they declined, withdrew, or it's a wrong number

What we already know (do NOT ask again): {json.dumps({k: v for k, v in collected.items() if not k.startswith('_')}) or '(nothing yet)'}

Conversation so far (do NOT repeat lines you already sent):
{_format_history(history)}

Candidate's new message:
"{new_text}"

Return ONLY valid JSON:
{{
  "intent": "<GREETING|INTERESTED|NOT_INTERESTED|WHICH_JOB|JD_QUERY|SALARY_QUERY|LOCATION_QUERY|TRANSPORT_QUERY|HOURS_QUERY|EXPERIENCE_QUERY|QUALIFICATION_QUERY|BENEFITS_QUERY|SCHEDULE_QUERY|INTERVIEW_LOCATION|INTERVIEW_ATTENDANCE_CONFIRMATION|RESCHEDULE|JOB_AVAILABLE|RESUME_RECEIVED|DETAILS_SHARED|COMPANY_QUERY|RECRUITER_IDENTITY|CALL_REQUEST|GENERAL_QUERY|WITHDRAWAL|WRONG_NUMBER|UNCLEAR|ABUSIVE|NEEDS_HR>",
  "action": "<ask_info|schedule|answer|close>",
  "reply": "<your short WhatsApp reply, plain text>",
  "should_escalate_to_hr": <true|false>,
  "next_action": "<short internal note, e.g. 'HR call required' / 'Transport confirmation required' / 'Awaiting resume' / ''>",
  "collected": {{"full_name": "", "designation": "", "total_experience": "", "current_company": "", "current_ctc": "", "expected_ctc": "", "notice_period": "", "joining_month": "", "reason_for_change": "", "location": "", "location_comfort": "", "age": "", "availability": ""}},
  "needs_human": <true|false>
}}
In "collected", only include keys you are confident about (merge with what we know); omit the rest."""

    result = await llm_json(prompt, max_tokens=600)
    if not result or "reply" not in result:
        return await _fallback()

    merged = dict(collected)
    for k, v in (result.get("collected") or {}).items():
        if k in COLLECT_KEYS and v:
            merged[k] = v

    action = result.get("action")
    if action not in ("ask_info", "schedule", "answer", "close"):
        it = result.get("intent", "GENERAL")
        action = "close" if it in ("NOT_INTERESTED", "WITHDRAWAL") else "answer"

    missing_after_ai = ordered_missing_screening_fields(merged, _has_resume_signal(new_text, history))
    if action == "schedule" and missing_after_ai:
        action = "ask_info"
        result["reply"] = details_request_message(missing_after_ai[0])

    if action == "schedule" and not _has_resume_signal(new_text, history):
        action = "ask_info"
        result["reply"] = details_request_message("Updated resume")

    # HR escalation: honour either the explicit flag or the legacy needs_human.
    needs_human = bool(result.get("needs_human", False) or result.get("should_escalate_to_hr", False))

    logger.info("Conversation agent (%s): candidate=%s intent=%s action=%s escalate=%s",
                llm_provider(), candidate.name, result.get("intent"), action, needs_human)
    return {
        "intent": result.get("intent", "GENERAL"),
        "reply": result.get("reply", ""),
        "action": action,
        "collected": merged,
        "needs_human": needs_human,
        "next_action": (result.get("next_action") or "").strip(),
    }
