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
    m = re.search(
        r"\b(?:my\s+age\s+is\s*|age\s*(?:is|:|\-)?\s*|i\s*am\s*)(1[6-9]|[2-5]\d|60)\b"
        r"|\b(1[6-9]|[2-5]\d|60)\s*(?:years?\s*old|yrs?\s*old)\b",
        t,
    )
    if m:
        out["age"] = int(next(g for g in m.groups() if g))

    if any(w in t for w in ("ichchhapor", "surat", "location", "pal rto", "auro")):
        if any(w in t for w in ("comfortable", "ok", "okay", "yes", "fine", "ready", "agree")):
            out["location_comfort"] = "Yes"
        elif any(w in t for w in ("not comfortable", "cannot", "can't", "far", "not possible")):
            out["location_comfort"] = "No"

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


def details_request_message() -> str:
    return (
        "Thank you for your interest. Kindly share the following details and your updated resume:\n\n"
        "Full Name:\n"
        "Designation:\n"
        "Total Experience:\n"
        "Current Company Name:\n"
        "Current Salary:\n"
        "Expected Salary:\n"
        "Notice Period / Joining Period:\n"
        "Reason for Job Change:\n"
        "Current Location / City:\n\n"
        "Our job location is at Ichchapore, near Auro University, Surat. Are you comfortable with this job location?"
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

    # Address / location / directions question — share it freely (face-to-face interview).
    if any(w in text for w in ("address", "where is", "location of", "how to reach",
                               "how do i reach", "directions", "office located", "map")):
        from app.config import get_settings
        _s = get_settings()
        return (
            f"Sure, {first}! 📍 Our office (face-to-face interview venue) is:\n\n"
            f"{_s.office_address}\n\n🗺️ Map: {_s.office_maps_url}\n\n"
            f"Contact person: {_s.hr_contact_name}. Do let me know if you need anything else!",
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
    screening = details_request_message()

    if intent == "SALARY_QUERY" and not asked:
        collected["_asked"] = True
        collected["_asks"] = asks + 1
        return (
            f"Happy to help, {first}! 💰 For the *{title}* role, the salary is: {salary_info}. "
            f"The final offer depends on your experience and how the interview goes.\n\n{screening}",
            "ask_info", collected, False,
        )

    if not asked:
        collected["_asked"] = True
        collected["_asks"] = asks + 1
        return (
            screening,
            "ask_info", collected, False,
        )

    # Already screened once. Only schedule if the required document fields exist.
    if have_core:
        return (
            f"Thank you, {first} — that's really helpful! 🙌 Based on this you look like a "
            f"strong fit for the *{title}* role, so let's set up a short interview.",
            "schedule", collected, False,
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
            candidate, job, collected, intent, salary_info, new_text, first=first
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
    prompt = f"""You are the WhatsApp recruiting assistant for {job.company or 'K. Girdharlal International'}, \
a diamond manufacturer in Surat. You are chatting with {who} about the \
*{job.title}* role (location: {job.location or 'Surat'}; salary: {salary_info}).

Interviews are held FACE-TO-FACE at our office. Office details (share these freely whenever a \
candidate asks where we are, the address, or how to reach us — never withhold the address or say \
you'll share it "once confirmed"):
• Office: {_s.office_address}
• Google Maps: {_s.office_maps_url}
• Contact person: {_s.hr_contact_name}

Candidate source context: {source_context}

You behave like a real HR recruiter — warm, professional, and you SCREEN before scheduling.

Your flow, in order:
1. Be warm, brief (WhatsApp style, under 110 words), human. {name_rule}
2. Answer any question they ask using the role and office facts above. If they ask for the
   address / location / directions, give the full office address AND the Google Maps link above.
3. Before scheduling an interview, make sure you have these screening details:
   full name, designation, total experience, current company, current salary, expected salary,
   notice/joining period, joining month, reason for job change, current city, age, and comfort
   with the Ichchhapor, Surat job location. Ask for whatever is missing.
   Do NOT offer interview slots until you have them.
4. Once you have those details (or they're clearly already provided), move to scheduling.
5. If the candidate says they did NOT apply, or asks how we got their number:
   - If they are an outbound candidate (source is {source_val}), explain politely that we found their profile on {source_label} because of their background in {getattr(candidate, 'current_role', None) or 'professional field'} and wanted to check if they are open to new opportunities.
   - Do NOT set needs_human=true for this natural question. Invite them to proceed if interested.
   - Set action to "ask_info" (or "answer") and do NOT escalate unless they are angry or complain.
6. If the message is confusing, emotional, a complaint, or something you shouldn't answer — set needs_human true, choose action "answer", and reply gently that a colleague will follow up. Never push scheduling in that case.

Choose an action:
- "ask_info"  : still missing screening details → ask for them (most common early on)
- "schedule"  : you have the screening details → encourage the interview (slots are added automatically)
- "answer"    : answering a question, handling confusion/objection, or general chat — not ready to schedule
- "close"     : they declined or withdrew

What we already know (do NOT ask again): {json.dumps({k: v for k, v in collected.items() if not k.startswith('_')}) or '(nothing yet)'}

Conversation so far:
{_format_history(history)}

Candidate's new message:
"{new_text}"

Return ONLY valid JSON:
{{
  "intent": "<INTERESTED|NOT_INTERESTED|SALARY_QUERY|SCHEDULE_QUERY|MORE_INFO|WITHDRAWAL|GENERAL>",
  "action": "<ask_info|schedule|answer|close>",
  "reply": "<your WhatsApp reply, plain text>",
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

    missing_after_ai = required_detail_fields(merged)
    if action == "schedule" and missing_after_ai:
        missing = "\n".join(f"- {field}" for field in missing_after_ai[:8])
        action = "ask_info"
        result["reply"] = (
            f"Thank you, {first}. Before we confirm the next step, kindly share:\n\n"
            f"{missing}\n\nOnce we have these details, we will review your profile accordingly."
        )

    logger.info("Conversation agent (%s): candidate=%s intent=%s action=%s",
                llm_provider(), candidate.name, result.get("intent"), action)
    return {
        "intent": result.get("intent", "GENERAL"),
        "reply": result.get("reply", ""),
        "action": action,
        "collected": merged,
        "needs_human": bool(result.get("needs_human", False)),
    }
