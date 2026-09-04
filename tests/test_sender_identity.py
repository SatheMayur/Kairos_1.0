"""Deterministic sender-identity classification (Track A).

Covers the brief's test cases that a rule-based, no-AI-call layer can decide
confidently. "Who is this?" (unknown person) and the full nuance of "genuine
candidate replying from a business-profile WhatsApp number" are deliberately
left to a future AI-assisted fallback layer (not part of this pass) — see
Test 4/5 notes below.
"""
from app.services.sender_identity import (
    MATCH_MATCHED,
    MATCH_MISMATCH,
    MATCH_NEEDS_REVIEW,
    SENDER_AUTOMATED_BOT,
    SENDER_BUSINESS_ACCOUNT,
    SENDER_UNVERIFIED_CONTACT,
    SENDER_VERIFIED_CANDIDATE,
    SENDER_WRONG_NUMBER,
    classify_sender,
)


def test_genuine_candidate_reply_is_verified():
    """Brief Test 1."""
    result = classify_sender(body_text="Yes, I am interested in the Sales Manager role.")
    assert result["sender_type"] == SENDER_VERIFIED_CANDIDATE
    assert result["identity_match_status"] == MATCH_MATCHED
    assert result["automation_allowed"] is True


def test_nirmaya_care_style_automation_platform_reply_is_blocked():
    """The real, confirmed live case: Rahul Srivastava's number replied with
    a whatauto.ai-powered business auto-reply."""
    result = classify_sender(body_text="*Auto Reply* \nWelcome to Nirmaya Care\nwhatauto.ai")
    assert result["sender_type"] == SENDER_AUTOMATED_BOT
    assert result["identity_match_status"] == MATCH_MISMATCH
    assert result["automation_allowed"] is False


def test_business_auto_reply_with_catalogue_is_blocked():
    """Brief Test 2."""
    result = classify_sender(
        body_text=(
            "Auto Reply. Welcome to Nirmaya Care. Thank you for contacting us. "
            "Our products are premium sanitary pads, cash on delivery available."
        )
    )
    assert result["sender_type"] in (SENDER_AUTOMATED_BOT, SENDER_BUSINESS_ACCOUNT)
    assert result["identity_match_status"] == MATCH_MISMATCH
    assert result["automation_allowed"] is False


def test_wrong_number_message_is_blocked():
    """Brief Test 3."""
    result = classify_sender(body_text="Wrong number. No Rahul here.")
    assert result["sender_type"] == SENDER_WRONG_NUMBER
    assert result["identity_match_status"] == MATCH_MISMATCH
    assert result["automation_allowed"] is False


def test_candidate_on_business_profile_with_recruitment_content_is_not_blocked():
    """Brief Test 5 (partial, deterministic slice): recruitment-relevant
    content in the message must win over a soft business-greeting signal —
    do not classify solely from a "welcome to X" style opener."""
    result = classify_sender(
        body_text="Welcome to my shop! Anyway yes I am interested in the Sales Manager role, sharing my resume soon."
    )
    assert result["sender_type"] == SENDER_VERIFIED_CANDIDATE
    assert result["automation_allowed"] is True


def test_soft_business_signal_alone_needs_review_not_auto_blocked_as_fact():
    result = classify_sender(body_text="Thank you for contacting Sunrise Traders.")
    assert result["sender_type"] == SENDER_UNVERIFIED_CONTACT
    assert result["identity_match_status"] == MATCH_NEEDS_REVIEW
    assert result["automation_allowed"] is False


def test_ordinary_short_replies_are_not_misclassified():
    """Guard against false positives on the very common short candidate
    replies seen throughout real conversations ("Ok", "Yes", "Thanks")."""
    for text in ("Ok", "Yes", "Thanks", "No", "Hi", "Sir any information"):
        result = classify_sender(body_text=text)
        assert result["sender_type"] == SENDER_VERIFIED_CANDIDATE
        assert result["automation_allowed"] is True
