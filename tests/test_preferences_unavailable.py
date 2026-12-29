"""
tests/test_preferences_unavailable.py

A preferences file that exists but cannot be read must not look like a new
vault: reads and updates fail, the settings endpoints return 503, and the file
is left as it was. Chat keeps falling back to defaults (ADR-039).

Synthetic data in temp vaults only.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from src.core import preferences
from tests.test_generation_failure_stream import _post_chat

_GOOD = json.dumps({
    "lock_on_launch": True,
    "conversational_style": "casual",
}).encode()

_DAMAGED = {
    "empty": b"",
    "truncated": _GOOD[:-5],
    "list": b"[]",
    "null": b"null",
    "nul-bytes": b"\x00" * 64,
    "bom": b"\xef\xbb\xbf" + _GOOD,
    "invalid-utf8": b'{"conversational_style": "\xff\xfe"}',
}

_DETAIL = {"detail": "Preferences unavailable"}

_ENDPOINTS = [
    ("GET", "/v1/preferences", None),
    ("PATCH", "/v1/preferences", {"theme": "dark"}),
    ("GET", "/v1/settings/bare-mode", None),
    ("POST", "/v1/settings/bare-mode", {"bare_mode": True}),
    ("GET", "/v1/settings/vault-enabled", None),
    ("POST", "/v1/settings/vault-enabled", {"vault_toggle_enabled": False}),
    ("GET", "/v1/settings/thinking", None),
    ("POST", "/v1/settings/thinking", {"enabled": True}),
]


@pytest.fixture
def prefs_file(tmp_path, monkeypatch) -> Path:
    """The preferences file of a temp vault, holding good content."""
    monkeypatch.setattr(preferences, "get_private_vault_path", lambda: tmp_path)
    path = tmp_path / "preferences.json"
    path.write_bytes(_GOOD)
    return path


@pytest.fixture(params=list(_DAMAGED))
def damaged_file(request, prefs_file) -> Path:
    prefs_file.write_bytes(_DAMAGED[request.param])
    return prefs_file


@pytest.fixture
def denied_file(prefs_file, monkeypatch) -> Path:
    """Good content that the process may not open for reading."""
    real_open = Path.open

    def deny(self, mode="r", *args, **kwargs):
        if self == prefs_file and mode == "r":
            raise PermissionError("synthetic")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny)
    return prefs_file


# --- the store ---------------------------------------------------------------

def test_read_raises_on_a_damaged_file(damaged_file):
    with pytest.raises(preferences.PreferencesUnavailableError):
        preferences.read()


def test_read_raises_when_access_is_denied(denied_file):
    with pytest.raises(preferences.PreferencesUnavailableError):
        preferences.read()


def test_read_returns_stored_values_from_a_good_file(prefs_file):
    """Positive control for the two tests above."""
    assert preferences.read()["lock_on_launch"] is True


def test_read_of_a_missing_file_returns_defaults(prefs_file):
    prefs_file.unlink()
    assert preferences.read() == preferences.PREFERENCE_DEFAULTS


_SAVES = [
    pytest.param(lambda: preferences.update({"theme": "dark"}), id="update"),
    pytest.param(lambda: preferences.write("theme", "dark"), id="write"),
]


@pytest.mark.parametrize("save", _SAVES)
def test_saves_leave_a_damaged_file_unchanged(damaged_file, save):
    before = damaged_file.read_bytes()
    with pytest.raises(preferences.PreferencesUnavailableError):
        save()
    assert damaged_file.read_bytes() == before


@pytest.mark.parametrize("save", _SAVES)
def test_saves_leave_a_denied_file_unchanged(denied_file, save):
    with pytest.raises(preferences.PreferencesUnavailableError):
        save()
    assert denied_file.read_bytes() == _GOOD


@pytest.mark.parametrize("save", _SAVES)
def test_saves_change_a_good_file(prefs_file, save):
    """Positive control for the two tests above: the same call does write."""
    save()
    stored = json.loads(prefs_file.read_bytes())
    assert stored["theme"] == "dark"
    assert stored["lock_on_launch"] is True


def test_get_falls_back_to_defaults_on_a_damaged_file(damaged_file):
    """Chat reads through get(), so a damaged file must not raise there."""
    assert preferences.get("conversational_style") == "balanced"
    assert preferences.get("unknown_key", "fallback") == "fallback"
    assert preferences.generation_thinking_enabled() is False


def test_get_returns_the_stored_value_from_a_good_file(prefs_file):
    """Positive control for the fallback above."""
    assert preferences.get("conversational_style") == "casual"


def test_the_log_names_the_error_type_only(prefs_file, caplog):
    prefs_file.write_bytes(b'{"secret-marker": ')
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(preferences.PreferencesUnavailableError):
            preferences.read()
    assert "[PREFERENCES] stored preferences unavailable: JSONDecodeError" in caplog.text
    assert "secret-marker" not in caplog.text
    assert str(prefs_file.parent) not in caplog.text


# --- reads and saves do not overlap ------------------------------------------

def test_a_read_waits_for_a_save_in_progress(prefs_file, monkeypatch):
    """On Windows a read that overlaps os.replace can be refused, which would
    now be reported as a damaged file."""
    saving, release, read_done = (threading.Event() for _ in range(3))
    real_write = preferences.safe_write_json
    seen: dict = {}

    def held_write(path, data):
        saving.set()
        assert release.wait(10)
        return real_write(path, data)

    def reader():
        seen.update(preferences.read())
        read_done.set()

    monkeypatch.setattr(preferences, "safe_write_json", held_write)
    saver = threading.Thread(target=preferences.update, args=({"theme": "dark"},))
    saver.start()
    assert saving.wait(10)
    read_thread = threading.Thread(target=reader)
    read_thread.start()
    try:
        assert not read_done.wait(0.3)
    finally:
        release.set()
        saver.join(10)
        read_thread.join(10)
    # Control: the read does finish once the save is released, with its value.
    assert read_done.is_set()
    assert seen["theme"] == "dark"


# --- the API -----------------------------------------------------------------

@pytest.fixture
def client(keyless_client, monkeypatch):
    from src.llm import adapter

    monkeypatch.setattr(adapter, "model_supports_thinking", lambda model: True)
    return keyless_client


@pytest.mark.parametrize("method, path, body", _ENDPOINTS)
def test_endpoints_return_503_on_a_damaged_file(client, prefs_file, method, path, body):
    prefs_file.write_bytes(_DAMAGED["truncated"])
    response = client.request(method, path, json=body)
    assert response.status_code == 503
    assert response.json() == _DETAIL
    assert prefs_file.read_bytes() == _DAMAGED["truncated"]


@pytest.mark.parametrize("method, path, body", _ENDPOINTS)
def test_endpoints_return_200_on_a_good_file(client, prefs_file, method, path, body):
    """Positive control for the 503 test: only the file content differs."""
    response = client.request(method, path, json=body)
    assert response.status_code == 200
    if body is not None:
        assert prefs_file.read_bytes() != _GOOD


def test_a_new_vault_still_gets_defaults(client, prefs_file):
    prefs_file.unlink()
    response = client.get("/v1/preferences")
    assert response.status_code == 200
    assert response.json() == preferences.PREFERENCE_DEFAULTS


@pytest.mark.parametrize("content, style", [
    pytest.param(_DAMAGED["truncated"], "balanced", id="damaged"),
    pytest.param(_GOOD, "casual", id="good-control"),
])
def test_chat_answers_with_defaults_when_the_file_is_damaged(
        client, prefs_file, content, style):
    """The control shows the stored style reaches generation when readable."""
    from src.api import openai_adapter as oa

    prefs_file.write_bytes(content)
    seen: dict = {}

    def fake_generate(_packet, **kwargs):
        seen.update(kwargs)
        return "A grounded reply."

    response = _post_chat(client, stream=False, extra_patches=(
        patch.object(oa.llm_adapter, "generate_response", side_effect=fake_generate),
    ))
    assert response.status_code == 200
    assert seen["style"] == style
