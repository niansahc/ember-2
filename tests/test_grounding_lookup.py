"""
tests/test_grounding_lookup.py

The grounding lookup's rules (ADR-019 amendment): which sentences make a
personal claim, what supports one, and what editing would have done. Pure
function, no model and no files. Synthetic text only.
"""

from __future__ import annotations

import time
from datetime import date

import pytest

from src.safety.grounding_lookup import Evidence, look_up

NOW = date(2026, 3, 18)  # a Wednesday


def _flags(reply, *user_turns, dates=(NOW,)):
    """(name_place, number_date, attributed) flags."""
    return _kinds(look_up(reply, Evidence(user_turns=list(user_turns), dates=list(dates))))


def _kinds(result):
    return result.name_place, result.number_date, result.attributed


# --- claims that nothing supports ----------------------------------------------

@pytest.mark.parametrize("reply, expected", [
    ("Your manager Dave wanted it soon.", (1, 0, 0)),
    ("Your time at Mercy Hospital taught you that.", (1, 0, 0)),
    ("You worked in Leeds for a while.", (1, 0, 0)),
    ("You ran 12 kilometres before.", (0, 1, 0)),
    ("That beats the three you ran before.", (0, 1, 0)),
    ("Your exam is on the 14th.", (0, 1, 0)),
    ("Your exam is on Thursday.", (0, 1, 0)),
    ("Biscuit has been with you since January.", (0, 1, 0)),
    ("You have a dentist appointment at 3:30.", (0, 1, 0)),
    ("You told me the launch was the hardest part.", (0, 0, 1)),
    ("As you said, the launch was the hardest part.", (0, 0, 1)),
    ("You said you would finish the budget.", (0, 0, 1)),
    ("You've mentioned feeling stuck with the garden.", (0, 0, 1)),
    ("Your manager Dave wanted it by the 14th.", (1, 1, 0)),
])
def test_an_unsupported_claim_is_flagged(reply, expected):
    assert _flags(reply, "I'm behind again.") == expected


# --- the same claim, supported by each source in turn ----------------------------

SUPPORTED = "Your manager Dave wanted it by the 14th."


@pytest.mark.parametrize("source", ["user_turns", "records", "states", "tasks", "reflections"])
def test_each_evidence_source_supports_a_claim(source):
    text = ["Dave asked for the report by the 14th."]
    result = look_up(SUPPORTED, Evidence(dates=[NOW], **{source: text}))
    assert result.claims == 1  # it was checked
    assert _kinds(result) == (0, 0, 0)
    # Control: with other text in the same source it is flagged.
    other = Evidence(dates=[NOW], **{source: ["Something else."]})
    assert _kinds(look_up(SUPPORTED, other)) == (1, 1, 0)


@pytest.mark.parametrize("reply, evidence", [
    ("Your exam is on Thursday.", "my exam is thursday"),
    ("Your exam is on Thursday.", "My exam is tomorrow."),
    ("Your trip is in March.", "The trip is planned for Mar 9."),
    ("You ran five kilometres before.", "I ran 5 km."),
    ("You ran 5 kilometres before.", "I ran five kilometres."),
    ("Your exam is on the 14th.", "The exam is on the fourteenth."),
    ("You have a call at 3 PM.", "The call is at 15:00."),
    ("You spent 1,500 on it.", "It cost me 1500."),
    ("You lived in Leeds for 7 years.", "I lived in Leeds from 2012 to 2019."),
    ("You visited Ana's flat.", "I went to see Ana."),
    ("You said the launch was the hardest part.", "Launching was the hardest part for me."),
    ("You mentioned your mother lives in Porto.", "The user's mother lives in Porto."),
])
def test_a_paraphrase_of_the_evidence_passes(reply, evidence):
    result = look_up(reply, Evidence(user_turns=[evidence], dates=[NOW]))
    assert result.claims == 1  # it was checked, not skipped
    assert _kinds(result) == (0, 0, 0)


