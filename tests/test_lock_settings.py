"""
tests/test_lock_settings.py

With a PIN set, turning a UI lock off or lengthening the idle time needs the
current PIN (ADR-012). PATCH /v1/preferences refuses such a change and
POST /v1/security/lock-settings makes it, sharing the PIN failure total.

In-memory credential store and temp vaults only.
"""

from __future__ import annotations

import json
import logging
import threading

import pytest

from src.core import preferences
from src.core.config import set_vault_path_override
from src.security import pin_service
from tests.test_pin_endpoints import (  # noqa: F401  (owner and store are fixtures)
    PIN, SENTINEL, _WRONG, _failures, owner, store,
)

ENDPOINT = "/v1/security/lock-settings"
LOCKED = {"lock_on_launch": True, "idle_lock_enabled": True, "idle_timeout": 10}
PIN_REQUIRED = {"detail": {"error": "Current PIN required", "code": "pin_required"}}

_WEAKER = [
    pytest.param({"lock_on_launch": False}, id="launch-off"),
    pytest.param({"idle_lock_enabled": False}, id="idle-off"),
    pytest.param({"idle_timeout": 11}, id="longer"),
]
_ALLOWED = [
    pytest.param({"lock_on_launch": True}, id="launch-on"),
    pytest.param({"idle_timeout": 9}, id="shorter"),
    pytest.param({"idle_timeout": 10}, id="same-time"),
    pytest.param({"theme": "dark"}, id="other-key"),
]


@pytest.fixture
def prefs(tmp_path):
    """The preferences file of a temp vault with both locks on."""
    vault = tmp_path / "vault"
    vault.mkdir()
    set_vault_path_override(str(vault), "test")
    preferences.update(LOCKED)
    return vault / "preferences.json"


@pytest.fixture
def patch(keyless_client):
    return lambda body: keyless_client.patch("/v1/preferences", json=body)


@pytest.fixture
def change(keyless_client):
    return lambda body: keyless_client.post(ENDPOINT, json=body)


def _locks(path) -> dict:
    stored = json.loads(path.read_text(encoding="utf-8"))
    return {key: stored.get(key) for key in LOCKED}


# --- PATCH /v1/preferences ---------------------------------------------------

@pytest.mark.parametrize("weaker", _WEAKER)
def test_patch_refuses_a_weaker_lock_and_saves_nothing(owner, prefs, patch, weaker):
    before = prefs.read_bytes()
    response = patch({**weaker, "theme": "dark"})
    assert response.status_code == 403
    assert response.json() == PIN_REQUIRED
    assert prefs.read_bytes() == before
    assert _failures() == 0


@pytest.mark.parametrize("body", _ALLOWED)
def test_patch_saves_a_stronger_or_unrelated_change(owner, prefs, patch, body):
    """Positive control: a PIN is set here too."""
    assert patch(body).status_code == 200
    stored = json.loads(prefs.read_text(encoding="utf-8"))
    assert {key: stored[key] for key in body} == body


@pytest.mark.parametrize("weaker", _WEAKER)
def test_patch_saves_a_weaker_lock_when_no_pin_is_set(store, prefs, patch, weaker):
    """Positive control: only the PIN differs."""
    assert patch(weaker).status_code == 200
    assert _locks(prefs) == {**LOCKED, **weaker}


def test_patch_answers_503_when_the_pin_cannot_be_read(owner, prefs, patch):
    before = prefs.read_bytes()
    owner.fail_read = {"ember-2-pin"}
    response = patch({"lock_on_launch": False})
    assert response.status_code == 503
    assert SENTINEL not in response.text
    assert prefs.read_bytes() == before
    # Control: a change that weakens nothing does not read the PIN.
    assert patch({"theme": "dark"}).status_code == 200


@pytest.mark.parametrize("stored", [
    pytest.param(None, id="null"), pytest.param(0, id="zero"),
    pytest.param("60", id="text"), pytest.param(True, id="true"),
    pytest.param("missing", id="missing"),
])
def test_an_unusable_stored_idle_time_counts_as_15(owner, prefs, patch, stored):
    content = {k: v for k, v in LOCKED.items() if k != "idle_timeout"}
    if stored != "missing":
        content["idle_timeout"] = stored
    prefs.write_text(json.dumps(content), encoding="utf-8")
    assert patch({"idle_timeout": 16}).status_code == 403
    assert patch({"idle_timeout": 15}).status_code == 200


