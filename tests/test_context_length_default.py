"""
tests/test_context_length_default.py

GET /model reports the context size Ember uses when the user has not chosen
one (ADR-051), so the UI does not hardcode it. Synthetic temp vaults only;
nothing reaches an Ollama server.
"""

from __future__ import annotations

import json

import pytest

import src.api.main as main
import src.llm.adapter as adapter_module
from src.core import preferences
from src.llm.context_size import num_ctx_for
from tests.test_adapter_context_window import _bare_adapter

_KEY = "context_length_default"
_REMOTE = "http://192.0.2.10:11434"


@pytest.fixture
def client(keyless_client):
    return keyless_client


@pytest.fixture(autouse=True)
def vault(tmp_path, monkeypatch):
    """An empty temp vault, an empty local model list, the local host."""
    monkeypatch.delenv("EMBER_GENERATION_OLLAMA_HOST", raising=False)
    monkeypatch.setattr(preferences, "get_private_vault_path", lambda: tmp_path)
    monkeypatch.setattr(main.ollama, "list", lambda: {"models": []})
    monkeypatch.setattr(adapter_module, "list_generation_models", lambda: [])
    monkeypatch.setattr(main.llm_adapter, "model", "qwen3:8b")
    return tmp_path


def _reported(client):
    response = client.get("/model")
    assert response.status_code == 200
    return response.json()[_KEY]


def _patch(client, body):
    assert client.patch("/v1/preferences", json=body).status_code == 200


def _stored(vault) -> dict:
    return json.loads((vault / "preferences.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("model, host, expected", [
    pytest.param("qwen3:8b", None, 16384, id="local"),
    pytest.param("qwen3:8b", _REMOTE, 32768, id="remote"),
    pytest.param("phi3:mini", None, 3276, id="small-window"),
    pytest.param("unlisted-model:1b", None, 6553, id="unlisted"),
])
def test_reports_the_num_ctx_a_chat_call_sends(client, monkeypatch, model, host, expected):
    if host:
        monkeypatch.setenv("EMBER_GENERATION_OLLAMA_HOST", host)
    monkeypatch.setattr(main.llm_adapter, "model", model)
    sent = []

    def fake_chat(**kwargs):
        sent.append(kwargs["options"]["num_ctx"])
        return {"message": {"content": "ok"}, "done": True, "done_reason": "stop"}

    monkeypatch.setattr("ollama.chat", fake_chat)
    monkeypatch.setattr(adapter_module, "_client_for_host",
                        lambda _host: type("Remote", (), {"chat": staticmethod(fake_chat)}))
    _bare_adapter(model)._chat_ollama("system", "user")

    assert sent == [expected]
    assert _reported(client) == expected


def test_a_saved_preference_does_not_change_the_default(client):
    _patch(client, {"context_length": 24576})
    assert num_ctx_for("qwen3:8b") == 24576  # control: the preference is in use
    assert _reported(client) == 16384


@pytest.mark.parametrize("model, expected", [
    pytest.param("claude-haiku-4-5-20251001", None, id="anthropic"),
    pytest.param("gpt-4o", None, id="openai"),
    pytest.param("qwen3:8b", 16384, id="control-ollama"),
])
def test_a_cloud_model_has_no_default(client, monkeypatch, model, expected):
    monkeypatch.setattr(main.llm_adapter, "model", model)
    assert _reported(client) == expected


def test_reading_the_settings_writes_no_preference(client, vault):
    """test_choosing_a_size_writes_it is the positive control."""
    _reported(client)
    assert client.get("/v1/preferences").json()["context_length"] is None
    assert not (vault / "preferences.json").exists()


def test_choosing_a_size_writes_it(client, vault):
    _patch(client, {"context_length": 8192})
    assert _stored(vault)["context_length"] == 8192


@pytest.mark.parametrize("body, stored, used", [
    pytest.param({"theme": "dark"}, None, 16384, id="other-setting"),
    pytest.param({"theme": "dark", "context_length": 8192}, 8192, 8192, id="control-with-size"),
])
def test_saving_another_setting_stores_no_size(client, vault, body, stored, used):
    _patch(client, body)
    assert _stored(vault)["theme"] == "dark"
    assert _stored(vault).get("context_length") == stored
    assert _KEY not in _stored(vault)
    assert num_ctx_for("qwen3:8b") == used


def test_null_restores_the_default(client):
    _patch(client, {"context_length": 8192})
    assert num_ctx_for("qwen3:8b") == 8192
    _patch(client, {"context_length": None})
    assert num_ctx_for("qwen3:8b") == 16384
