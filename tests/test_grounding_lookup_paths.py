"""
tests/test_grounding_lookup_paths.py

The watch-only grounding lookup on the chat paths (ADR-019 amendment): one
log line per reply, the reply never changed, no model call, no status
message, and nothing of the reply in any log. Synthetic text only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
import ollama
import pytest

from src.context.conversation_buffer import ConversationBufferStore
from src.context.models import ContextItem
from src.core.config import get_private_vault_path
from src.llm.ask_first_validator import UNBACKED_OFFER_FALLBACK
from src.llm.prompt_builder import PromptBuilder
from src.llm.prompt_guardrail import _clone_packet
from src.llm.refusal import RefusalText
from src.state.models import StateItem
from src.tasks.models import TaskItem
from tests.conftest import sse_events, synthetic_packet
from tests.test_generation_failure_stream import (
    _content_frames,
    _post,
    _post_chat,
    _post_fast,
    _types,
)
from tests.test_generation_think_setting import _answer

INVENTED = "A rough spot. Your manager Dave wanted it by the 14th. Start small."
FACT = "Dave asked for the report by the 14th."
FIELDS = {
    "ts", "intent", "stream", "skip", "sentences", "claims",
    "flags_name_place", "flags_number_date", "flags_attributed", "edit",
    "evidence_records", "evidence_states", "evidence_tasks",
    "evidence_reflections", "evidence_user_turns", "lookup_ms",
}
BOTH = pytest.mark.parametrize("stream", [True, False], ids=["stream", "non_stream"])


@pytest.fixture
def client(keyless_client):
    return keyless_client


@pytest.fixture
def entries(tmp_path, monkeypatch):
    """Reads the grounding log lines of this test."""
    import src.api.openai_adapter as oa
    import src.safety.grounding_lookup as lookup

    folder = tmp_path / "grounding"
    monkeypatch.setattr(lookup, "_LOG_DIR", folder)
    monkeypatch.setattr(oa.llm_adapter, "conversation_buffers", ConversationBufferStore())

    def read():
        return [json.loads(line) for path in sorted(folder.glob("*.log"))
                for line in path.read_text(encoding="utf-8").splitlines()]
    read.folder = folder
    return read


def _reply(client, text, *, stream, packet=None, extra=()):
    """One turn whose model reply is `text`. Returns the text sent."""
    import src.api.openai_adapter as oa

    resp = _post(client, stream=stream, iter_items=[text], packet=packet, extra=(
        patch.object(oa.llm_adapter, "generate_response", return_value=text), *extra))
    assert resp.status_code == 200
    if not stream:
        return resp.json()["choices"][0]["message"]["content"]
    events = sse_events(resp.text)
    assert "error" not in _types(events)
    return "".join(c for c in _content_frames(events) if c)


def _turn(client, content, reply, session_id="sess_test_g1"):
    """One non-streaming turn with its own message and conversation."""
    import src.api.openai_adapter as oa

    with patch.object(oa.context_service, "build_context", return_value=synthetic_packet()), \
            patch.object(oa.llm_adapter, "generate_response", return_value=reply), \
            patch.object(oa, "vision_service") as vision, \
            patch.object(oa, "onboarding_service") as onboarding, \
            patch.object(oa, "ExchangeRecorder") as recorder:
        recorder.return_value.vault = get_private_vault_path()
        onboarding.is_active.return_value = False
        vision.analyze.return_value = "a synthetic description"
        resp = client.post(
            "/v1/chat/completions",
            json={"model": "ember-2", "stream": False,
                  "messages": [{"role": "user", "content": content}]},
            headers={"X-Test-Session": "true", "X-Session-ID": session_id})
    assert resp.status_code == 200


# --- one line per reply, and the reply unchanged ----------------------------------

@BOTH
def test_a_flagged_reply_is_logged_and_sent_unchanged(client, entries, stream):
    assert _reply(client, INVENTED, stream=stream) == INVENTED
    [entry] = entries()
    assert set(entry) == FIELDS
    assert entry["stream"] is stream
    assert entry["skip"] is None
    assert (entry["sentences"], entry["claims"]) == (3, 1)
    assert (entry["flags_name_place"], entry["flags_number_date"],
            entry["flags_attributed"]) == (1, 1, 0)
    assert entry["edit"] == "remove"
    assert entry["evidence_records"] == 1 and entry["evidence_user_turns"] == 1
    assert entry["lookup_ms"] >= 0


@BOTH
def test_a_reply_with_no_claim_is_logged_with_no_flags(client, entries, stream):
    _reply(client, "Start with the summary section.", stream=stream)
    [entry] = entries()
    assert (entry["claims"], entry["flags_name_place"], entry["edit"]) == (0, 0, "none")


def test_the_fast_streaming_path_logs_too(client, entries):
    def _tokens(*_a, **_k):
        yield from (INVENTED[:20], INVENTED[20:])

    resp = _post_fast(client, _tokens)
    assert "".join(c for c in _content_frames(sse_events(resp.text)) if c) == INVENTED
    [entry] = entries()
    assert entry["flags_name_place"] == 1


# --- evidence ---------------------------------------------------------------------

def _item():
    return ContextItem(id="r1", content=FACT, source="s", item_type="conversation",
                       timestamp="2026-03-15T10-00-00")


@pytest.mark.parametrize("attr, item", [
    ("memory_items", _item()),
    ("reflection_items", _item()),
    ("state_items", StateItem(category="open_loop", text=FACT, timestamp="2026-03-15T10-00-00")),
    ("task_items", TaskItem(id="t1", title=FACT, status="active")),
])
def test_packet_items_are_evidence(client, entries, attr, item):
    packet = synthetic_packet()
    setattr(packet, attr, [item])
    _reply(client, INVENTED, stream=True, packet=packet)
    [entry] = entries()
    assert entry["claims"] == 1
    assert entry["flags_name_place"] == entry["flags_number_date"] == 0


def test_an_epoch_timestamp_dates_a_record(client, entries):
    packet = synthetic_packet()
    packet.memory_items = [ContextItem(
        id="r1", content="Dave asked for the report.", source="s",
        item_type="conversation", timestamp="1710496800.5")]  # 2024-03-15
    _reply(client, "Your manager Dave wanted it on March 15.", stream=True, packet=packet)
    _reply(client, "Your manager Dave wanted it on March 16.", stream=True, packet=packet)
    assert [e["flags_number_date"] for e in entries()] == [0, 1]


def test_web_results_are_not_evidence(client, entries):
    """Control: test_packet_items_are_evidence, the same text as a record."""
    packet = synthetic_packet()
    packet.web_items = [{"title": FACT, "snippet": FACT, "url": "https://example.com/a"}]
    _reply(client, INVENTED, stream=True, packet=packet)
    assert entries()[0]["flags_name_place"] == 1


def test_the_users_turns_are_evidence_and_embers_replies_are_not(client, entries):
    _turn(client, "hello there", INVENTED)
    # Ember's own invention, repeated: still flagged.
    _turn(client, "thanks", INVENTED)
    # Once the user has said it, it is supported.
    _turn(client, FACT, "Noted.")
    _turn(client, "thanks again", INVENTED)
    # Another conversation does not see it.
    _turn(client, "hello there", INVENTED, session_id="sess_test_g2")
    assert [e["flags_name_place"] for e in entries()] == [1, 1, 0, 0, 1]


def test_user_value_text_survives_the_prompt_guards_copy():
    """The prompt builder resolves user-value records while it renders a copy
    of the packet; the caller's packet must see their text."""
    packet = synthetic_packet()
    with patch("src.context.lodestone_resolver.resolve",
               return_value=[{"value": "ship before polishing"}]):
        PromptBuilder()._build_lodestone_living_section(_clone_packet(packet))
    assert packet.lodestone_texts == ["ship before polishing"]


