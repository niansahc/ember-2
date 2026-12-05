"""Tests for src/llm/edit_guard.py: post-generation edits remove whole sentences only."""
from __future__ import annotations

import logging

import pytest

from src.llm.edit_guard import is_whole_sentence_removal, log_edit, sentence_spans

_REPLY = (
    "The north bed gets the most light. Tomatoes go there!\n"
    "Basil fills the edge (it keeps the soil covered.) Water every 2.5 days?"
)


def test_spans_cover_the_text_in_order():
    spans = sentence_spans(_REPLY)
    assert "".join(_REPLY[s:e] for s, e in spans) == _REPLY
    assert len(spans) == 4


def test_decimal_point_is_not_a_sentence_boundary():
    assert len(sentence_spans("Water every 2.5 days.")) == 1


@pytest.mark.parametrize("proposed", [
    pytest.param(_REPLY, id="unchanged"),
    pytest.param("The north bed gets the most light.  Water every 2.5 days?", id="middle-removed"),
    pytest.param("Tomatoes go there!", id="one-kept"),
    pytest.param("", id="all-removed"),
])
def test_whole_sentence_removals_are_accepted(proposed):
    assert is_whole_sentence_removal(_REPLY, proposed)


@pytest.mark.parametrize("proposed", [
    pytest.param("The north bed gets the most", id="cut-mid-sentence"),
    pytest.param("The north bed gets the most light. Tomatoes go", id="last-sentence-cut"),
    pytest.param("Tomatoes go there! The north bed gets the most light.", id="reordered"),
    pytest.param("The north bed gets the most light. Peppers go there!", id="sentence-changed"),
])
def test_partial_or_altered_sentences_are_rejected(proposed):
    """Positive control: the guard does fire, so an accepted edit is
    not accepted vacuously."""
    assert not is_whole_sentence_removal(_REPLY, proposed)


def test_edit_log_carries_lengths_not_text(caplog):
    sentinel = "SENTINEL_REPLY_TEXT"
    with caplog.at_level(logging.INFO, logger="ember.postgen_edit"):
        log_edit("veto", "coaching_deletion", "mid_sentence", sentinel + " a.", sentinel)
    assert caplog.messages == [
        "[POSTGEN_EDIT] veto step=coaching_deletion reason=mid_sentence before=22 after=19"
    ]
    assert sentinel not in caplog.text
