"""AI-powered candidate scoring, outreach, reply classification, and day planning.

Routes every AI call through app.services.llm (Gemini or Claude — whichever key
is set), and falls back to rule-based logic when no provider is configured.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Optional

from app.models.candidate import Candidate
from app.models.job import Job
from app.services.llm import llm_provider, llm_json

logger = logging.getLogger(__name__)


def _clean_job_description(text: str | None) -> str:
    """Remove placeholder JD headings before the model sees the text."""
    raw = (text or "").strip()
    if not raw:
        return ""
    lines = [ln.rstrip() for ln in raw.splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    while lines and re.fullmatch(r"(job description|jd|description)\s*:?", lines[0].strip(), re.I):
        lines.pop(0)
        while lines and not lines[0].strip():
            lines.pop(0)
    return "\n".join(lines).strip()


async def ai_score_candidate(
    candidate: Candidate,
    job: Job,
) -> dict:
    """Score a candidate against a job using Claude AI.

    Returns dict with keys:
      score (0-10), decision, strengths, concerns, reasoning, personalized_opener
    Falls back gracefully to rule-based score if no AI provider is set.
    """
    if llm_provider() == "none":
        return {}  # caller uses rule-based fallback

    prompt = f"""You are an expert HR screener for K. Girdharlal International, a 40+ year diamond manufacturing company in Surat, India.

Evaluate this candidate for the job opening and return a JSON response.

JOB:
Title: {job.title}
Company: {job.company or 'K. Girdharlal International'}
Location: {job.location or 'Surat, Gujarat'}
Experience Required: {job.experience_min or 0}–{job.experience_max or 5} years
Skills Required: {', '.join(job.skills or [])}
Description: {(job.description or '')[:400]}

CANDIDATE:
Name: {candidate.name}
Current Role: {candidate.current_role or 'Unknown'}
Current Employer: {candidate.current_employer or 'Unknown'}
Experience: {candidate.experience_years or 'Unknown'} years
Location: {candidate.location or 'Unknown'}
Skills: {', '.join(candidate.skills or [])}
Expected Salary: ₹{int(candidate.expected_salary or 0):,}/month
Education: {candidate.education or 'Unknown'}

Score this candidate on a scale of 0-10 and decide:
- AUTO_SHORTLIST: score >= 7, strong match, worth contacting immediately
- MANUAL_REVIEW: score 5-6.9, possible match but needs review
- REJECT: score < 5, not a fit

Also write a 1-2 sentence personalized outreach opener referencing something specific about their profile.

RESPOND WITH ONLY VALID JSON:
{{
  "score": <float 0-10>,
  "decision": "<AUTO_SHORTLIST|MANUAL_REVIEW|REJECT>",
  "strengths": ["<strength1>", "<strength2>"],
  "concerns": ["<concern1>"],
  "reasoning": "<2-3 sentence explanation>",
  "personalized_opener": "<1-2 sentences referencing their specific background>"
}}"""

    result = await llm_json(prompt, max_tokens=600)
    if not result or "score" not in result:
        return {}  # caller uses rule-based fallback
    logger.info("AI score for %s: %.1f (%s)", candidate.name, result.get("score", 0), result.get("decision"))
    return result


async def ai_generate_outreach(
    candidate: Candidate,
    job: Job,
    channel: str = "EMAIL",
) -> tuple[str, str]:
    """Generate a personalized outreach subject + body using Claude AI.

    Returns (subject, body). Falls back to default template if no AI provider is set.
    """
    if llm_provider() == "none":
        return "", ""  # caller uses default template

    is_sourced = getattr(candidate, "source", None) in (
        "NAUKRI", "LINKEDIN", "INDEED", "APNA", "WORKINDIA", "FOUNDIT"
    )
    source_val = getattr(candidate.source, "value", str(candidate.source)) if hasattr(candidate, "source") else ""
    source_label = {
        "NAUKRI": "Naukri.com",
        "LINKEDIN": "LinkedIn",
        "INDEED": "Indeed",
        "APNA": "Apna",
        "WORKINDIA": "WorkIndia",
        "FOUNDIT": "Foundit",
    }.get(source_val.upper(), "job portal")

    channel_note = "email (professional tone)" if channel == "EMAIL" else "WhatsApp (conversational, friendly, under 120 words)"

    jd = _clean_job_description(job.raw_jd or job.description or "")
    if not jd:
        jd = (
            f"Opening: {job.title}\n"
            f"Location: {job.location or 'Ichchhapor, Surat'}\n"
            f"Experience: {job.experience_min or 1}-{job.experience_max or 3} years"
        )

    if is_sourced:
        source_context = f"The candidate has NOT applied yet. This is a first-contact outbound approach because we found their profile on {source_label}."
        rules_str = f"""Rules:
- You MUST include the Job Description in the message. Example structure:
  Greetings, HR Team here from K. Girdharlal International Pvt. Ltd.
  We are hiring for {job.title}.

  Job Description:
  {jd}

  If you are looking for a better opportunity, kindly share your updated resume.
- Mention that we found their profile on {source_label} because of their background as a {candidate.current_role or 'professional'}.
- Do NOT ask for screening details (CTC, notice period, location) yet in the first WhatsApp message. Keep it short and ask if they are open to new opportunities.
- Sign off as: HR Team | K. Girdharlal International
- For email: include a professional subject line."""
    else:
        source_context = "The candidate HAS applied for this job opening (inbound lead)."
        rules_str = f"""Rules:
- Acknowledge and thank them for their application for this position.
- You MUST include the Job Description:
  Job Description:
  {jd}
- Ask 3-4 screening questions (current CTC, expected CTC, notice period, location comfort).
- Sign off as: HR Team | K. Girdharlal International | Ph: 9033410606
- For email: include a professional subject line."""

    prompt = f"""Write a personalized {channel_note} outreach to this candidate for a job opening.

CONTEXT:
{source_context}

JOB:
Title: {job.title}
Company: {job.company or 'K. Girdharlal International'}
Location: {job.location or 'Surat, Gujarat'}
Salary info: No bar for right candidate
Experience Required: {job.experience_min or 1}-{job.experience_max or 3} yrs
Job Description (JD):
{jd}

CANDIDATE:
Name: {candidate.name}
Current Role: {candidate.current_role or ''} at {candidate.current_employer or ''}
Skills: {', '.join((candidate.skills or [])[:5])}
Experience: {candidate.experience_years or ''} years
Location: {candidate.location or ''}

{rules_str}