def test_user_value_text_is_evidence(client, entries):
    packet = synthetic_packet()
    packet.lodestone_texts.append(FACT)
    _reply(client, INVENTED, stream=True, packet=packet)
    [entry] = entries()
    assert (entry["flags_name_place"], entry["evidence_records"]) == (0, 2)


# --- replies that are not checked ---------------------------------------------------

@BOTH
def test_a_refusal_is_not_checked(client, entries, stream):
    _reply(client, RefusalText(INVENTED), stream=stream)
    [entry] = entries()
    assert (entry["skip"], entry["claims"]) == ("refusal", 0)


@BOTH
def test_a_reply_replaced_by_fixed_text_is_not_counted(client, entries, stream):
    """The coaching filter empties the reply; Ember's fixed line is sent."""
    sent = _reply(client, INVENTED, stream=stream, extra=(
        patch("src.llm.coaching_filter.filter_coaching_frame", return_value=""),))
    assert sent.startswith("I had trouble")
    [entry] = entries()
    assert (entry["skip"], entry["claims"]) == ("fixed_text", 0)


@BOTH
def test_an_empty_model_reply_is_not_counted(client, entries, stream):
    """The adapter sends its own fixed line when the model returns nothing."""
    def ask(content):
        with patch("src.llm.adapter.ollama.chat", return_value=_answer(content)):
            resp = _post_chat(client, stream=stream)
        if not stream:
            return resp.json()["choices"][0]["message"]["content"]
        return "".join(c for c in _content_frames(sse_events(resp.text)) if c)

    assert ask("").startswith("I had trouble")
    assert ask("Start small.") == "Start small."  # control: a real reply is checked
    assert [(e["skip"], e["sentences"]) for e in entries()] == [("fixed_text", 0), (None, 1)]


