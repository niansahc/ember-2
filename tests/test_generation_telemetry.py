"""
tests/test_generation_telemetry.py

EMBER_GENERATION_DEBUG turns on one [GEN_CALL] line per model call and one
[POSTGEN_LEN] line per step that replaces reply text. Lines carry metadata
only (model, options sent, Ollama's counters and durations), never prompt or
reply text. Off by default. Everything is mocked: no Ollama, no cloud.

All fixtures are synthetic. ASCII only.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import httpx
import pytest

from src.llm import generation_telemetry as telemetry
from src.llm.adapter import LLMAdapter
from src.llm.prompt_guardrail import OLLAMA_NUM_PREDICT

PROMPT_SENTINEL = "PROMPTSENTINEL7Q"
REPLY_SENTINEL = "REPLYSENTINEL4K"
MS = 1_000_000  # Ollama reports durations in nanoseconds


@pytest.fixture
def pinned_version(monkeypatch):
    # The version lookup is its own HTTP call; tests pin its answer.
    monkeypatch.setattr(telemetry, "ollama_version", lambda host: "0.0.test")


@pytest.fixture
def telemetry_on(monkeypatch, pinned_version):
    monkeypatch.setenv("EMBER_GENERATION_DEBUG", "true")


def _bare_adapter(model="synthetic-model:1b"):
    adapter = LLMAdapter.__new__(LLMAdapter)
    adapter.model = model
    return adapter


def _ollama_reply(text=REPLY_SENTINEL + " a synthetic reply."):
    return {
        "message": {"content": text},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 561,
        "eval_count": 42,
        "load_duration": 3400 * MS,
        "total_duration": 5600 * MS,
    }


@contextmanager
def _ollama(adapter, fake_chat):
    with patch("ollama.chat", side_effect=fake_chat), \
            patch.object(adapter, "_get_num_ctx", return_value=8192):
        yield


def _gen_call_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("[GEN_CALL]")]


def _fields(line: str) -> dict[str, str]:
    return dict(part.split("=", 1) for part in line.split()[1:] if "=" in part)


# --- main generation, non-streaming --------------------------------------

def test_main_call_logs_one_line_with_the_response_metadata(telemetry_on, caplog):
    adapter = _bare_adapter()
    with _ollama(adapter, lambda **kw: _ollama_reply()), \
            caplog.at_level("INFO", logger="ember.telemetry"):
        adapter._chat_ollama("system " + PROMPT_SENTINEL, "user " + PROMPT_SENTINEL, think=False)

    lines = _gen_call_lines(caplog)
    assert len(lines) == 1
    f = _fields(lines[0])
    assert f["tag"] == "GEN" and f["step"] == "answer"
    assert f["outcome"] == "ok"
    assert f["provider"] == "ollama"
    assert f["ollama"] == "0.0.test"
    assert f["endpoint"] == "/api/chat"
    assert f["stream"] == "false"
    assert f["model"] == "synthetic-model:1b"
    assert f["num_ctx"] == "8192"
    assert f["num_predict"] == str(OLLAMA_NUM_PREDICT)
    assert f["think"] == "False"
    assert f["done_reason"] == "stop"
    assert f["prompt_eval"] == "561"
    assert f["eval"] == "42"
    assert f["load_ms"] == "3400"
    assert f["total_ms"] == "5600"
    assert f["stream_clean"] == "true"
    assert int(f["ms"]) >= 0
    assert "host" in f


def test_off_by_default_logs_nothing(monkeypatch, caplog):
    """Absence test; test_main_call_logs_one_line_with_the_response_metadata
    is its positive control (same call, flag on, one line)."""
    monkeypatch.delenv("EMBER_GENERATION_DEBUG", raising=False)
    adapter = _bare_adapter()
    with _ollama(adapter, lambda **kw: _ollama_reply()), \
            caplog.at_level("DEBUG"):
        reply = adapter._chat_ollama("system", "user")
    assert reply.startswith(REPLY_SENTINEL)
    assert _gen_call_lines(caplog) == []


def test_flag_is_read_at_call_time(monkeypatch, pinned_version, caplog):
    adapter = _bare_adapter()
    with _ollama(adapter, lambda **kw: _ollama_reply()), \
            caplog.at_level("INFO", logger="ember.telemetry"):
        monkeypatch.delenv("EMBER_GENERATION_DEBUG", raising=False)
        adapter._chat_ollama("system", "user")
        monkeypatch.setenv("EMBER_GENERATION_DEBUG", "1")
        adapter._chat_ollama("system", "user")
    assert len(_gen_call_lines(caplog)) == 1


def test_prompt_and_reply_text_never_reach_the_log(telemetry_on, caplog):
    adapter = _bare_adapter()
    with _ollama(adapter, lambda **kw: _ollama_reply()), caplog.at_level("DEBUG"):
        adapter._chat_ollama("system " + PROMPT_SENTINEL, "user " + PROMPT_SENTINEL)
    assert _gen_call_lines(caplog)
    assert PROMPT_SENTINEL not in caplog.text
    assert REPLY_SENTINEL not in caplog.text


def _stream_chunks(final_done=True):
    chunks = [{"message": {"content": "A synthetic "}, "done": False},
              {"message": {"content": "reply."}, "done": False}]
    if final_done:
        chunks.append({"message": {"content": ""}, "done": True, "done_reason": "stop",
                       "prompt_eval_count": 300, "eval_count": 7,
                       "load_duration": 5 * MS, "total_duration": 900 * MS})
    return iter(chunks)


def test_stream_logs_one_line_after_a_clean_end(telemetry_on, caplog):
    adapter = _bare_adapter()
    with _ollama(adapter, lambda **kw: _stream_chunks()), \
            caplog.at_level("INFO", logger="ember.telemetry"):
        chunks = list(adapter._chat_ollama_stream("system", "user"))
    assert "".join(chunks) == "A synthetic reply."
    lines = _gen_call_lines(caplog)
    assert len(lines) == 1
    f = _fields(lines[0])
    assert f["stream"] == "true"
    assert f["stream_clean"] == "true"
    assert f["done_reason"] == "stop"
    assert f["eval"] == "7"
    assert f["load_ms"] == "5"
    assert f["think"] == "unset"


def test_stream_that_ends_without_done_is_not_clean(telemetry_on, caplog):
    adapter = _bare_adapter()
    with _ollama(adapter, lambda **kw: _stream_chunks(final_done=False)), \
            caplog.at_level("INFO", logger="ember.telemetry"):
        chunks = list(adapter._chat_ollama_stream("system", "user"))
    assert "".join(chunks) == "A synthetic reply."
    f = _fields(_gen_call_lines(caplog)[0])
    assert f["stream_clean"] == "false"
    assert f["done_reason"] == "na"


def test_stream_closed_by_the_consumer_is_logged_as_closed(telemetry_on, caplog):
    adapter = _bare_adapter()
    with _ollama(adapter, lambda **kw: _stream_chunks()), \
            caplog.at_level("INFO", logger="ember.telemetry"):
        gen = adapter._chat_ollama_stream("system", "user")
        next(gen)
        gen.close()
    f = _fields(_gen_call_lines(caplog)[0])
    assert f["outcome"] == "closed"
    assert f["stream_clean"] == "false"


def test_failed_call_logs_the_exception_type_and_reraises(telemetry_on, caplog):
    adapter = _bare_adapter()

    def boom(**kw):
        raise ConnectionError("ERRSENTINEL9")

    with _ollama(adapter, boom), caplog.at_level("INFO", logger="ember.telemetry"), \
            pytest.raises(ConnectionError):
        adapter._chat_ollama("system", "user")
    line = _gen_call_lines(caplog)[0]
    assert "outcome=error type=ConnectionError" in line
    assert "ERRSENTINEL9" not in line


def test_aux_call_logs_its_tag_step_and_options(telemetry_on, caplog):
    from src.llm.aux_client import aux_chat

    with patch("ollama.chat", return_value=_ollama_reply()), \
            caplog.at_level("INFO", logger="ember.telemetry"):
        aux_chat(tag="COACHING_FILTER", step="rewrite", timeout_s=45,
                 model="aux-model:1b", messages=[{"role": "user", "content": PROMPT_SENTINEL}],
                 options={"temperature": 0.3, "num_predict": 500})
    f = _fields(_gen_call_lines(caplog)[0])
    assert f["tag"] == "COACHING_FILTER" and f["step"] == "rewrite"
    assert f["model"] == "aux-model:1b"
    assert f["num_ctx"] == "unset"
    assert f["num_predict"] == "500"
    assert f["host"] == "http://127.0.0.1:11434"
    assert PROMPT_SENTINEL not in caplog.text


def _fake_async_post(reply: dict):
    async def fake_post(self, url, json=None, **kwargs):
        return httpx.Response(200, json=reply, request=httpx.Request("POST", url))
    return fake_post


def test_grounding_check_and_revision_each_log_a_line(telemetry_on, caplog, monkeypatch):
    from src.safety.grounding_check import run_grounding_check, run_revision_pass

    reply = {**_ollama_reply(""), "done_reason": "length", "eval_count": 50}
    monkeypatch.setattr(httpx.AsyncClient, "post", _fake_async_post(reply))
    with caplog.at_level("INFO", logger="ember.telemetry"):
        asyncio.run(run_grounding_check(PROMPT_SENTINEL, "a synthetic record"))
        asyncio.run(run_revision_pass(PROMPT_SENTINEL, "a synthetic claim"))
    check, revision = (_fields(line) for line in _gen_call_lines(caplog))
    assert (check["tag"], check["step"]) == ("GROUNDING", "check")
    assert check["ollama"] == "0.0.test"
    assert check["num_predict"] == "50" and check["think"] == "unset"
    assert check["done_reason"] == "length" and check["eval"] == "50"
    assert (revision["tag"], revision["step"]) == ("GROUNDING", "revision")
    assert revision["num_predict"] == "unset" and revision["num_ctx"] == "unset"
    assert PROMPT_SENTINEL not in caplog.text


def test_grounding_looks_up_the_version_off_the_event_loop(telemetry_on, caplog, monkeypatch):
    """The version lookup is a blocking GET; on the grounding path it runs
    in a worker thread, so a slow or dead host never stalls the loop."""
    import threading

    from src.safety.grounding_check import run_revision_pass

    lookup_threads = []

    def recording_version(host):
        lookup_threads.append(threading.current_thread())
        return "0.0.off-loop"

    async def timeout_post(self, url, json=None, **kwargs):
        raise httpx.ReadTimeout("synthetic", request=httpx.Request("POST", url))

    monkeypatch.setattr(telemetry, "ollama_version", recording_version)
    monkeypatch.setattr(httpx.AsyncClient, "post", timeout_post)
    with caplog.at_level("INFO", logger="ember.telemetry"):
        asyncio.run(run_revision_pass("original", "claim"))
    assert lookup_threads, "the lookup must run"
    assert threading.main_thread() not in lookup_threads
    assert _fields(_gen_call_lines(caplog)[0])["ollama"] == "0.0.off-loop"


def test_grounding_revision_failure_logs_the_outcome(telemetry_on, caplog, monkeypatch):
    from src.safety.grounding_check import run_revision_pass

    async def timeout_post(self, url, json=None, **kwargs):
        raise httpx.ReadTimeout("synthetic", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", timeout_post)
    with caplog.at_level("INFO", logger="ember.telemetry"):
        assert asyncio.run(run_revision_pass("original", "claim")) == "original"
    assert _fields(_gen_call_lines(caplog)[0])["outcome"] == "timeout"


def _state_extract():
    from src.state.state_extractor import StateExtractor
    StateExtractor(model="aux-model:1b")._do_extract(" ".join(["word"] * 12), "reply")


def _lodestone_stage():
    from src.reflection import lodestone_synthesis
    lodestone_synthesis._ollama_text("prompt", 30)


def _deviation_second_pass():
    from src.safety import deviation_detector
    deviation_detector._run_second_pass({"name": "synthetic", "markers": ["m"]}, "current")


def _reflection_synthesis():
    from src.reflection import generate_reflection
    generate_reflection._llm_synthesize(
        [{"text": "a synthetic record", "timestamp": "2026-03-15T10-00-00"}],
        "{records}{record_count}{window_start}{window_end}{source_types}", "journal")


def _session_reflection():
    from src.reflection import session_reflection
    turns = [{"user": "a synthetic question", "assistant": "a synthetic answer"}] * 5
    with patch.object(session_reflection, "write_memory", return_value=None):
        session_reflection.generate_session_reflection(
            turns, session_id="sess_test_001", model="aux-model:1b")


# One call per module that uses the module-level ollama.chat directly, with
# the patch target its own tests use. Each callable makes exactly one call.
_BACKGROUND = {
    "STATE_EXTRACT": ("src.state.state_extractor.ollama.chat", _state_extract),
    "LODESTONE_SYNTHESIS": ("ollama.chat", _lodestone_stage),
    "DEVIATION": ("ollama.chat", _deviation_second_pass),
    "REFLECTION": ("ollama.chat", _reflection_synthesis),
    "SESSION_REFLECT": ("src.reflection.session_reflection.ollama.chat", _session_reflection),
}


@pytest.mark.parametrize("tag", list(_BACKGROUND))
def test_background_callers_log_a_line(telemetry_on, caplog, tag):
    target, call = _BACKGROUND[tag]
    with patch(target, return_value=_ollama_reply('{"extractions": []}')), \
            caplog.at_level("INFO", logger="ember.telemetry"):
        call()
    lines = _gen_call_lines(caplog)
    assert len(lines) == 1
    assert _fields(lines[0])["tag"] == tag


class _FakeStream:
    """Stand-in for the httpx.stream context manager: yields SSE lines."""

    def __init__(self, lines):
        self.status_code = 200
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_lines(self):
        yield from self._lines


def _cloud_adapter(model):
    adapter = _bare_adapter(model=model)
    adapter._get_provider_api_key = lambda provider: "synthetic-key"
    return adapter


def test_anthropic_call_logs_stop_reason_and_tokens(telemetry_on, caplog):
    body = {"content": [{"text": REPLY_SENTINEL}], "stop_reason": "max_tokens",
            "usage": {"input_tokens": 900, "output_tokens": 4096}}
    adapter = _cloud_adapter("claude-synthetic")
    with patch("src.llm.adapter.httpx.post",
               return_value=httpx.Response(200, json=body,
                                           request=httpx.Request("POST", "https://x"))), \
            caplog.at_level("INFO", logger="ember.telemetry"):
        adapter._chat_anthropic("system " + PROMPT_SENTINEL, "user")
    f = _fields(_gen_call_lines(caplog)[0])
    assert f["provider"] == "anthropic" and f["stream"] == "false"
    assert f["done_reason"] == "max_tokens"
    assert f["prompt_eval"] == "900" and f["eval"] == "4096"
    assert f["max_tokens"] == "4096"
    assert f["stream_clean"] == "true"
    assert PROMPT_SENTINEL not in caplog.text and REPLY_SENTINEL not in caplog.text


_ANTHROPIC_EVENTS = [
    {"type": "message_start", "message": {"usage": {"input_tokens": 50}}},
    {"type": "content_block_delta", "delta": {"text": "A synthetic reply."}},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"},
     "usage": {"output_tokens": 6}},
    {"type": "message_stop"},
]


@pytest.mark.parametrize("cut,clean", [(len(_ANTHROPIC_EVENTS), "true"), (3, "false")])
def test_anthropic_stream_is_clean_only_after_message_stop(telemetry_on, caplog, cut, clean):
    adapter = _cloud_adapter("claude-synthetic")
    lines = [f"data: {json.dumps(e)}" for e in _ANTHROPIC_EVENTS[:cut]]
    with patch("src.llm.adapter.httpx.stream", return_value=_FakeStream(lines)), \
            caplog.at_level("INFO", logger="ember.telemetry"):
        text = "".join(adapter._chat_anthropic_stream("system", "user"))
    assert text == "A synthetic reply."
    f = _fields(_gen_call_lines(caplog)[0])
    assert f["stream_clean"] == clean
    assert f["done_reason"] == "end_turn"
    assert (f["prompt_eval"], f["eval"]) == ("50", "6")


def test_openai_calls_log_finish_reason(telemetry_on, caplog):
    body = {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 4096}}
    adapter = _cloud_adapter("gpt-synthetic")
    chunks = [
        f"data: {json.dumps({'choices': [{'delta': {'content': 'x'}}]})}",
        f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}]})}",
        "data: [DONE]",
    ]
    with patch("src.llm.adapter.httpx.post",
               return_value=httpx.Response(200, json=body,
                                           request=httpx.Request("POST", "https://x"))), \
            patch("src.llm.adapter.httpx.stream", return_value=_FakeStream(chunks)), \
            caplog.at_level("INFO", logger="ember.telemetry"):
        adapter._chat_openai("system", "user")
        assert "".join(adapter._chat_openai_stream("system", "user")) == "x"
    plain, streamed = (_fields(line) for line in _gen_call_lines(caplog))
    assert plain["provider"] == "openai" and plain["done_reason"] == "length"
    assert plain["eval"] == "4096"
    assert plain["stream_clean"] == "true"
    assert streamed["stream"] == "true" and streamed["done_reason"] == "stop"
    assert streamed["stream_clean"] == "true"


def test_failed_cloud_call_is_not_clean(telemetry_on, caplog):
    adapter = _cloud_adapter("claude-synthetic")
    with patch("src.llm.adapter.httpx.post",
               return_value=httpx.Response(500, text="x",
                                           request=httpx.Request("POST", "https://x"))), \
            caplog.at_level("INFO", logger="ember.telemetry"), pytest.raises(ValueError):
        adapter._chat_anthropic("system", "user")
    f = _fields(_gen_call_lines(caplog)[0])
    assert f["outcome"] == "error" and f["stream_clean"] == "false"


# --- [POSTGEN_LEN] ---------------------------------------------------------

def _postgen_lines(caplog) -> dict[str, dict[str, str]]:
    out = {}
    for record in caplog.records:
        message = record.getMessage()
        if message.startswith("[POSTGEN_LEN]"):
            f = _fields(message)
            out[f["step"]] = f
    return out


def test_text_step_line_reports_lengths_and_termination(telemetry_on, caplog):
    with caplog.at_level("INFO", logger="ember.telemetry"):
        telemetry.log_text_step("coaching_filter", "One. Two " + REPLY_SENTINEL, "One. Two")
        telemetry.log_text_step("grounding_revision", "abc", "One.")
    lines = _postgen_lines(caplog)
    assert lines["coaching_filter"] == {
        "step": "coaching_filter", "before": str(len("One. Two " + REPLY_SENTINEL)),
        "after": "8", "ends_terminated": "false"}
    assert lines["grounding_revision"]["ends_terminated"] == "true"
    assert REPLY_SENTINEL not in caplog.text


def test_text_step_is_silent_when_off(monkeypatch, caplog):
    """Absence test; the test above is its positive control."""
    monkeypatch.delenv("EMBER_GENERATION_DEBUG", raising=False)
    with caplog.at_level("DEBUG"):
        telemetry.log_text_step("coaching_filter", "a", "b")
    assert _postgen_lines(caplog) == {}


def test_streaming_turn_logs_each_text_step(telemetry_on, keyless_client, caplog):
    from tests.test_generation_failure_stream import _post

    draft = "A synthetic draft reply that runs for two sentences. " + REPLY_SENTINEL + " ends."
    revised = "A synthetic draft reply."

    async def fake_revision(response, claims, model="qwen3:8b"):
        return revised

    with caplog.at_level("INFO", logger="ember.telemetry"):
        resp = _post(keyless_client, stream=True, iter_items=[draft], extra=(
            patch("src.safety.grounding_check.run_grounding_check",
                  return_value=(False, "claim")),
            patch("src.safety.grounding_check.run_revision_pass", side_effect=fake_revision),
        ))
    assert resp.status_code == 200
    lines = _postgen_lines(caplog)
    assert lines["grounding_revision"]["before"] == str(len(draft))
    assert lines["grounding_revision"]["after"] == str(len(revised))
    for step in ("coaching_filter", "postgen_pipeline", "store_reply"):
        assert step in lines
    assert REPLY_SENTINEL not in caplog.text


def test_generation_logs_the_think_strip_step(telemetry_on, caplog):
    from src.context.models import ContextPacket
    from src.safety.models import SafetyTriggerResult

    adapter = _bare_adapter()
    adapter.policy_service = MagicMock()
    adapter.policy_service.evaluate_trigger.return_value = SafetyTriggerResult(
        triggered=False, triggered_by=[])
    adapter._maybe_compress_buffer = MagicMock()
    buf = MagicMock(question_suppressed=False)
    packet = ContextPacket(user_message="a synthetic question")
    raw = "<think>reasoning</think>A synthetic answer."
    with _ollama(adapter, lambda **kw: _ollama_reply(raw)), \
            patch.object(adapter, "_prepare_turn_prompt", return_value=(buf, "system", packet)), \
            caplog.at_level("INFO", logger="ember.telemetry"):
        items = list(adapter.generate_response_iter(packet, thinking=False))
    assert items[-1] == "A synthetic answer."
    line = _postgen_lines(caplog)["think_strip"]
    assert (line["before"], line["after"]) == (str(len(raw)), str(len("A synthetic answer.")))


def test_ollama_version_is_unknown_and_uncached_when_unreachable(monkeypatch):
    calls = []

    def fake_get(url, timeout):
        calls.append(url)
        raise ConnectionError("down")

    monkeypatch.setattr(telemetry.httpx, "get", fake_get)
    monkeypatch.setattr(telemetry, "_versions", {})
    assert telemetry.ollama_version("http://127.0.0.1:11434") == "unknown"
    assert telemetry.ollama_version("http://127.0.0.1:11434") == "unknown"
    assert calls == ["http://127.0.0.1:11434/api/version"] * 2


def test_ollama_version_is_cached_per_host_after_success(monkeypatch):
    calls = []

    def fake_get(url, timeout):
        calls.append(url)
        return httpx.Response(200, json={"version": "0.0.test"},
                              request=httpx.Request("GET", url))

    monkeypatch.setattr(telemetry.httpx, "get", fake_get)
    monkeypatch.setattr(telemetry, "_versions", {})
    for _ in range(3):
        assert telemetry.ollama_version("http://host-a:11434") == "0.0.test"
    assert telemetry.ollama_version("http://host-b:11434") == "0.0.test"
    assert calls == ["http://host-a:11434/api/version", "http://host-b:11434/api/version"]


def test_privacy_control_a_metadata_sentinel_does_reach_the_log(telemetry_on, caplog):
    """Positive control for the test above: the same capture sees a
    sentinel placed in a logged field, so its absence there is meaningful."""
    adapter = _bare_adapter(model="model-" + PROMPT_SENTINEL)
    with _ollama(adapter, lambda **kw: _ollama_reply()), caplog.at_level("DEBUG"):
        adapter._chat_ollama("system", "user")
    assert PROMPT_SENTINEL in caplog.text
