"""QA defect fixes: candidate-message parsing must not misread ordinary sentences.

Each test names the harm it prevents:
- a distance or experience number read as age -> automated rejection
- "not comfortable" read as "comfortable"
- our own "please send your resume" counted as the candidate having sent one
- a digit inside a sentence confirming an interview slot
"""
import pytest

from app.services.conversation_agent import _extract_fields
from app.services import conversation_agent
from app.api import webhook


# ── Age ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "I am 50 km away from Surat",
    "I am 55 kms from the office",
    "I am 20 minutes from Ichchhapor",
    "I am 25 years experienced in accounts",
    "I am 20 k per month currently",
])
def test_number_with_a_unit_is_not_read_as_age(text):
    assert "age" not in _extract_fields(text)


@pytest.mark.parametrize("text,age", [
    ("I am 28", 28),
    ("My age is 50 and I am interested", 50),
    ("age: 31", 31),
    ("I am 34 years old", 34),
])
def test_plain_age_statements_still_parse(text, age):
    assert _extract_fields(text)["age"] == age


# ── Location comfort ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "I am not comfortable with Surat location",
    "Ichchhapor is too far, not possible for me",
    "Sorry I can't travel to Surat",
    "Surat location is not ok for me",
])
def test_negative_location_answer_is_recorded_as_no(text):
    assert _extract_fields(text).get("location_comfort") == "No"


@pytest.mark.parametrize("text", [
    "Yes I am comfortable with Surat location",
    "Ichchhapor location is fine",
])
def test_positive_location_answer_is_recorded_as_yes(text):
    assert _extract_fields(text).get("location_comfort") == "Yes"


# ── Resume signal ────────────────────────────────────────────────────────────

_OUR_ASK = [{"dir": "out", "text": "Kindly share your updated resume first."}]


@pytest.mark.parametrize("fn", [conversation_agent._has_resume_signal, webhook._has_resume_signal])
def test_our_own_resume_request_is_not_a_resume(fn):
    assert fn("Ok", _OUR_ASK) is False


@pytest.mark.parametrize("fn", [conversation_agent._has_resume_signal, webhook._has_resume_signal])
def test_candidate_message_about_their_resume_still_counts(fn):
    history = _OUR_ASK + [{"dir": "in", "text": "Please find my resume attached"}]
    assert fn("Thanks", history) is True
    assert fn("Sending my CV.pdf now", _OUR_ASK) is True


# ── Slot choice ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,index", [
    ("2", 1),
    (" 1 ", 0),
    ("3.", 2),
    ("Option 2", 1),
    ("slot 3 please", 2),
    ("2nd one", 1),
    ("I will take 1", 0),
])
def test_clear_slot_replies_pick_that_slot(text, index):
    assert webhook._slot_choice(text) == index


@pytest.mark.parametrize("text", [
    "I have 2 years experience",
    "My salary is 3 lakh",
    "I can join in 1 month",
    "Call me at 3 pm",
    "4",
    "0",
    "12",
    "1 or 2",
    "",
])
def test_digits_inside_other_sentences_do_not_pick_a_slot(text):
    assert webhook._slot_choice(text) is None