@BOTH
def test_a_reply_that_was_only_a_search_offer_is_not_counted(client, entries, stream):
    """The guard removes the model's own offer and sends Ember's fixed line."""
    offer = "Would you like me to search the web for that?"
    # The coaching filter would remove some offers before the guard sees them.
    unfiltered = (patch("src.llm.coaching_filter.filter_coaching_frame",
                        side_effect=lambda reply, *_: reply),)
    assert _reply(client, offer, stream=stream, extra=unfiltered) == UNBACKED_OFFER_FALLBACK
    # Control: with a sentence of its own left, the reply is checked.
    assert _reply(client, f"Start small. {offer}", stream=stream, extra=unfiltered) == "Start small."
    assert [e["skip"] for e in entries()] == ["fixed_text", None]


def test_a_reply_to_an_image_is_not_checked(client, entries):
    _turn(client, [
        {"type": "text", "text": "hello there"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ], INVENTED)
    _turn(client, "hello there", INVENTED)  # control: the same reply, no image
    assert [(e["skip"], e["claims"]) for e in entries()] == [("image", 0), (None, 1)]


# --- position ---------------------------------------------------------------------

@BOTH
def test_text_a_coaching_rewrite_adds_is_checked(client, entries, stream):
    _reply(client, "Start small.", stream=stream, extra=(
        patch("src.llm.coaching_filter.filter_coaching_frame", return_value=INVENTED),))
    assert entries()[0]["flags_name_place"] == 1


@BOTH
def test_text_embers_code_adds_is_not_checked(client, entries, stream):
    packet = synthetic_packet()
    packet.web_search_status = "unavailable"
    packet.web_search_reason = "engines_blocked"
    sent = _reply(client, "Start small.", stream=stream, packet=packet)
    assert len(sent) > len("Start small.")  # control: a line was added
    assert entries()[0]["sentences"] == 1


# --- failures ---------------------------------------------------------------------

@BOTH
@pytest.mark.parametrize("target", ["look_up", "_delete_old_logs"])
def test_an_error_leaves_the_reply_intact(client, entries, caplog, stream, target):
    import src.safety.grounding_lookup as lookup

    with caplog.at_level(logging.WARNING):
        sent = _reply(client, INVENTED, stream=stream, extra=(
            patch.object(lookup, target, side_effect=ValueError("SENTINEL_TEXT")),))
    assert sent == INVENTED
    messages = [r.getMessage() for r in caplog.records if "[GROUNDING]" in r.getMessage()]
    assert messages and all("ValueError" in m and "SENTINEL" not in m for m in messages)


# --- privacy ----------------------------------------------------------------------

@BOTH
def test_no_reply_text_name_or_id_reaches_a_log(client, entries, caplog, stream):
    reply = "Your manager Zorblat wanted it by the 14th. You told me Quuxby launched badly."
    with caplog.at_level(logging.DEBUG, logger="ember"):
        _reply(client, reply, stream=stream)
    [entry] = entries()
    assert entry["flags_name_place"] and entry["flags_attributed"]  # control
    written = "".join(p.read_text(encoding="utf-8") for p in entries.folder.iterdir())
    for text in (written, caplog.text):
        for sentinel in ("Zorblat", "Quuxby", "sess_", "fixture-1", "synthetic fixture"):
            assert sentinel not in text


# --- retention --------------------------------------------------------------------

def test_the_first_write_of_a_day_deletes_old_daily_files(client, entries):
    today = datetime.now(timezone.utc).date()

    def day(age):
        return f"{today - timedelta(days=age)}.log"

    keep = [day(90), day(1), "notes.txt", "2020-01-01.json", "2020-13-45.log"]
    folder = entries.folder
    folder.mkdir()
    for name in (*keep, day(91), "2020-01-01.log"):
        (folder / name).write_text("", encoding="utf-8")
    _reply(client, "Start small.", stream=True)
    assert {p.name for p in folder.iterdir()} == {*keep, day(0)}

    # Later writes that day delete nothing.
    (folder / day(91)).write_text("", encoding="utf-8")
    _reply(client, "Start small.", stream=True)
    assert (folder / day(91)).exists()
    assert len(entries()) == 2


def _log_one_line():
    import src.safety.grounding_lookup as lookup

    lookup.log_check(lookup.check_reply("", None, "refusal"),
                     intent="default", stream=True, fixed_text=False)


def _expired_files(folder):
    folder.mkdir()
    paths = [folder / f"2020-01-0{n}.log" for n in (1, 2, 3)]
    for path in paths:
        path.write_text("", encoding="utf-8")
    return paths


def _assert_one_delete_failed(entries, caplog, expired):
    assert sum(path.exists() for path in expired) == 1
    assert len(entries()) == 1
    messages = [r.getMessage() for r in caplog.records if "[GROUNDING]" in r.getMessage()]
    assert messages == ["[GROUNDING] retention delete failed: PermissionError"]


def test_a_file_that_cannot_be_deleted_does_not_stop_retention(entries, caplog, monkeypatch):
    expired = _expired_files(entries.folder)
    real_unlink, refused = Path.unlink, []

    def unlink(self, missing_ok=False):
        if not refused:
            refused.append(self)
            raise PermissionError("SENTINEL_TEXT")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    _log_one_line()
    _assert_one_delete_failed(entries, caplog, expired)


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to delete an open file")
def test_a_held_open_file_does_not_stop_retention(entries, caplog):
    expired = _expired_files(entries.folder)
    with expired[0].open(encoding="utf-8"):
        _log_one_line()
    assert expired[0].exists()
    _assert_one_delete_failed(entries, caplog, expired)


# --- concurrent turns ---------------------------------------------------------------

def test_concurrent_writers_lose_no_line(entries):
    """Turns are locked per conversation, so two conversations can log at once."""
    writers, each = 8, 300
    barrier = threading.Barrier(writers)

    def write():
        barrier.wait()
        for _ in range(each):
            _log_one_line()

    threads = [threading.Thread(target=write) for _ in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(entries()) == writers * each


# --- the old check is gone ----------------------------------------------------------

def _turn_recording_model_calls(client, packet):
    """One streaming turn. Returns its status messages and every request that
    reached an httpx transport after the reply was generated. The transport is
    where the ollama package's sync and async clients both end. The model calls
    that prepare a turn (embedding, intent) come before the reply, and the
    coaching filter, which has its own, is held still."""
    import src.api.openai_adapter as oa

    calls = []

    def answer(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "YES."}},
                              request=request)

    async def answer_async(request):
        return answer(request)

    def generate(*_args, **_kwargs):
        calls.clear()
        yield "Start small."

    packet.web_search_status = "ok"  # a search ran, so `searching` is sent
    with patch.object(httpx.HTTPTransport, "handle_request",
                      lambda self, request: answer(request)), \
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request",
                         lambda self, request: answer_async(request)):
        resp = _post_chat(client, packet=packet, extra_patches=(
            patch.object(oa.llm_adapter, "generate_response_iter", generate),
            patch("src.llm.coaching_filter.filter_coaching_frame",
                  side_effect=lambda reply, *_: reply)))
    statuses = [e["content"] for e in sse_events(resp.text)
                if isinstance(e, dict) and e.get("type") == "status"]
    return statuses, calls


@pytest.mark.parametrize("with_context", [True, False], ids=["context", "no_context"])
def test_no_model_call_and_no_status_message(client, with_context):
    """The model check posted to Ollama over httpx and sent `verifying`; with
    no context it rewrote every reply (`refining`)."""
    packet = synthetic_packet()
    if not with_context:
        packet.memory_items = []
    statuses, calls = _turn_recording_model_calls(client, packet)
    assert statuses == ["searching"]  # control: status messages still work
    assert calls == []


def _sync_model_call():
    ollama.Client().chat(model="m", messages=[])


def _async_model_call():
    asyncio.run(ollama.AsyncClient().chat(model="m", messages=[]))


@pytest.mark.parametrize("model_call", [_sync_model_call, _async_model_call],
                         ids=["sync", "async"])
def test_control_a_model_call_in_the_lookup_is_seen(client, monkeypatch, model_call):
    import src.safety.grounding_lookup as lookup

    real = lookup.look_up

    def look_up(*args):
        model_call()
        return real(*args)

    monkeypatch.setattr(lookup, "look_up", look_up)
    _, calls = _turn_recording_model_calls(client, synthetic_packet())
    assert calls == ["/api/chat"]