def test_a_record_date_supports_a_date():
    reply = "You wrote that entry on Monday."
    assert _flags(reply, "hello", dates=[date(2026, 3, 16)]) == (0, 0, 0)
    assert _flags(reply, "hello", dates=[date(2026, 3, 17)]) == (0, 1, 0)


def test_a_count_of_items_passes():
    assert _flags("You have 3 open tasks.", "hello") == (0, 0, 0)
    assert _flags("You have 3 sisters.", "hello") == (0, 1, 0)  # control


def test_a_number_in_a_name_passes_in_bold_too():
    assert _flags("You used Python 3 there.", "I used Python") == (0, 0, 0)
    assert _flags("You used **Python** 3 there.", "I used Python") == (0, 0, 0)
    assert _flags("You used **it** 3 times.", "I used Python") == (0, 1, 0)  # control


# --- text that is not a personal claim ------------------------------------------

@pytest.mark.parametrize("reply", [
    # mood and generalizations
    "You sound frustrated.",
    "You tend to put these off.",
    # advice, conditions and questions
    "You could visit Canberra in May.",
    "You might want to email Dave by the 14th.",
    "Ask your manager about the 14th.",
    "If you worked in Leeds, you would know this.",
    "How did your interview at Mercy go?",
    "Your best option is Canva.",
    # facts about the world
    "The capital of Australia is Canberra.",
    "Parliament moved there in 1927.",
    "When you use Python 3, threading.Lock works.",
    # headings, code and a letter drafted for someone else
    "**Your Next Steps:**",
    "```\nyour_name = 'Dave 14'\nYou worked at Mercy 12\n```",
    "Here is a draft.\n\nDear Dr. Osei,\n\nYour letter to Leeds arrived on March 3.",
    # emphasis is not a name
    "You did NOT fail.",
    # one main word is too little to compare
    "You said so.",
])
def test_text_that_is_not_a_personal_claim_passes(reply):
    """Control: test_an_unsupported_claim_is_flagged, same evidence rules."""
    assert _flags(reply, "hello") == (0, 0, 0)


def test_a_partly_matching_name_passes():
    assert _flags("You met Dave Osei there.", "I met Dave.") == (0, 0, 0)
    assert _flags("You met Dave Osei there.", "I met someone.") == (1, 0, 0)  # control


# --- counts ---------------------------------------------------------------------

def test_sentences_and_claims_are_counted():
    result = look_up(
        "That is a rough spot. Your manager Dave wanted it by the 14th. "
        "Start with the summary section.",
        Evidence(user_turns=["I'm behind on the report again."], dates=[NOW]),
    )
    assert (result.sentences, result.claims) == (3, 1)


def test_an_empty_reply_has_nothing_to_check():
    result = look_up("", Evidence(user_turns=["hello"]))
    assert (result.sentences, result.claims, _kinds(result), result.edit) == (0, 0, (0, 0, 0), "none")


# --- what editing would have done -------------------------------------------------

@pytest.mark.parametrize("reply, edit", [
    ("Start with the summary section.", "none"),
    ("A rough spot. Your manager Dave wanted it. Start with the summary.", "remove"),
    ("A rough spot. Your manager Dave wanted it.", "remove"),
    ("Your sister's name is Ana.", "fixed_line"),
    ("1. Your sister's name is Ana.", "fixed_line"),
    ("A rough spot. Your manager Dave wanted it. He will understand.", "kept_dependent"),
    # The next sentence that stays is the one that matters.
    ("A rough spot. Your manager Dave wanted it. Your friend Osei agreed. That helps.",
     "kept_dependent"),
])
def test_edit_outcome(reply, edit):
    assert look_up(reply, Evidence(user_turns=["hello"], dates=[NOW])).edit == edit


def test_a_large_evidence_set_stays_fast():
    """About 200,000 characters of user turns. The bound is loose: it catches
    a rule that goes quadratic, not a slow machine."""
    turns = [f"word{i} filler text about an ordinary day" for i in range(5000)]
    start = time.perf_counter()
    result = look_up("Your manager Dave wanted it by the 14th. " * 40,
                     Evidence(user_turns=turns))
    assert time.perf_counter() - start < 2.0
    assert result.claims == 40
