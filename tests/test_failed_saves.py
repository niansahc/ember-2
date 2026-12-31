"""
tests/test_failed_saves.py

A setting that cannot be saved is refused or reported, never half saved: values
JSON cannot hold answer 400, a failed write answers 500 without the vault path,
and no temp file is left behind.

Synthetic data in temp vaults only.
"""

from __future__ import annotations

import json
import logging

import pytest

from src.core import jsonio
from src.core.config import set_vault_path_override
from tests.test_preferences_unavailable import _ENDPOINTS

SENTINEL = "SENTINEL-EXC-TEXT-7731"
_SAVES = [e for e in _ENDPOINTS if e[2] is not None]


@pytest.fixture
def vault(tmp_path, monkeypatch):
    from src.llm import adapter

    monkeypatch.setattr(adapter, "model_supports_thinking", lambda model: True)
    path = tmp_path / "SENTINEL-vault"
    path.mkdir()
    set_vault_path_override(str(path), "test")
    return path


def _patch_raw(client, content: str):
    return client.patch("/v1/preferences", content=content,
                        headers={"Content-Type": "application/json"})


# --- a write that fails ------------------------------------------------------

@pytest.mark.parametrize("method, path, body", _SAVES)
def test_a_failed_save_answers_500_without_the_path(
        vault, keyless_client, monkeypatch, caplog, capfd, method, path, body):
    def refuse(src, dst):
        raise PermissionError(f"{SENTINEL} {dst}")

    monkeypatch.setattr(jsonio.os, "replace", refuse)
    with caplog.at_level(logging.DEBUG):
        response = keyless_client.request(method, path, json=body)
    out, err = capfd.readouterr()
    assert response.status_code == 500
    assert isinstance(response.json()["detail"], str)
    seen = response.text + caplog.text + out + err
    assert "SENTINEL" not in seen
    assert "JsonIoError" in caplog.text
    assert list(vault.iterdir()) == []


@pytest.mark.parametrize("method, path, body", _SAVES)
def test_the_same_save_works_when_the_write_does(vault, keyless_client, method, path, body):
    """Positive control for the 500 above."""
    assert keyless_client.request(method, path, json=body).status_code == 200
    assert [p.name for p in vault.iterdir()] == ["preferences.json"]


# --- values that cannot be saved ---------------------------------------------

@pytest.mark.parametrize("value", [
    pytest.param("NaN", id="nan"),
    pytest.param("Infinity", id="infinity"),
    pytest.param("-1e999", id="overflow"),
    pytest.param('{"deep": [NaN]}', id="nested-nan"),
    pytest.param('"\\ud800"', id="broken-character"),
])
def test_a_value_json_cannot_hold_answers_400(vault, keyless_client, value):
    keyless_client.patch("/v1/preferences", json={"theme": "dark"})
    before = (vault / "preferences.json").read_bytes()
    assert _patch_raw(keyless_client, f'{{"x": {value}}}').status_code == 400
    assert (vault / "preferences.json").read_bytes() == before
    assert keyless_client.get("/v1/preferences").json()["theme"] == "dark"


def test_a_broken_character_in_a_key_answers_400(vault, keyless_client):
    assert _patch_raw(keyless_client, '{"\\ud800": 1}').status_code == 400
    assert list(vault.iterdir()) == []


def test_ordinary_numbers_and_emoji_are_saved(vault, keyless_client):
    """Positive control: the same route saves values JSON can hold."""
    response = _patch_raw(keyless_client, '{"x": 1.5, "y": "\\ud83d\\ude00"}')
    assert response.status_code == 200
    stored = json.loads((vault / "preferences.json").read_text(encoding="utf-8"))
    assert (stored["x"], stored["y"]) == (1.5, "\U0001F600")


# --- vault records -----------------------------------------------------------

@pytest.mark.parametrize("save", [jsonio.safe_write_json, jsonio.safe_create_json])
def test_a_record_that_cannot_be_encoded_leaves_no_file(tmp_path, save):
    with pytest.raises(jsonio.JsonIoError):
        save(tmp_path / "rec.json", {"text": "\ud800"})
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("save", [jsonio.safe_write_json, jsonio.safe_create_json])
def test_a_record_with_an_emoji_is_saved(tmp_path, save):
    """Positive control for the test above."""
    save(tmp_path / "rec.json", {"text": "\U0001F600"})
    assert [p.name for p in tmp_path.iterdir()] == ["rec.json"]
    assert jsonio.safe_read_json(tmp_path / "rec.json") == {"text": "\U0001F600"}
