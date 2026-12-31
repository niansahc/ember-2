"""
tests/test_preferences_saves.py

A saved preference is the one read back: turning automatic web search off
works on the first save, and a save stays in the vault it started in.

Synthetic data in temp vaults only.
"""

from __future__ import annotations

import json

import pytest

from src.core import preferences


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "get_private_vault_path", lambda: tmp_path)
    return tmp_path


@pytest.mark.parametrize("save", [
    pytest.param(lambda c: c.patch("/v1/preferences", json={"web_search_autonomous": False}),
                 id="api"),
    pytest.param(lambda c: preferences.write("web_search_autonomous", False), id="write"),
])
def test_the_first_off_on_a_new_vault_stays_off(vault, keyless_client, save):
    save(keyless_client)
    assert keyless_client.get("/v1/preferences").json()["web_search_autonomous"] is False
    assert preferences.get("web_search_autonomous") is False


def test_the_reply_to_the_first_off_says_off(vault, keyless_client):
    response = keyless_client.patch("/v1/preferences", json={"web_search_autonomous": False})
    assert response.json()["web_search_autonomous"] is False


def test_a_v0_15_file_is_still_changed_to_on_once(vault):
    """Positive control: the old default is still upgraded, and an off saved
    after that is kept."""
    (vault / "preferences.json").write_text(
        json.dumps({"web_search_autonomous": False}), encoding="utf-8")
    assert preferences.read()["web_search_autonomous"] is True
    preferences.update({"web_search_autonomous": False})
    assert preferences.read()["web_search_autonomous"] is False


@pytest.mark.parametrize("swapped", [
    pytest.param(True, id="swap"),
    pytest.param(False, id="no-swap-control"),
])
def test_a_vault_swap_during_a_save_does_not_mix_two_vaults(tmp_path, monkeypatch, swapped):
    """The vault resolves to `first` once and to `second` from then on. The
    control shows the same save does reach `first` with its settings kept."""
    first, second = tmp_path / "first", tmp_path / "second"
    for vault in (first, second):
        vault.mkdir()
        (vault / "preferences.json").write_text(
            json.dumps({"owner": vault.name}), encoding="utf-8")
    paths = iter([first] + [second if swapped else first] * 10)
    monkeypatch.setattr(preferences, "get_private_vault_path", lambda: next(paths))

    preferences.update({"theme": "dark"})

    def stored(vault):
        return json.loads((vault / "preferences.json").read_text(encoding="utf-8"))

    assert (stored(first)["owner"], stored(first)["theme"]) == ("first", "dark")
    assert stored(second) == {"owner": "second"}
