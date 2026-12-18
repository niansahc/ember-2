"""
tests/test_coaching_log_privacy.py

The coaching filter writes one file per intervention to logs/coaching_filter/.
A reply that draws on the vault is vault content, so those files carry
labels and lengths only: never reply text, rewrite text, or the text a
pattern matched.

ollama.chat is faked (tests/conftest.py routes aux_chat through it): the
semantic identity check answers YES or NO, and a rewrite returns its text,
stops at the output cap, or raises.
"""

from __future__ import annotations

import inspect
import json
from unittest.mock import patch

import pytest

import src.llm.coaching_filter as coaching_filter
from src.core.timestamps import utc_log_timestamp_source
from tests.test_thinking_budget_retry import _answer, _scripted

_NO = _answer("NO")
_YES = _answer("YES")
# A rewrite the model stopped at the output cap: _accepted_rewrite rejects it.
_CUT = {"message": {"content": "The release"}, "done_reason": "length", "eval_count": 500}
# A rewrite call that raises: _rewrite fails open.
_RAISE = RuntimeError("aux model unavailable")

# One deletable pattern (coaching_closing) and one that needs a rewrite
# (therapeutic_mid), so a rejected or failed rewrite still leaves a deletion.
_DELETE_AND_REWRITE = "The release moved. Your feelings are valid about the move. Let me know what you need."

# (reply, intent, scripted ollama.chat replies). Every SENTINEL word comes
# from the reply or a rewrite, never from a label.
_PATHS = [
    pytest.param(
        "SENTINEL_REPLY. I don't have SENTINEL_MATCH opinions about that.",
        [], id="stage0_scripted_replacement"),
    pytest.param(
        "SENTINEL_REPLY. The plan works as written.",
        [_YES, _answer("SENTINEL_REWRITE. The plan works.")], id="identity_rewrite"),
    pytest.param(
        "SENTINEL_REPLY moved to Thursday. Let me know what you need.",
        [_NO], id="stage1_deletion"),
    pytest.param(
        "SENTINEL_REPLY moved to Thursday, so let me know what you need.",
        [_NO], id="stage1_veto_unchanged"),
    pytest.param(
        "SENTINEL_REPLY. Your feelings are valid about the move.",
        [_NO, _answer("SENTINEL_REWRITE. The move is set.")], id="stage2_rewrite"),
    pytest.param(
        "I hear you, SENTINEL_REPLY.",
        [_NO], id="short_opener_guard"),
    pytest.param(
        "SENTINEL_REPLY is done. Want me to look SENTINEL_MATCH into it?",
        [_NO], id="match_captures_reply_text"),
]


@pytest.fixture
def log_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(coaching_filter, "_LOG_DIR", tmp_path)
    monkeypatch.setattr(coaching_filter, "_log_timestamps", utc_log_timestamp_source())
    return tmp_path


def _filter(reply, replies, intent="default"):
    calls, scripted_chat = _scripted(*replies)

    def fake_chat(**kwargs):
        reply_or_error = scripted_chat(**kwargs)
        if isinstance(reply_or_error, Exception):
            raise reply_or_error
        return reply_or_error

    with patch("ollama.chat", side_effect=fake_chat):
        result = coaching_filter.filter_coaching_frame(reply, intent, is_conversational=False)
    assert len(calls) == len(replies), "the scripted ollama.chat replies were not all used"
    return result


def _written(log_dir) -> list[str]:
    files = sorted(log_dir.glob("*.json"))
    assert files, "the filter wrote no log file, so the check below proves nothing"
    return [f.read_text(encoding="utf-8") for f in files]


@pytest.mark.parametrize("reply, replies", _PATHS)
def test_reply_text_never_reaches_the_coaching_log(log_dir, reply, replies):
    _filter(reply, replies)
    for content in _written(log_dir):
        assert "SENTINEL" not in content