def test_a_stored_part_minute_is_compared_as_it_is(owner, prefs, patch):
    prefs.write_text(json.dumps({**LOCKED, "idle_timeout": 7.5}), encoding="utf-8")
    assert patch({"idle_timeout": 8}).status_code == 403
    assert patch({"idle_timeout": 7}).status_code == 200


def test_other_callers_cannot_weaken_a_lock_by_default(prefs):
    """Refusing is the store's default, not only the endpoint's."""
    before = prefs.read_bytes()
    with pytest.raises(preferences.WeakerLockError):
        preferences.write("lock_on_launch", False)
    assert prefs.read_bytes() == before
    preferences.update({"lock_on_launch": False}, allow_weaker_lock=True)
    assert _locks(prefs)["lock_on_launch"] is False


def test_a_lock_turned_on_during_the_request_still_needs_the_pin(
        owner, prefs, patch, monkeypatch):
    """One request turns the lock on and is held while it saves; the other
    turns it off. The check must see the first one's result."""
    preferences.update({"lock_on_launch": False}, allow_weaker_lock=True)
    # Control: with the lock off, sending off again needs no PIN.
    assert patch({"lock_on_launch": False}).status_code == 200

    saving, release, answered = (threading.Event() for _ in range(3))
    real_write = preferences.safe_write_json
    codes = {}

    def held_write(path, data):
        if data["lock_on_launch"] is True:
            saving.set()
            assert release.wait(10)
        return real_write(path, data)

    def send(value):
        codes[value] = patch({"lock_on_launch": value}).status_code
        if value is False:
            answered.set()

    monkeypatch.setattr(preferences, "safe_write_json", held_write)
    threads = [threading.Thread(target=send, args=(value,)) for value in (True, False)]
    threads[0].start()
    assert saving.wait(10)
    threads[1].start()
    try:
        assert not answered.wait(0.3)
    finally:
        release.set()
        for t in threads:
            t.join(20)
    assert codes == {True: 200, False: 403}
    assert _locks(prefs)["lock_on_launch"] is True


# --- POST /v1/security/lock-settings -----------------------------------------

@pytest.mark.parametrize("weaker", _WEAKER)
def test_the_current_pin_allows_a_weaker_lock(owner, prefs, change, weaker, caplog):
    pin_service.record_failed_attempt()
    with caplog.at_level(logging.DEBUG):
        response = change({"current_pin": PIN, **weaker})
    assert response.status_code == 200
    assert response.json() == preferences.read()
    assert _locks(prefs) == {**LOCKED, **weaker}
    assert _failures() == 0
    stored = json.loads(prefs.read_text(encoding="utf-8"))
    assert "current_pin" not in stored
    assert PIN not in prefs.read_text(encoding="utf-8")
    assert PIN not in response.text
    assert PIN not in caplog.text


def test_a_wrong_pin_is_refused_and_counted(owner, prefs, change):
    before = prefs.read_bytes()
    response = change({"current_pin": "0000", "lock_on_launch": False})
    assert response.status_code == 403
    assert response.json() == {
        "detail": {"error": "Invalid current PIN", "remaining_attempts": 4}}
    assert prefs.read_bytes() == before
    assert _failures() == 1


@pytest.mark.parametrize("pin", [
    pytest.param({}, id="missing"), pytest.param({"current_pin": None}, id="null"),
    pytest.param({"current_pin": ""}, id="empty"), pytest.param({"current_pin": 1111}, id="number"),
])
def test_no_pin_in_the_request_is_refused_and_not_counted(owner, prefs, change, pin):
    before = prefs.read_bytes()
    response = change({**pin, "lock_on_launch": False})
    assert response.status_code == 403
    assert response.json() == PIN_REQUIRED
    assert prefs.read_bytes() == before
    assert _failures() == 0


def test_with_no_pin_set_the_change_is_saved(store, prefs, change):
    assert change({"current_pin": "0000", "lock_on_launch": False}).status_code == 200
    assert _locks(prefs)["lock_on_launch"] is False
    assert _failures() == 0


