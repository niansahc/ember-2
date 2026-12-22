"""
tests/test_shared_num_ctx.py

Ollama reloads a model whenever a call asks for a different num_ctx than the
loaded one, so every chat call to the same model on the same host must send
the same value (ADR-051).

Each call site is run with a fake Ollama and its request recorded. Nothing
reaches an Ollama server.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

import src.core.preferences as preferences
import src.llm.adapter as adapter_module
import src.llm.intent_classifier as intent_classifier
import src.reflection.lodestone_synthesis as lodestone_synthesis
import src.safety.deviation_detector as deviation_detector
from src.llm.adapter import LLMAdapter
from src.llm.vision_service import VisionService
from src.safety.grounding_check import run_grounding_check, run_revision_pass
from tests.test_auxiliary_think import (
    _run_coaching_rewrite,
    _run_identity_check,
    _run_identity_rewrite,
    _run_monthly_synthesis,
    _run_review,
    _run_session_reflection,
    _run_state_extract,
    _run_summarize,
)

_SRC = Path(__file__).resolve().parents[1] / "src"
_MODEL = "qwen3:8b"
_REMOTE = "http://192.0.2.10:11434"
_REPLY = {
    "message": {"content": "YES synthetic reply"}, "done": True, "done_reason": "stop",
}


def _chat_adapter(model: str = _MODEL) -> LLMAdapter:
    adapter = LLMAdapter.__new__(LLMAdapter)
    adapter.model = model
    return adapter


def _run_answer():
    _chat_adapter()._chat_ollama("system", "user")


def _run_answer_stream():
    list(_chat_adapter()._chat_ollama_stream("system", "user"))


def _run_stage3():
    with pytest.raises(ValueError):  # the canned reply is not a JSON label
        intent_classifier._stage3_llm_call("synthetic query")


def _run_grounding_check():
    asyncio.run(run_grounding_check("Synthetic reply.", "Synthetic record."))


def _run_revision():
    asyncio.run(run_revision_pass("Synthetic reply.", "Synthetic claim."))


def _run_lodestone_inference():
    from src.api.main import _extract_lodestone_value

    _extract_lodestone_value("Synthetic answer.")


def _run_onboarding_format():
    from src.onboarding.service import OnboardingService

    OnboardingService.__new__(OnboardingService)._format_answer("Synthetic answer.", "work")


def _run_lodestone_synthesis():
    lodestone_synthesis._ollama_text("Synthetic prompt.", num_predict=30)


def _run_deviation():
    deviation_detector._run_second_pass(
        {"name": "synthetic", "markers": ["synthetic marker"]}, "Synthetic reply.")


def _run_vision():
    VisionService(model=_MODEL).analyze(["c3ludGhldGlj"])


_ANSWER_SITES = {"answer": _run_answer, "answer_stream": _run_answer_stream}
_AUX_SITES = {
    "stage3": _run_stage3,
    "grounding_check": _run_grounding_check,
    "grounding_revision": _run_revision,
    "review": _run_review,
    "buffer_summary": _run_summarize,
    "identity_check": _run_identity_check,
    "identity_rewrite": _run_identity_rewrite,
    "coaching_rewrite": _run_coaching_rewrite,
    "lodestone_inference": _run_lodestone_inference,
    "onboarding_format": _run_onboarding_format,
    "vision": _run_vision,
    "monthly_synthesis": _run_monthly_synthesis,
    "lodestone_synthesis": _run_lodestone_synthesis,
    "session_reflection": _run_session_reflection,
    "deviation": _run_deviation,
    "state_extract": _run_state_extract,
}


@pytest.fixture
def sent(monkeypatch):
    """Requests every site sent, as (model, num_ctx or "unset")."""
    requests: list[tuple[str, object]] = []

    def record(request):
        options = request.get("options") or {}
        requests.append((request["model"], options.get("num_ctx", "unset")))

    def fake_chat(**kwargs):
        record(kwargs)
        return iter([_REPLY]) if kwargs.get("stream") else _REPLY

    async def fake_post(self, url, json=None, **kwargs):
        record(json)
        return httpx.Response(200, json=_REPLY, request=httpx.Request("POST", url))

    class RemoteClient:
        chat = staticmethod(fake_chat)

    monkeypatch.setattr("ollama.chat", fake_chat)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    monkeypatch.setattr(adapter_module, "_client_for_host", lambda host: RemoteClient)
    monkeypatch.setattr("src.core.config.get_ember_model", lambda: _MODEL)
    return requests


def _set_preference(monkeypatch, value):
    monkeypatch.setattr(preferences, "get", lambda key, default=None, vault_path=None:
                        value if key == "context_length" else default)


def _collect(sites, sent) -> dict[str, object]:
    """num_ctx each site sent, checked to be one request for _MODEL."""
    seen = {}
    for name, run in sites.items():
        sent.clear()
        run()
        assert [model for model, _ in sent] == [_MODEL], (name, sent)
        seen[name] = sent[0][1]
    return seen


@pytest.mark.parametrize("preference, expected", [
    pytest.param(None, 16384, id="default"),
    pytest.param(24576, 24576, id="preference"),
])
def test_every_call_for_a_model_sends_the_same_num_ctx(sent, monkeypatch, preference, expected):
    _set_preference(monkeypatch, preference)
    seen = _collect({**_ANSWER_SITES, **_AUX_SITES}, sent)
    assert seen == dict.fromkeys(seen, expected)


@pytest.mark.parametrize("preference, remote_expected", [
    pytest.param(None, 32768, id="default"),
    pytest.param(24576, 24576, id="preference"),
])
def test_a_remote_generation_host_keeps_its_own_value(sent, monkeypatch, preference, remote_expected):
    """The preference sizes the host that generates; local auxiliary calls
    keep the local default."""
    monkeypatch.setenv("EMBER_GENERATION_OLLAMA_HOST", _REMOTE)
    _set_preference(monkeypatch, preference)
    answers = _collect(_ANSWER_SITES, sent)
    aux = _collect(_AUX_SITES, sent)
    assert answers == dict.fromkeys(answers, remote_expected)
    assert aux == dict.fromkeys(aux, 16384)


@pytest.mark.parametrize("host", ["127.0.0.1:11434", "localhost", "http://LOCALHOST:11434/"])
def test_a_generation_host_that_is_the_local_one_counts_as_local(sent, monkeypatch, host):
    monkeypatch.setenv("EMBER_GENERATION_OLLAMA_HOST", host)
    _set_preference(monkeypatch, None)
    seen = _collect({**_ANSWER_SITES, "review": _run_review}, sent)
    assert seen == dict.fromkeys(seen, 16384)


# ---------------------------------------------------------------------------
# Source guard: a new chat call has to send the shared value
# ---------------------------------------------------------------------------


def _is_chat_request(node) -> bool:
    """A call or dict that carries an Ollama chat request: any call or dict
    display with both `model` and `messages`."""
    if isinstance(node, ast.Call):
        names = {k.arg for k in node.keywords}
    elif isinstance(node, ast.Dict):
        names = {k.value for k in node.keys if isinstance(k, ast.Constant)}
    else:
        return False
    return {"model", "messages"} <= names


def _options_of(node):
    if isinstance(node, ast.Call):
        return next((k.value for k in node.keywords if k.arg == "options"), None)
    return next((v for k, v in zip(node.keys, node.values)
                 if isinstance(k, ast.Constant) and k.value == "options"), None)


def _requests_without_num_ctx(source: str) -> list[int]:
    """Lines of chat requests whose options dict display has no num_ctx."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if not _is_chat_request(node):
            continue
        options = _options_of(node)
        keys = options.keys if isinstance(options, ast.Dict) else []
        if not any(isinstance(k, ast.Constant) and k.value == "num_ctx" for k in keys):
            lines.append(node.lineno)
    return lines