@pytest.mark.parametrize("reply, replies, stage, action, outcome", [
    pytest.param("The release moved to Thursday. Let me know what you need.", [_NO],
                 1, "delete", None, id="deletion"),
    pytest.param("The release moved to Thursday, so let me know what you need.", [_NO],
                 1, "unchanged", None, id="veto"),
    pytest.param("The release moved. Your feelings are valid about the move.",
                 [_NO, _answer("The release moved.")], 2, "rewrite", "accepted", id="rewrite"),
    pytest.param(_DELETE_AND_REWRITE, [_NO, _CUT], 2, "delete", "rejected",
                 id="rewrite_rejected_after_deletion"),
    pytest.param(_DELETE_AND_REWRITE, [_NO, _RAISE], 2, "delete", "failed",
                 id="rewrite_failed_after_deletion"),
    pytest.param("The release moved. Your feelings are valid about the move.",
                 [_NO, _CUT], 2, "unchanged", "rejected", id="rewrite_rejected_nothing_deleted"),
    pytest.param("I don't have opinions about that.", [], 0, "replace", None, id="scripted"),
    pytest.param("The plan works as written.", [_YES, _answer("The plan works.")],
                 2, "rewrite", "accepted", id="semantic_identity_rewrite"),
    pytest.param("I hear you.", [_NO], 1, "delete", None, id="short_opener_guard"),
])
def test_coaching_log_entry_is_metadata_only(log_dir, reply, replies, stage, action, outcome):
    result = _filter(reply, replies)
    [content] = _written(log_dir)
    entry = json.loads(content)
    assert set(entry) == {"timestamp", "intent_class", "stage", "action", "rewrite_outcome",
                          "patterns", "length_before", "length_after", "changed"}
    assert entry["stage"] == stage
    assert entry["action"] == action
    assert entry["rewrite_outcome"] == outcome
    assert entry["length_before"] == len(reply)
    assert entry["length_after"] == len(result)
    assert entry["changed"] is (result != reply)
    assert all(set(p) == {"pattern"} for p in entry["patterns"])


def test_log_intervention_takes_lengths_not_text():
    """The writer cannot be handed reply text: it takes labels, lengths and
    outcomes only."""
    params = inspect.signature(coaching_filter._log_intervention).parameters
    assert set(params) == {"intent_class", "labels", "stage", "action", "length_before",
                           "length_after", "changed", "rewrite_outcome"}


@pytest.mark.parametrize("reply, replies", _PATHS)
def test_reply_text_never_reaches_the_log_writer(log_dir, reply, replies):
    """Every call site hands _log_intervention labels and numbers, not the
    reply, the rewrite or the matched text."""
    with patch.object(coaching_filter, "_log_intervention",
                      wraps=coaching_filter._log_intervention) as spy:
        _filter(reply, replies)
    assert spy.call_count >= 1, "no call site ran, so the check below proves nothing"
    args = repr(spy.call_args_list)
    assert "SENTINEL" not in args
    # Control: the same repr carries the pattern labels the call passed.
    assert any(label in args for label in (
        "identity_collapse", "coaching_closing", "therapeutic_mid",
        "therapeutic_opener", "circular_dodge"))


def test_app_log_lines_carry_pattern_labels_not_matched_text(log_dir, caplog):
    """The deletion diagnostic goes to the rotating app log file: it names
    the pattern, not the reply text the pattern matched."""
    with caplog.at_level("INFO"):
        _filter("SENTINEL_REPLY is done. Want me to look SENTINEL_MATCH into it?", [_NO])
    assert "SENTINEL" not in caplog.text
    # Control: the line the check covers was written, with its label.
    assert any(m.startswith("[COACHING_FILTER] deletion shortened response")
               and "coaching_closing" in m for m in caplog.messages)


def test_label_in_coaching_log_does_appear(log_dir):
    """Control: a sentinel in a logged label is found by the same check.
    Stage 0 runs on every intent, so the made-up intent still writes."""
    _filter("I don't have opinions about that.", [], intent="SENTINEL_INTENT")
    assert any("SENTINEL_INTENT" in content for content in _written(log_dir))