def test_failures_are_shared_with_the_other_pin_endpoints(owner, prefs, change, keyless_client):
    before = prefs.read_bytes()
    for _ in range(3):
        change({"current_pin": "0000", "lock_on_launch": False})
    for _ in range(2):
        keyless_client.post("/v1/security/pin/verify", json=_WRONG["verify"])
    assert _failures() == 5
    assert change({"current_pin": PIN, "lock_on_launch": False}).status_code == 429
    assert keyless_client.post(
        "/v1/security/pin/verify", json={"pin": PIN}).status_code == 429
    assert prefs.read_bytes() == before
    # Control: the same request is accepted once the failures are gone.
    pin_service.clear_failed_attempts()
    assert change({"current_pin": PIN, "lock_on_launch": False}).status_code == 200


def test_a_store_failure_answers_503_and_is_not_counted(owner, prefs, change, caplog):
    before = prefs.read_bytes()
    owner.fail_read = {"ember-2-pin"}
    with caplog.at_level(logging.DEBUG):
        response = change({"current_pin": PIN, "lock_on_launch": False})
    assert response.status_code == 503
    assert SENTINEL not in response.text + caplog.text
    assert prefs.read_bytes() == before
    assert _failures() == 0


def test_damaged_preferences_answer_503_and_are_left_alone(owner, prefs, change):
    prefs.write_bytes(b'{"lock_on_launch": tr')
    response = change({"current_pin": PIN, "lock_on_launch": False})
    assert response.status_code == 503
    assert response.json() == {"detail": "Preferences unavailable"}
    assert prefs.read_bytes() == b'{"lock_on_launch": tr'
    assert _failures() == 0


def test_a_failed_save_answers_500(owner, prefs, change, monkeypatch, caplog):
    before = prefs.read_bytes()

    def refuse(src, dst):
        raise PermissionError(f"{SENTINEL} {dst}")

    monkeypatch.setattr("src.core.jsonio.os.replace", refuse)
    with caplog.at_level(logging.DEBUG):
        response = change({"current_pin": PIN, "lock_on_launch": False})
    assert response.status_code == 500
    assert SENTINEL not in response.text + caplog.text
    assert str(prefs.parent) not in response.text + caplog.text
    assert prefs.read_bytes() == before


@pytest.mark.parametrize("body", [
    pytest.param({}, id="no-lock-setting"),
    pytest.param({"lock_on_launch": False, "theme": "dark"}, id="other-key"),
])
def test_only_lock_settings_are_accepted(owner, prefs, change, body):
    before = prefs.read_bytes()
    assert change({"current_pin": PIN, **body}).status_code == 400
    assert prefs.read_bytes() == before


# --- both endpoints ----------------------------------------------------------

@pytest.mark.parametrize("bad", [
    {"lock_on_launch": None}, {"lock_on_launch": 0}, {"idle_lock_enabled": "false"},
    {"idle_timeout": None}, {"idle_timeout": "9999"}, {"idle_timeout": True},
    {"idle_timeout": 7.5}, {"idle_timeout": 0}, {"idle_timeout": 1441},
], ids=str)
def test_bad_lock_values_answer_400(owner, prefs, patch, change, bad):
    before = prefs.read_bytes()
    assert patch(bad).status_code == 400
    assert change({"current_pin": PIN, **bad}).status_code == 400
    assert prefs.read_bytes() == before
    assert _failures() == 0


@pytest.mark.parametrize("minutes", [1, 1440])
def test_the_shortest_and_longest_idle_times_are_accepted(owner, prefs, change, minutes):
    """Positive control for the range above."""
    assert change({"current_pin": PIN, "idle_timeout": minutes}).status_code == 200
    assert _locks(prefs)["idle_timeout"] == minutes


def test_the_endpoint_needs_the_api_key(owner, prefs, keyless_client, monkeypatch):
    import src.api.main as main

    monkeypatch.setattr(main, "get_ember_api_key", lambda: "synthetic-key")
    body = {"current_pin": PIN, "lock_on_launch": False}
    assert keyless_client.post(ENDPOINT, json=body).status_code == 401
    assert _locks(prefs) == LOCKED
    # Control: the same request with the key is saved.
    assert keyless_client.post(
        ENDPOINT, json=body, headers={"X-API-Key": "synthetic-key"}).status_code == 200


def test_the_endpoint_is_rate_limited():
    import src.api.main as main

    assert "src.api.main.lock_settings_endpoint" in main.limiter._route_limits