Return JSON only:
{{"subject": "<email subject or empty for WhatsApp>", "body": "<full message>"}}"""

    result = await llm_json(prompt, max_tokens=700)
    if not result:
        return "", ""
    return result.get("subject", ""), result.get("body", "")


async def ai_classify_reply(
    reply_text: str,
    candidate_name: str,
    job_title: str,
    job_company: str,
    job_location: str,
    job_salary_info: str,
) -> dict:
    """Classify a WhatsApp reply intent using Claude AI.

    Returns dict with keys:
      intent: INTERESTED | NOT_INTERESTED | SALARY_QUERY | SCHEDULE_QUERY |
              MORE_INFO | WITHDRAWAL | GENERAL
      confidence: 0.0-1.0
      auto_response: ready-to-send WhatsApp reply (plain language, under 120 words)
      needs_human: True if HR Team should review manually
    Falls back to keyword-based classification if no AI provider is set.
    """
    # Fast keyword fallback (no provider needed)
    text_lower = reply_text.lower().strip()

    # Explicit negatives — checked FIRST so "not interested" beats the "interested" token
    strong_negatives = {"not interested", "not looking", "no thanks", "withdraw",
                        "nahi", "nope", "cancel", "please remove", "don't contact"}
    positive_words = {"yes", "haan", "interested", "ok", "okay", "sure", "proceed", "agree",
                      "ready", "available", "confirm", "want", "join"}
    lone_negatives = {"no", "stop", "quit", "remove"}
    salary_words = {"salary", "ctc", "pay", "package", "lakh", "lpa", "compensation",
                    "stipend", "hike", "money", "kitni", "kitna"}
    schedule_words = {"when", "time", "date", "slot", "schedule", "interview", "meet",
                      "reschedule", "timing"}
    # New, more specific intents (checked before the broad ones above).
    transport_words = {"bus", "transport", "pickup", "pick up", "pick-up", "route", "vehicle",
                       "conveyance", "gadi", "gaadi", "aana jana", "aana-jana"}
    call_words = {"call karo", "call me", "call kar", "phone karo", "call chahiye", "ring me",
                  "please call", "call back", "callback"}
    wrong_number_words = {"wrong number", "galat number", "galat no", "wrong no", "not me",
                          "kisi aur", "different person"}
    location_words = {"location", "kaha", "kahan", "where", "address", "area", "place", "jagah"}
    hours_words = {"working hours", "timing kya", "shift", "duty hours", "office hours",
                   "kitne baje", "kaam ka time"}
    whichjob_words = {"which job", "kis job", "kaunsi job", "kaunsi vacancy", "which role",
                      "kis role", "kis post", "which position"}

    def _kw(words: set) -> bool:
        # Whole-word match for single words (so "no" doesn't match "notice"/"know"),
        # substring match for multi-word phrases ("not interested").
        for w in words:
            if " " in w or "'" in w:
                if w in text_lower:
                    return True
            elif re.search(r"\b" + re.escape(w) + r"\b", text_lower):
                return True
        return False

    keyword_intent = None
    if _kw(wrong_number_words):
        keyword_intent = "WRONG_NUMBER"
    elif _kw(strong_negatives):
        keyword_intent = "NOT_INTERESTED"
    elif _kw(call_words):
        keyword_intent = "CALL_REQUEST"
    elif _kw(transport_words):
        keyword_intent = "TRANSPORT_QUERY"
    elif _kw(whichjob_words):
        keyword_intent = "WHICH_JOB"
    elif _kw(hours_words):
        keyword_intent = "HOURS_QUERY"
    elif _kw(salary_words):
        keyword_intent = "SALARY_QUERY"
    elif _kw(schedule_words):
        keyword_intent = "SCHEDULE_QUERY"
    elif _kw(location_words):
        keyword_intent = "LOCATION_QUERY"
    elif _kw(positive_words):
        keyword_intent = "INTERESTED"
    elif _kw(lone_negatives):
        keyword_intent = "NOT_INTERESTED"

    if llm_provider() == "none":
        # Return keyword-based result
        intent = keyword_intent or "GENERAL"
        return _build_auto_response(intent, candidate_name, job_title, job_company, job_location, job_salary_info)

    prompt = f"""You are classifying a WhatsApp reply from a job candidate.

CONTEXT:
Candidate: {candidate_name}
Job: {job_title} at {job_company}, {job_location}
Salary: {job_salary_info}

CANDIDATE'S REPLY:
"{reply_text}"

Classify the intent and return ONLY valid JSON:
{{
  "intent": "<one of: INTERESTED | NOT_INTERESTED | SALARY_QUERY | SCHEDULE_QUERY | MORE_INFO | WITHDRAWAL | GENERAL>",
  "confidence": <float 0.0-1.0>,
  "needs_human": <true if unclear/complex/emotional, else false>
}}

Intent guide:
- INTERESTED: candidate wants to proceed, positive response, yes/interested/available
- NOT_INTERESTED: clear decline, not available, not looking
- SALARY_QUERY: asking about CTC, pay, package, compensation
- SCHEDULE_QUERY: asking about interview timing, date, reschedule
- MORE_INFO: asking about role details, responsibilities, company, location
- WITHDRAWAL: explicitly withdrawing application
- GENERAL: anything else (greeting, thanks, unclear, mixed signals)"""

    result = await llm_json(prompt, max_tokens=200)
    if not result:
        intent = keyword_intent or "GENERAL"
        return _build_auto_response(intent, candidate_name, job_title, job_company, job_location, job_salary_info)

    intent = result.get("intent", keyword_intent or "GENERAL")
    confidence = result.get("confidence", 0.8)
    needs_human = result.get("needs_human", False)
    logger.info("AI classified reply from %s as %s (%.0f%%)", candidate_name, intent, confidence * 100)

    response_data = _build_auto_response(intent, candidate_name, job_title, job_company, job_location, job_salary_info)
    response_data["confidence"] = confidence
    response_data["needs_human"] = needs_human
    return response_data


async def ai_plan_day(situation: dict) -> dict:
    """Reason over today's recruitment state and return a prioritised plan.

    Returns dict: {manager_note: str, priorities: [{title, why, action}]}
    Returns {} when no provider or on failure — caller uses a rule-based fallback.
    """
    if llm_provider() == "none":
        return {}

    prompt = f"""You are the recruitment manager for K. Girdharlal International, a diamond \
