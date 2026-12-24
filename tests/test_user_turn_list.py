"""
tests/test_user_turn_list.py

The user's own turns, kept per conversation as evidence for the grounding
lookup (ADR-019 amendment). In process only: compression does not touch the
list and no prompt renders it. Synthetic text only.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from src.context.conversation_buffer import (
    USER_TURNS_MAX_CHARS,
    ConversationBuffer,
    ConversationBufferStore,
)
from src.llm.prompt_builder import PromptBuilder
from tests.conftest import adapter_with_real_buffer, fill_buffer_past_threshold
from tests.test_generation_failure_stream import _post

SID = "sess_test_user_turns"
TEXT = "My synthetic exam is on Thursday."


def test_the_cap_is_the_approved_value():
    assert USER_TURNS_MAX_CHARS == 200_000


def test_turns_are_kept_in_order():
    buf = ConversationBuffer()
    buf.record_user_text("one")
    buf.record_user_text("two")
    assert buf.user_texts() == ["one", "two"]


def test_a_repeated_message_is_stored_once():
    buf = ConversationBuffer()
    for text in ("one", "one", "two", "one"):
        buf.record_user_text(text)
    # Only a repeat of the previous message is a retry.
    assert buf.user_texts() == ["one", "two", "one"]


@pytest.mark.parametrize("text", ["", "   \n"])
def test_a_blank_message_is_not_stored(text):
    buf = ConversationBuffer()
    buf.record_user_text(text)
    assert buf.user_texts() == []


def test_the_cap_drops_the_oldest_turns_first():
    buf = ConversationBuffer()
    third = USER_TURNS_MAX_CHARS // 3
    for letter in "abcd":
        buf.record_user_text(letter * third)
    assert [t[0] for t in buf.user_texts()] == ["b", "c", "d"]


def test_turns_that_fill_the_cap_exactly_are_all_kept():
    buf = ConversationBuffer()
    half = USER_TURNS_MAX_CHARS // 2
    for letter in "ab":
        buf.record_user_text(letter * half)
    assert [t[0] for t in buf.user_texts()] == ["a", "b"]


def test_one_message_over_the_cap_keeps_its_end():
    buf = ConversationBuffer()
    buf.record_user_text("x" * USER_TURNS_MAX_CHARS + "end")
    [kept] = buf.user_texts()
    assert len(kept) == USER_TURNS_MAX_CHARS
    assert kept.endswith("end")


def test_compression_leaves_the_list_alone():
    buf = ConversationBuffer()
    buf.record_user_text(TEXT)
    fill_buffer_past_threshold(buf)
    before = len(buf.get_recent())
    buf.pop_oldest_half()
    buf.inject_summary_turn("a synthetic summary")
    assert len(buf.get_recent()) < before  # control: compression removed turns
    assert buf.user_texts() == [TEXT]


def test_the_list_is_never_rendered_into_a_prompt():
    buf = ConversationBuffer()
    buf.record_user_text(TEXT)
    builder = PromptBuilder()
    assert TEXT not in builder._build_conversation_section(buf)
    assert TEXT not in buf.format_for_prompt()
    buf.add_turn(TEXT, "a reply")  # control: a buffered turn is rendered
    assert TEXT in builder._build_conversation_section(buf)


def test_eviction_drops_the_list(tmp_path):
    store = ConversationBufferStore(max_buffers=1)
    store.get(tmp_path, SID).record_user_text(TEXT)
    assert store.get(tmp_path, SID).user_texts() == [TEXT]  # control
    store.get(tmp_path, "sess_test_other")
    assert store.get(tmp_path, SID).user_texts() == []


def test_vault_swap_drops_the_list(tmp_path):
    adapter = adapter_with_real_buffer()
    adapter.conversation_buffer_for(SID, tmp_path).record_user_text(TEXT)
    assert adapter.conversation_buffer_for(SID, tmp_path).user_texts() == [TEXT]  # control
    adapter.clear_conversation_buffers()
    assert adapter.conversation_buffer_for(SID, tmp_path).user_texts() == []


def test_dropping_a_conversation_leaves_the_others(tmp_path):
    adapter = adapter_with_real_buffer()
    for sid in (SID, "sess_test_other"):
        adapter.conversation_buffer_for(sid, tmp_path).record_user_text(TEXT)
    adapter.drop_conversation(SID, tmp_path)
    assert adapter.conversation_buffer_for(SID, tmp_path, create=False) is None
    assert adapter.conversation_buffer_for("sess_test_other", tmp_path).user_texts() == [TEXT]
    adapter.drop_conversation("sess_test_never_seen", tmp_path)  # no buffer: no error


# --- the routes ---------------------------------------------------------------

@pytest.fixture
def buffers(monkeypatch):
    """A fresh buffer store on the live adapter."""
    from src.api import openai_adapter as oa

    store = ConversationBufferStore()
    monkeypatch.setattr(oa.llm_adapter, "conversation_buffers", store)
    return store


def _only_buffer(store):
    [buf] = store._buffers.values()
    return buf


@pytest.mark.parametrize("stream", [True, False])
def test_a_chat_turn_records_what_the_user_sent(keyless_client, buffers, stream):
    resp = _post(keyless_client, stream=stream, iter_items=["A synthetic reply."])
    assert resp.status_code == 200
    assert _only_buffer(buffers).user_texts() == ["hello there"]


def test_embers_notes_are_not_recorded(keyless_client, buffers):
    """The prompt's message carries Ember's task and timer notes; the list
    holds the sent text."""
    from src.api import openai_adapter as oa

    noted = []

    def _add_note(_ctx, work):
        work.message = f"[System: a synthetic note] {work.message}"
        noted.append(work.message)

    with patch.object(oa, "_apply_tasks", side_effect=_add_note):
        resp = _post(keyless_client, stream=True, iter_items=["A synthetic reply."])
    assert resp.status_code == 200
    assert noted == ["[System: a synthetic note] hello there"]  # control
    assert _only_buffer(buffers).user_texts() == ["hello there"]


def test_deleting_a_conversation_drops_its_buffer(keyless_client, buffers, isolate_to_test_vault):
    import src.api.main as main

    buffers.get(isolate_to_test_vault, SID).record_user_text(TEXT)
    with patch.object(main, "delete_session", return_value=None):
        assert keyless_client.delete(f"/v1/conversations/{SID}").status_code == 404
    # Control: nothing was deleted, so the history stays.
    assert buffers.find(isolate_to_test_vault, SID) is not None
    with patch.object(main, "delete_session", return_value={"id": "synthetic"}), \
            patch.object(main, "_cascade_soft_delete"):
        assert keyless_client.delete(f"/v1/conversations/{SID}").status_code == 200
    assert buffers.find(isolate_to_test_vault, SID) is None
