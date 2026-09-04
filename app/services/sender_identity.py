"""Sender-identity classification — deterministic, no AI call needed for the
common cases. Runs BEFORE recruitment logic on every inbound message so a
business auto-reply, automated responder, or wrong-number message is never
treated as a genuine candidate response.

This module has no knowledge of ShortlistEntry status, Interview records, or
any recruitment workflow — it only answers two questions: who is this
(sender_type / identity_match_status), and may recruitment logic proceed
(automation_allowed). Everything downstream keeps working exactly as it does
today when automation_allowed is True, which is the default for anything
that doesn't match a known non-candidate signal.
"""
from __future__ import annotations

import re

SENDER_VERIFIED_CANDIDATE = "VERIFIED_CANDIDATE"
SENDER_BUSINESS_ACCOUNT = "BUSINESS_ACCOUNT"
SENDER_AUTOMATED_BOT = "AUTOMATED_BOT"
SENDER_WRONG_NUMBER = "WRONG_NUMBER"
SENDER_UNVERIFIED_CONTACT = "UNVERIFIED_CONTACT"

MATCH_MATCHED = "MATCHED"
MATCH_MISMATCH = "MISMATCH"
MATCH_NEEDS_REVIEW = "NEEDS_REVIEW"

# Known WhatsApp Business automation-platform fingerprints. These are
# infrastructure signatures — a real candidate's phone never produces them,
# regardless of what else is in the message.
_AUTOMATION_PLATFORM_RE = re.compile(
    r"whatauto\.ai|wati\.io|interakt\.ai|aisensy|zoko\.io|gallabox|"
    r"\*\s*auto\s*reply\s*\*|\bauto[- ]reply\b|powered by \w",
    re.I,
)

# A business auto-responder's opening line ("Welcome to X", "Thank you for
# contacting X"). Requires a following business-name-like token so it doesn't
# fire on unrelated uses of "welcome"/"thank you".
_BUSINESS_GREETING_RE = re.compile(
    r"welcome to [a-z][\w &.'-]{2,40}|"
    r"thank you for contacting [a-z][\w &.'-]{2,40}|"
    r"thanks for (?:reaching out to|contacting) [a-z][\w &.'-]{2,40}",
    re.I,
)

# Product-catalogue / promotional structure — distinct from job-recruitment
# content.
_CATALOGUE_RE = re.compile(
    r"our products|our services|price list|product catalogue|"
    r"\bshop now\b|\border now\b|customer support|business hours|"
    r"cash on delivery|\bmrp\b|add to cart",
    re.I,
)

_WRONG_NUMBER_RE = re.compile(
    r"wrong number|galat number|not\s+(?:this\s+person|the\s+right\s+person)|"
    r"i am not\s+\w+|this is not\s+\w+|you (?:have )?contacted a business|"
    r"stop messaging|do not message|number does not belong",
    re.I,
)

# If genuine recruitment content is ALSO present, a soft business/greeting
# signal alone must not override it — this is exactly the "candidate replies
# from a business-profile WhatsApp number" case that must not be misclassified.
_RECRUITMENT_CONTEXT_RE = re.compile(
    r"\binterested\b|\bresume\b|\bcv\b|\bsalary\b|\bnotice period\b|\bexperience\b|"
    r"\binterview\b|\bvacancy\b|\bhiring\b|\bjoining\b|\bapply\b|\bshortlist",
    re.I,
)


def classify_sender(*, body_text: str) -> dict:
    """Deterministic sender classification for one inbound message.

    Returns {sender_type, identity_match_status, confidence, signals,
    automation_allowed, reason}. Never raises. Unmatched text defaults to
    VERIFIED_CANDIDATE / MATCHED / automation_allowed=True — today's existing
    behaviour — so genuine candidates are never blocked by this new stage.
    """
    text = (body_text or "").strip()

    if _WRONG_NUMBER_RE.search(text):
        return {
            "sender_type": SENDER_WRONG_NUMBER,
            "identity_match_status": MATCH_MISMATCH,
            "confidence": 0.9,
            "signals": ["wrong_number_phrase"],
            "automation_allowed": False,
            "reason": "Message explicitly states this is the wrong number or not the candidate.",
        }

    platform_hit = _AUTOMATION_PLATFORM_RE.search(text)
    greeting_hit = _BUSINESS_GREETING_RE.search(text)
    catalogue_hit = _CATALOGUE_RE.search(text)
    recruitment_hit = _RECRUITMENT_CONTEXT_RE.search(text)

    signals = []
    if platform_hit:
        signals.append(f"automation_platform:{platform_hit.group(0)[:40]}")
    if greeting_hit:
        signals.append(f"business_greeting:{greeting_hit.group(0)[:60]}")
    if catalogue_hit:
        signals.append(f"catalogue_content:{catalogue_hit.group(0)[:40]}")

    # A known automation-platform fingerprint is decisive on its own — this
    # is infrastructure, not a person, no matter what else is in the message.
    if platform_hit:
        return {
            "sender_type": SENDER_AUTOMATED_BOT,
            "identity_match_status": MATCH_MISMATCH,
            "confidence": 0.95,
            "signals": signals,
            "automation_allowed": False,
            "reason": "Message matches a known WhatsApp Business automation-platform fingerprint.",
        }

    # Greeting + catalogue together, with no recruitment content at all, is
    # strong business-account evidence.
    if greeting_hit and catalogue_hit and not recruitment_hit:
        return {
            "sender_type": SENDER_BUSINESS_ACCOUNT,
            "identity_match_status": MATCH_MISMATCH,
            "confidence": 0.85,
            "signals": signals,
            "automation_allowed": False,
            "reason": "Message reads as a business auto-reply (greeting + product/catalogue content), not candidate language.",
        }

    # Either signal alone, with no recruitment content, is a softer signal —
    # flag for review rather than assume either way.
    if (greeting_hit or catalogue_hit) and not recruitment_hit:
        return {
            "sender_type": SENDER_UNVERIFIED_CONTACT,
            "identity_match_status": MATCH_NEEDS_REVIEW,
            "confidence": 0.55,
            "signals": signals,
            "automation_allowed": False,
            "reason": "Message has some business/automated-reply characteristics but isn't conclusive.",
        }

    # Recruitment content is present (or nothing suspicious at all) — treat
    # as today's existing behaviour. Covers the "candidate replies from a
    # business-profile WhatsApp number but discusses the job" case: content
    # evidence wins over a soft metadata-style signal.
    return {
        "sender_type": SENDER_VERIFIED_CANDIDATE,
        "identity_match_status": MATCH_MATCHED,
        "confidence": 1.0,
        "signals": signals,
        "automation_allowed": True,
        "reason": "No business/automation/wrong-number signal detected.",
    }
