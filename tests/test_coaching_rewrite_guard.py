"""
tests/test_coaching_rewrite_guard.py

The coaching filter's two LLM rewrites (coaching rewrite, identity rewrite)
replace the whole reply, so a rewrite the model stopped at the output cap
would ship a reply cut mid-sentence. Such a rewrite is rejected and the
original kept.

ollama.chat is faked (tests/conftest.py routes aux_chat through it).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

import src.llm.coaching_filter as coaching_filter
from tests.test_thinking_budget_retry import _scripted

_ORIGINAL = "Your feelings are valid. The release moved to Thursday because the build failed."
_NON_DELETABLE = [{"pattern": "therapeutic_mid", "match": "your feelings are valid",
                   "position": "body", "deletable": False}]


def _reply(content: str, done_reason: str) -> dict:
    return {"message": {"content": content}, "done_reason": done_reason, "eval_count": 500}


def _coaching_rewrite(text):
    return coaching_filter._rewrite(text, _NON_DELETABLE)


def _identity_rewrite(text):
    return coaching_filter._rewrite_identity_collapse(text)


_REWRITES = [
    pytest.param(_coaching_rewrite, id="coaching_rewrite"),
    pytest.param(_identity_rewrite, id="identity_rewrite"),
]


def _run(rewrite, reply):
    calls, fake_chat = _scripted(reply)
    with patch("ollama.chat", side_effect=fake_chat):
        result = rewrite(_ORIGINAL)
    assert len(calls) == 1, "the rewrite never called ollama.chat"
    return result, calls[0]


@pytest.mark.parametrize("rewrite", _REWRITES)
def test_rewrite_cut_at_the_cap_is_never_returned(rewrite):
    result, _ = _run(rewrite, _reply("The release moved to Thursday because the", "length"))
    assert result == _ORIGINAL


@pytest.mark.parametrize("rewrite", _REWRITES)
def test_rewrite_request_turns_thinking_off_and_sets_the_context(rewrite):
    """Thinking tokens count against the 500-token cap, and an unset
    num_ctx leaves the context size to the server default."""
    from src.llm.aux_client import AUX_NUM_CTX

    _, kwargs = _run(rewrite, _reply("The release moved to Thursday.", "stop"))
    assert kwargs.get("think") is False
    assert "think" not in kwargs["options"]
    assert kwargs["options"]["num_ctx"] == AUX_NUM_CTX


@pytest.mark.parametrize("rewrite, step", [
    pytest.param(_coaching_rewrite, "coaching_rewrite", id="coaching_rewrite"),
    pytest.param(_identity_rewrite, "identity_rewrite", id="identity_rewrite"),
])
@pytest.mark.parametrize("content, done_reason, reason", [
    pytest.param("SENTINEL_REWRITE cut at the", "length", "length", id="length"),
    pytest.param("   ", "stop", "empty", id="empty"),
    pytest.param("SENTINEL_REWRITE " * 20, "stop", "too_long", id="too_long"),
])
def test_rejected_rewrite_logs_the_reason_not_the_text(rewrite, step, content, done_reason,
                                                       reason, caplog):
    with caplog.at_level("INFO", logger="ember.postgen_edit"):
        result, _ = _run(rewrite, _reply(content, done_reason))
    assert result == _ORIGINAL
    assert [m for m in caplog.messages if m.startswith("[POSTGEN_EDIT]")] == [
        f"[POSTGEN_EDIT] reject step={step} reason={reason} "
        f"before={len(_ORIGINAL)} after={len(content.strip())}"
    ]
    assert "SENTINEL" not in caplog.text
    assert _ORIGINAL not in caplog.text


@pytest.mark.parametrize("rewrite", _REWRITES)
def test_complete_rewrite_is_returned(rewrite):
    """Control: the same rewrite, finished normally, replaces the reply."""
    result, _ = _run(rewrite, _reply("The release moved to Thursday.", "stop"))
    assert result == "The release moved to Thursday."