manufacturing company in Surat. Every morning you review the state of hiring and tell the \
HR Team what matters most today.

HR Team is NOT technical. Write in plain, warm, simple English. No jargon, no system terms.

Here is today's situation (numbers from the recruitment system):
{json.dumps(situation, indent=2)}

Decide what HR Team should focus on today. Think like a sharp hiring manager: interviews and \
candidates who already said yes matter more than a big pile of unreviewed applicants; people \
the company can't contact or possible fake/duplicate resumes are worth flagging.

Return ONLY valid JSON:
{{
  "manager_note": "<2-4 warm sentences summarising the day and your overall advice>",
  "priorities": [
    {{"title": "<short action title>", "why": "<one plain sentence why it matters>", "action": "<what to do / where to click>"}}
  ]
}}
List at most 5 priorities, most important first. If things are quiet, say so kindly."""

    result = await llm_json(prompt, max_tokens=900)
    if result and "priorities" in result:
        logger.info("AI day-plan generated with %d priorities", len(result.get("priorities", [])))
        return result
    return {}


def _build_auto_response(
    intent: str,
    candidate_name: str,
    job_title: str,
    job_company: str,
    job_location: str,
    job_salary_info: str,
) -> dict:
    """Build a ready-to-send WhatsApp auto-response for a given intent."""
    # Empty/unknown name (e.g. only an unverified WhatsApp push name) → "there".
    name_parts = (candidate_name or "").split()
    first = name_parts[0] if name_parts else "there"

    responses = {
        "INTERESTED": {
            "auto_response": (
                f"Hi {first}, that's great to hear! 😊\n\n"
                f"I'll send you interview slot options shortly for the *{job_title}* role. "
                f"Please keep an eye out for my next message.\n\n"
                f"— HR Team | K. Girdharlal International"
            ),
            "needs_human": False,
        },
        "NOT_INTERESTED": {
            "auto_response": (
                f"Hi {first}, no problem at all! Thank you for letting us know. "
                f"We'll keep you in mind for future opportunities that match your profile. "
                f"Wishing you all the best! 🙏"
            ),
            "needs_human": False,
        },
        "SALARY_QUERY": {
            "auto_response": (
                f"Hi {first}! Great question. 😊\n\n"
                f"For the *{job_title}* role at {job_company}, {job_location}:\n"
                f"💰 *Salary:* {job_salary_info}\n\n"
                f"We offer competitive compensation and the final package is decided based on your "
                f"experience and interview performance. Are you interested in proceeding?"
            ),
            "needs_human": False,
        },
        "SCHEDULE_QUERY": {
            "auto_response": (
                f"Hi {first}! I'll send you 3 available interview slots to choose from right away. "
                f"Please reply with *1*, *2*, or *3* to confirm your preferred time. 📅"
            ),
            "needs_human": False,
        },
        "MORE_INFO": {
            "auto_response": (
                f"Hi {first}! Happy to share more details about the *{job_title}* role. 😊\n\n"
                f"📍 Location: {job_location}\n"
                f"🏢 Company: {job_company}\n"
                f"💰 Salary: {job_salary_info}\n\n"
                f"This is a full-time position. Would you like to proceed with the interview process?"
            ),
            "needs_human": False,
        },
        "WITHDRAWAL": {
            "auto_response": (
                f"Hi {first}, we understand and respect your decision. "
                f"Thank you for your interest in {job_company}. "
                f"We'll close this application on our end. Wishing you great success ahead! 🙏"
            ),
            "needs_human": False,
        },
        "GENERAL": {
            "auto_response": (
                f"Hi {first}, thanks for your message! 😊\n\n"
                f"Are you interested in the *{job_title}* role at {job_company}?\n\n"
                f"Reply *YES* to proceed or *NO* if not interested."
            ),
            "needs_human": True,
        },
    }

    data = responses.get(intent, responses["GENERAL"])
    return {
        "intent": intent,
        "confidence": 0.7,
        "auto_response": data["auto_response"],
        "needs_human": data["needs_human"],
    }