# The cloud provider bodies: model and messages, but not Ollama requests.
_CLOUD_FUNCTIONS = {"_chat_anthropic", "_chat_anthropic_stream", "_chat_openai", "_chat_openai_stream"}


def _without_cloud(source: str) -> str:
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in _CLOUD_FUNCTIONS:
            node.body = [ast.Pass()]
    return ast.unparse(tree)


def test_every_chat_request_in_src_sends_num_ctx():
    found = {}
    for file in sorted(_SRC.rglob("*.py")):
        source = file.read_text(encoding="utf-8-sig")
        lines = _requests_without_num_ctx(_without_cloud(source))
        if lines:
            found[file.relative_to(_SRC).as_posix()] = len(lines)
    assert found == {}


@pytest.mark.parametrize("call, flagged", [
    pytest.param("ollama.chat(model=m, messages=[])", True, id="control-no-options"),
    pytest.param("aux_chat(model=m, messages=[], options={'temperature': 0})", True, id="control-aux-call"),
    pytest.param("post({'model': m, 'messages': []})", True, id="control-raw-body"),
    pytest.param("ollama.chat(model=m, messages=[], options={'num_ctx': n})", False, id="with-num-ctx"),
    pytest.param("ollama.embed(model=m, input=t)", False, id="embedding"),
])
def test_scanner(call, flagged):
    assert _requests_without_num_ctx(call) == ([1] if flagged else [])
