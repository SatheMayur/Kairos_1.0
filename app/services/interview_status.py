"""Central interview state, decision, and counting rules.

This module is intentionally deterministic. It keeps the business distinction
between an interview row, a proposed slot, candidate confirmation, and a
completed interview in one place so dashboards do not invent their own counts.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.models.interview import (
    CandidateConfirmationStatus,
    Interview,
    InterviewStatus,
)


CONFIRMED_INTERVIEW_STATUSES = {
    InterviewStatus.CONFIRMED,
    InterviewStatus.RESCHEDULED_CONFIRMED,
}

AWAITING_CONFIRMATION_STATUSES = {
    InterviewStatus.PROPOSED,
    InterviewStatus.AWAITING_CONFIRMATION,
    # Legacy open-reschedule state — no longer written for new interviews, but
    # pre-migration rows can still carry it. Same bucket as PROPOSED/
    # AWAITING_CONFIRMATION: slots are out, still waiting on the candidate.
    InterviewStatus.RESCHEDULED,
}

OPEN_INTERVIEW_STATUSES = {
    InterviewStatus.DRAFT,
    InterviewStatus.PROPOSED,
    InterviewStatus.AWAITING_CONFIRMATION,
    InterviewStatus.CONFIRMED,
    InterviewStatus.RESCHEDULE_REQUESTED,
    InterviewStatus.RESCHEDULED,
    InterviewStatus.RESCHEDULED_CONFIRMED,
}

TERMINAL_INTERVIEW_STATUSES = {
    InterviewStatus.CANCELLED,
    InterviewStatus.DECLINED,
    InterviewStatus.COMPLETED,
    InterviewStatus.NO_SHOW,
    InterviewStatus.EXPIRED,
}


def _status_value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").upper()


def _status_enum(value: Any) -> InterviewStatus | None:
    if isinstance(value, InterviewStatus):
        return value
    try:
        return InterviewStatus(str(value))
    except Exception:
        return None


def confirmation_status(interview: Interview) -> str:
    """Return the durable candidate-confirmation status with legacy fallback."""
    raw = getattr(interview, "candidate_confirmation_status", None)
    if raw:
        return _status_value(raw)

    status = _status_enum(getattr(interview, "status", None))
    if status in {
        InterviewStatus.CONFIRMED,
        InterviewStatus.RESCHEDULED_CONFIRMED,
        InterviewStatus.COMPLETED,
        InterviewStatus.NO_SHOW,
    }:
        return CandidateConfirmationStatus.CONFIRMED.value
    if status == InterviewStatus.DECLINED:
        return CandidateConfirmationStatus.DECLINED.value
    if status == InterviewStatus.EXPIRED:
        return CandidateConfirmationStatus.EXPIRED.value
    if status == InterviewStatus.RESCHEDULE_REQUESTED:
        return CandidateConfirmationStatus.RESCHEDULE_REQUESTED.value
    if status == InterviewStatus.CANCELLED:
        return CandidateConfirmationStatus.CANCELLED.value
    return CandidateConfirmationStatus.PENDING.value


def is_confirmed_interview(interview: Interview) -> bool:
    return (
        _status_enum(getattr(interview, "status", None)) in CONFIRMED_INTERVIEW_STATUSES
        and confirmation_status(interview) == CandidateConfirmationStatus.CONFIRMED.value
        and bool(getattr(interview, "scheduled_at", None))
        and getattr(interview, "cancelled_at", None) is None
        and getattr(interview, "completed_at", None) is None
        and getattr(interview, "declined_at", None) is None
        and getattr(interview, "expired_at", None) is None
    )


def _aware_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc)
    return dt.replace(tzinfo=timezone.utc)


def _local_date(dt: datetime, timezone_name: str) -> datetime.date:
    return _aware_utc(dt).astimezone(ZoneInfo(timezone_name)).date()


def interview_count_bucket(
    interview: Interview,
    *,
    now: datetime | None = None,
    timezone_name: str = "Asia/Kolkata",
) -> str:
    """Return the primary count bucket for one interview row."""
    now = now or datetime.utcnow()
    status = _status_enum(getattr(interview, "status", None))
    conf = confirmation_status(interview)

    if status == InterviewStatus.COMPLETED and getattr(interview, "completed_at", None):
        return "COMPLETED"
    if status == InterviewStatus.CANCELLED:
        return "CANCELLED"
    if status == InterviewStatus.DECLINED and conf == CandidateConfirmationStatus.DECLINED.value:
        return "DECLINED"
    if status == InterviewStatus.NO_SHOW:
        return "NO_SHOW"
    if status == InterviewStatus.EXPIRED and conf == CandidateConfirmationStatus.EXPIRED.value:
        return "EXPIRED"
    if (
        status == InterviewStatus.RESCHEDULE_REQUESTED
        and conf == CandidateConfirmationStatus.RESCHEDULE_REQUESTED.value
    ):
        return "RESCHEDULE_REQUESTED"
    if (
        status in AWAITING_CONFIRMATION_STATUSES
        and conf == CandidateConfirmationStatus.PENDING.value
        and getattr(interview, "completed_at", None) is None
        and getattr(interview, "cancelled_at", None) is None
        and getattr(interview, "declined_at", None) is None
        and getattr(interview, "expired_at", None) is None
    ):
        return "AWAITING_CONFIRMATION"
    if is_confirmed_interview(interview):
        scheduled_at = getattr(interview, "scheduled_at", None)
        if scheduled_at and _aware_utc(scheduled_at) > _aware_utc(now):
            return "CONFIRMED_UPCOMING"
        if scheduled_at and _local_date(scheduled_at, timezone_name) == _local_date(now, timezone_name):
            return "INTERVIEW_TODAY"
    return "NEEDS_VERIFICATION"


def build_interview_counts(
    interviews: list[Interview],
    *,
    now: datetime | None = None,
    timezone_name: str = "Asia/Kolkata",
) -> dict[str, Any]:
    """Apply the approved bucket definitions to a list of interviews.

    The named buckets are independent views, NOT a partition of total_records:
    - confirmed_upcoming and interview_today overlap (today's confirmed
      interviews count in both).
    - total_records is the raw row count and will not equal the sum of the
      other buckets — do not build a "% of total" or stacked chart assuming
      it does. by_status/by_confirmation_status are the exhaustive breakdowns
      if you need counts that do sum to total_records.
    """
    now = now or datetime.utcnow()
    counts = {
        "total_records": len(interviews),
        "awaiting_confirmation": 0,
        "confirmed_upcoming": 0,
        "interview_today": 0,
        "completed": 0,
        "reschedule_requested": 0,
        "cancelled": 0,
        "declined": 0,
        "no_show": 0,
        "expired": 0,
        "needs_verification": 0,
        "by_status": {},
        "by_confirmation_status": {},
    }

    for interview in interviews:
        status_key = _status_value(getattr(interview, "status", None))
        conf_key = confirmation_status(interview)
        counts["by_status"][status_key] = counts["by_status"].get(status_key, 0) + 1
        counts["by_confirmation_status"][conf_key] = (
            counts["by_confirmation_status"].get(conf_key, 0) + 1
        )

        status = _status_enum(getattr(interview, "status", None))
        conf = confirmation_status(interview)

        if (
            status in AWAITING_CONFIRMATION_STATUSES
            and conf == CandidateConfirmationStatus.PENDING.value
            and getattr(interview, "completed_at", None) is None
            and getattr(interview, "cancelled_at", None) is None
            and getattr(interview, "declined_at", None) is None
            and getattr(interview, "expired_at", None) is None
        ):
            counts["awaiting_confirmation"] += 1

        if is_confirmed_interview(interview):
            scheduled_at = getattr(interview, "scheduled_at", None)
            if scheduled_at and _aware_utc(scheduled_at) > _aware_utc(now):
                counts["confirmed_upcoming"] += 1
            if (
                scheduled_at
                and _local_date(scheduled_at, timezone_name)
                == _local_date(now, timezone_name)
            ):
                counts["interview_today"] += 1

        if status == InterviewStatus.COMPLETED and getattr(interview, "completed_at", None):
            counts["completed"] += 1
        if (
            status == InterviewStatus.RESCHEDULE_REQUESTED
            and conf == CandidateConfirmationStatus.RESCHEDULE_REQUESTED.value
        ):
            counts["reschedule_requested"] += 1
        if status == InterviewStatus.CANCELLED:
            counts["cancelled"] += 1
        if status == InterviewStatus.DECLINED and conf == CandidateConfirmationStatus.DECLINED.value:
            counts["declined"] += 1
        if status == InterviewStatus.NO_SHOW:
            counts["no_show"] += 1
        if status == InterviewStatus.EXPIRED and conf == CandidateConfirmationStatus.EXPIRED.value:
            counts["expired"] += 1

        if interview_count_bucket(interview, now=now, timezone_name=timezone_name) == "NEEDS_VERIFICATION":
            counts["needs_verification"] += 1

    return counts


def proposed_slot_label(interview: Interview) -> str | None:
    if getattr(interview, "scheduled_at", None):
        return getattr(interview, "scheduled_at").isoformat()
    raw = getattr(interview, "proposed_slots", None)
    if not raw:
        return None
    try:
        slots = json.loads(raw)
    except Exception:
        return None
    if isinstance(slots, list) and slots:
        return str(slots[0])
    return None


# These patterns match plain English AND common Latin-script (Hinglish)
# transliterations of Hindi — candidates overwhelmingly reply in Hinglish over
# WhatsApp, and only having English phrases here meant a message like "Kal
# subah 11:30 baje interview ke liye pahoch jaunga" matched nothing at all.
# Transliteration spelling varies (pahoch/pahunch/pahonch, aaunga/aunga, ...);
# this covers the common spellings, not every one — a genuinely fuzzy or
# LLM-assisted match would be more robust if gaps keep showing up.
_DECLINE_RE = re.compile(
    r"\b(no|not interested|declin(?:e|ed)|reject|can't attend|cannot attend|"
    r"nahi\s+(?:aa(?:unga|ungi)|aa\s+sakta|aa\s+sakti|aa\s+paunga|aa\s+paungi|"
    r"aa\s+raha|aa\s+rahi|pahoch|pahunch|pahonch)|interested\s+nahi|dilchaspi\s+nahi)\b",
    re.I,
)
_CANCEL_RE = re.compile(r"\b(cancel|cancelled|canceled|call off)\b", re.I)
_RESCHEDULE_RE = re.compile(
    r"\b(resched|another time|different time|change (?:the )?time|change (?:the )?date|"
    r"extend\s+(?:my\s+)?(?:slot|time|timing)|push\s+(?:the\s+)?(?:slot|time|timing)|"
    r"after \d|tomorrow possible|not available|"
    r"koi\s+aur\s+time|dusra\s+time|alag\s+time|dusre\s+din|kisi\s+aur\s+din|"
    r"time\s+change\s+kar|nahi\s+ho\s+payega|abhi\s+nahi\s+ho\s+payega)\b",
    re.I,
)
_AMBIGUOUS_RE = re.compile(
    r"^\s*(ok|okay|fine|sure|interested|send details|i will check|maybe|let me confirm|"
    r"theek hai|thik hai|theek|ji haan)\s*[.!]?\s*$",
    re.I,
)
_CONFIRM_RE = re.compile(
    r"\b(confirm(?:ed)?|will attend|will come|i can attend|i will be there|works for me|"
    r"scheduled time|mentioned time|given time|yes[, ]+i|"
    r"pahoch\s+jaunga|pahoch\s+jaungi|pahunch\s+jaunga|pahunch\s+jaungi|"
    r"pahonch\s+jaunga|pahonch\s+jaungi|aa\s+jaunga|aa\s+jaungi|aa(?:unga|ungi)|"
    r"aa\s+raha\s+hoon|aa\s+rahi\s+hoon|zaroor\s+aa(?:unga|ungi)|chala\s+aaunga|"
    r"chali\s+aaungi|attend\s+kar(?:unga|ungi)|haan\s+aa(?:unga|ungi))\b",
    re.I,
)
_TIME_CONTEXT_RE = re.compile(
    r"\b(\d{1,2}(:\d{2})?\s*(am|pm)|today|tomorrow|"
    r"\d{1,2}\s*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)|"
    r"scheduled time|mentioned time|given time|"
    r"kal|aaj|subah|shaam|dopahar|raat|baje)\b",
    re.I,
)


def _blank_decision(
    *,
    action: str,
    interview_status: str,
    candidate_confirmation_status: str,
    count_bucket: str,
    confidence: float,
    reason: str,
    candidate_message_id: str | None = None,
    candidate_response_text: str = "",
    proposed_slot: str | None = None,
    confirmed_slot: str | None = None,
    auto_send: bool = False,
    next_action: str = "",
    suggested_reply: str = "",
    requires_human_review: bool = False,
) -> dict[str, Any]:
    return {
        "action": action,
        "interview_status": interview_status,
        "candidate_confirmation_status": candidate_confirmation_status,
        "count_bucket": count_bucket,
        "auto_send": auto_send,
        "confidence": confidence,
        "reason": reason,
        "evidence": {
            "candidate_message_id": candidate_message_id,
            "candidate_response_text": candidate_response_text,
            "proposed_slot": proposed_slot,
            "confirmed_slot": confirmed_slot,
        },
        "next_action": next_action,
        "suggested_reply": suggested_reply,
        "requires_human_review": requires_human_review,
    }


def decide_interview_action(
    *,
    interview: Interview | None,
    candidate_response_text: str | None = None,
    candidate_message_id: str | None = None,
    current_datetime: datetime | None = None,
    ai_reply_allowed: bool = True,
    human_takeover: bool = False,
    recruiter_typing: bool = False,
    timezone_name: str = "Asia/Kolkata",
) -> dict[str, Any]:
    """Classify a candidate response into one structured interview action.

    Pure and read-only: returns a suggested action, it never mutates `interview`
    or writes to the database. Applying the action (e.g. calling
    mark_interview_confirmed for MARK_CONFIRMED) is the caller's responsibility.
    """
    now = current_datetime or datetime.utcnow()
    text = (candidate_response_text or "").strip()

    if interview is None:
        return _blank_decision(
            action="NEEDS_VERIFICATION",
            interview_status="",
            candidate_confirmation_status="",
            count_bucket="NEEDS_VERIFICATION",
            confidence=0.2,
            reason="No valid interview record was provided.",
            candidate_message_id=candidate_message_id,
            candidate_response_text=text,
            requires_human_review=True,
        )

    status = _status_enum(getattr(interview, "status", None)) or InterviewStatus.PROPOSED
    conf = confirmation_status(interview)
    bucket = interview_count_bucket(interview, now=now, timezone_name=timezone_name)
    proposed_slot = proposed_slot_label(interview)

    if human_takeover:
        return _blank_decision(
            action="SUGGEST_TO_RECRUITER",
            interview_status=status.value,
            candidate_confirmation_status=conf,
            count_bucket=bucket,
            confidence=1.0,
            reason="Conversation is currently human-controlled; AI should not change interview state.",
            candidate_message_id=candidate_message_id,
            candidate_response_text=text,
            proposed_slot=proposed_slot,
            next_action="Recruiter should review the candidate response.",
            requires_human_review=True,
        )

    if recruiter_typing or not ai_reply_allowed:
        return _blank_decision(
            action="SUGGEST_TO_RECRUITER",
            interview_status=status.value,
            candidate_confirmation_status=conf,
            count_bucket=bucket,
            confidence=0.9,
            reason="AI reply is paused or not allowed for this conversation.",
            candidate_message_id=candidate_message_id,
            candidate_response_text=text,
            proposed_slot=proposed_slot,
            requires_human_review=True,
        )

    if status in TERMINAL_INTERVIEW_STATUSES:
        return _blank_decision(
            action="NO_ACTION",
            interview_status=status.value,
            candidate_confirmation_status=conf,
            count_bucket=bucket,
            confidence=0.95,
            reason="Interview is already in a terminal state.",
            candidate_message_id=candidate_message_id,
            candidate_response_text=text,
            proposed_slot=proposed_slot,
        )

    if not proposed_slot:
        return _blank_decision(
            action="NEEDS_VERIFICATION",
            interview_status=status.value,
            candidate_confirmation_status=conf,
            count_bucket=bucket,
            confidence=0.35,
            reason="No candidate confirmation message or valid proposed slot is available.",
            candidate_message_id=candidate_message_id,
            candidate_response_text=text,
            requires_human_review=True,
        )

    if not text:
        return _blank_decision(
            action="MARK_AWAITING_CONFIRMATION",
            interview_status=InterviewStatus.AWAITING_CONFIRMATION.value,
            candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
            count_bucket="AWAITING_CONFIRMATION",
            confidence=1.0,
            reason="Interview invitation was sent, but no explicit candidate confirmation exists.",
            proposed_slot=proposed_slot,
            next_action="Send confirmation reminder according to follow-up policy.",
        )

    if _CANCEL_RE.search(text):
        return _blank_decision(
            action="MARK_CANCELLED",
            interview_status=InterviewStatus.CANCELLED.value,
            candidate_confirmation_status=conf,
            count_bucket="CANCELLED",
            confidence=0.92,
            reason="Candidate or recruiter cancelled the interview.",
            candidate_message_id=candidate_message_id,
            candidate_response_text=text,
            proposed_slot=proposed_slot,
            requires_human_review=False,
        )

    if _RESCHEDULE_RE.search(text):
        return _blank_decision(
            action="MARK_RESCHEDULE_REQUESTED",
            interview_status=InterviewStatus.RESCHEDULE_REQUESTED.value,
            candidate_confirmation_status=CandidateConfirmationStatus.RESCHEDULE_REQUESTED.value,
            count_bucket="RESCHEDULE_REQUESTED",
            confidence=0.9,
            reason="Candidate requested a different interview date or time.",
            candidate_message_id=candidate_message_id,
            candidate_response_text=text,
            proposed_slot=proposed_slot,
            auto_send=True,
            next_action="Offer available alternative slots.",
            suggested_reply="Please share your preferred date and time, or I can send fresh available slots.",
        )

    if _DECLINE_RE.search(text):
        return _blank_decision(
            action="MARK_DECLINED",
            interview_status=InterviewStatus.DECLINED.value,
            candidate_confirmation_status=CandidateConfirmationStatus.DECLINED.value,
            count_bucket="DECLINED",
            confidence=0.94,
            reason="Candidate clearly refused the interview.",
            candidate_message_id=candidate_message_id,
            candidate_response_text=text,
            proposed_slot=proposed_slot,
        )

    explicit_confirmation = bool(_CONFIRM_RE.search(text)) and bool(_TIME_CONTEXT_RE.search(text))
    if explicit_confirmation:
        confirmed_slot = getattr(interview, "scheduled_at", None)
        return _blank_decision(
            action="MARK_CONFIRMED",
            interview_status=InterviewStatus.CONFIRMED.value,
            candidate_confirmation_status=CandidateConfirmationStatus.CONFIRMED.value,
            count_bucket="CONFIRMED_UPCOMING",
            confidence=0.97,
            reason="Candidate explicitly accepted the proposed date and time.",
            candidate_message_id=candidate_message_id,
            candidate_response_text=text,
            proposed_slot=proposed_slot,
            confirmed_slot=confirmed_slot.isoformat() if confirmed_slot else proposed_slot,
            auto_send=True,
            next_action="Send final interview confirmation and location details.",
        )

    if _AMBIGUOUS_RE.search(text) or "where" in text.lower():
        return _blank_decision(
            action="SEND_CLARIFICATION",
            interview_status=InterviewStatus.AWAITING_CONFIRMATION.value,
            candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
            count_bucket="AWAITING_CONFIRMATION",
            confidence=0.72,
            reason="Candidate response is ambiguous and does not clearly confirm the proposed date and time.",
            candidate_message_id=candidate_message_id,
            candidate_response_text=text,
            proposed_slot=proposed_slot,
            auto_send=True,
            suggested_reply=f"Please confirm whether you will attend the interview at {proposed_slot}.",
        )

    return _blank_decision(
        action="SEND_CLARIFICATION",
        interview_status=InterviewStatus.AWAITING_CONFIRMATION.value,
        candidate_confirmation_status=CandidateConfirmationStatus.PENDING.value,
        count_bucket="AWAITING_CONFIRMATION",
        confidence=0.6,
        reason="Candidate response does not provide enough evidence to change interview status.",
        candidate_message_id=candidate_message_id,
        candidate_response_text=text,
        proposed_slot=proposed_slot,
        auto_send=True,
        suggested_reply=f"Please confirm whether the proposed interview time works for you: {proposed_slot}.",
    )


def mark_awaiting_confirmation(interview: Interview, *, reason: str | None = None) -> None:
    interview.status = InterviewStatus.AWAITING_CONFIRMATION
    interview.candidate_confirmation_status = CandidateConfirmationStatus.PENDING.value
    interview.proposed_at = interview.proposed_at or datetime.utcnow()
    interview._change_actor = "SYSTEM"
    interview._change_reason = reason or "Interview invitation sent; awaiting candidate confirmation"


def mark_interview_confirmed(
    interview: Interview,
    *,
    scheduled_at: datetime,
    source: str,
    confirmation_message_id: str | None = None,
    response_text: str | None = None,
    confirmed_at: datetime | None = None,
) -> None:
    interview.status = InterviewStatus.CONFIRMED
    interview.candidate_confirmation_status = CandidateConfirmationStatus.CONFIRMED.value
    interview.scheduled_at = scheduled_at
    # An explicit confirmed_at always wins; otherwise keep the original
    # confirmation time if this interview was already confirmed once (e.g. a
    # racing duplicate WhatsApp reply / link click) instead of overwriting it.
    interview.confirmed_at = confirmed_at or interview.confirmed_at or datetime.utcnow()
    interview.confirmation_source = source
    if confirmation_message_id:
        interview.confirmation_message_id = confirmation_message_id
        interview._change_source_message_id = confirmation_message_id
    if response_text:
        interview.candidate_response_text = response_text[:2000]
        interview.candidate_response_timestamp = interview.confirmed_at
    interview._change_actor = "CANDIDATE" if source.upper() in {"WHATSAPP", "EMAIL", "LINK"} else "SYSTEM"
    interview._change_reason = "Candidate explicitly confirmed interview slot"


def mark_interview_reschedule_requested(
    interview: Interview,
    *,
    response_text: str | None = None,
    source_message_id: str | None = None,
) -> None:
    interview.status = InterviewStatus.RESCHEDULE_REQUESTED
    interview.candidate_confirmation_status = CandidateConfirmationStatus.RESCHEDULE_REQUESTED.value
    interview.reschedule_requested_at = interview.reschedule_requested_at or datetime.utcnow()
    if response_text:
        interview.candidate_response_text = response_text[:2000]
        interview.candidate_response_timestamp = interview.reschedule_requested_at
    if source_message_id:
        interview._change_source_message_id = source_message_id
        interview.confirmation_message_id = source_message_id
    interview._change_actor = "CANDIDATE"
    interview._change_reason = "Candidate requested a different interview slot"


def apply_manual_interview_status(
    interview: Interview,
    status: InterviewStatus,
    *,
    actor: str = "USER",
    reason: str | None = None,
) -> None:
    """Apply a manual status correction while keeping confirmation state separate."""
    now = datetime.utcnow()
    interview.status = status
    interview._change_actor = actor
    interview._change_reason = reason or f"Manual interview status update to {status.value}"

    if status in AWAITING_CONFIRMATION_STATUSES:
        interview.candidate_confirmation_status = CandidateConfirmationStatus.PENDING.value
        interview.proposed_at = interview.proposed_at or now
    elif status in CONFIRMED_INTERVIEW_STATUSES:
        interview.candidate_confirmation_status = CandidateConfirmationStatus.CONFIRMED.value
        interview.confirmed_at = interview.confirmed_at or now
    elif status == InterviewStatus.RESCHEDULE_REQUESTED:
        interview.candidate_confirmation_status = CandidateConfirmationStatus.RESCHEDULE_REQUESTED.value
        interview.reschedule_requested_at = interview.reschedule_requested_at or now
    elif status == InterviewStatus.DECLINED:
        interview.candidate_confirmation_status = CandidateConfirmationStatus.DECLINED.value
        interview.declined_at = interview.declined_at or now
    elif status == InterviewStatus.EXPIRED:
        interview.candidate_confirmation_status = CandidateConfirmationStatus.EXPIRED.value
        interview.expired_at = interview.expired_at or now
    elif status == InterviewStatus.CANCELLED:
        interview.candidate_confirmation_status = CandidateConfirmationStatus.CANCELLED.value
        interview.cancelled_at = interview.cancelled_at or now
    elif status == InterviewStatus.COMPLETED:
        interview.candidate_confirmation_status = CandidateConfirmationStatus.CONFIRMED.value
        interview.confirmed_at = interview.confirmed_at or now
        interview.completed_at = interview.completed_at or now
        interview.attendance_marked = True
    elif status == InterviewStatus.NO_SHOW:
        interview.candidate_confirmation_status = CandidateConfirmationStatus.CONFIRMED.value
        interview.confirmed_at = interview.confirmed_at or now
        interview.no_show_at = interview.no_show_at or now
        interview.attendance_marked = False


def mark_interview_completed(interview: Interview, *, actor: str = "USER", reason: str | None = None) -> None:
    apply_manual_interview_status(
        interview,
        InterviewStatus.COMPLETED,
        actor=actor,
        reason=reason or "Recruiter recorded that the interview occurred",
    )


def mark_interview_no_show(interview: Interview, *, actor: str = "USER", reason: str | None = None) -> None:
    apply_manual_interview_status(
        interview,
        InterviewStatus.NO_SHOW,
        actor=actor,
        reason=reason or "Recruiter recorded candidate non-attendance",
    )


def mark_interview_expired(interview: Interview, *, actor: str = "SYSTEM", reason: str | None = None) -> None:
    apply_manual_interview_status(
        interview,
        InterviewStatus.EXPIRED,
        actor=actor,
        reason=reason or "Candidate did not confirm after all scheduled nudges",
    )


def should_expire_interview(
    interview: Interview,
    *,
    now: datetime | None = None,
    proposal_expiry: timedelta = timedelta(hours=48),
    maximum_confirmation_attempts: int = 3,
) -> bool:
    """True once the candidate has been nudged the maximum number of times and
    the grace window has passed since that *last* nudge (not since the original
    proposal) — mirrors followup.py's '3 attempts + one more silent gap' rule,
    so the candidate always gets a fair window to respond to the final nudge.
    """
    now = now or datetime.utcnow()
    last_request = (
        getattr(interview, "last_confirmation_request_at", None)
        or getattr(interview, "proposed_at", None)
        or getattr(interview, "created_at", None)
    )
    return (
        confirmation_status(interview) == CandidateConfirmationStatus.PENDING.value
        and (getattr(interview, "confirmation_attempt_count", 0) or 0) >= maximum_confirmation_attempts
        and bool(last_request)
        and now >= last_request + proposal_expiry
    )
