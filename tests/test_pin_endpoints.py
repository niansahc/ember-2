"""
tests/test_pin_endpoints.py

PIN set, verify, change and recover through the API over an in-memory
credential store: who may write a PIN, what a store failure answers, and how
attempts are counted. The real credential store is never reached.
"""

from __future__ import annotations

import logging
import sys
import threading
import time

import pytest

import src.security
from src.security import pin_service
from tests.conftest import run_in_threads

PIN, PHRASE = "1111", "synthetic recovery phrase"
SENTINEL = "SENTINEL-EXC-TEXT-9042"

_CALLS = {
    "verify": {"pin": PIN},
    "change": {"current_pin": PIN, "new_pin": "2222"},
    "recover": {"recovery_passphrase": PHRASE, "new_pin": "2222"},
}
_WRONG = {
    "verify": {"pin": "0000"},
    "change": {"current_pin": "0000", "new_pin": "2222"},
    "recover": {"recovery_passphrase": "wrong", "new_pin": "2222"},
}


class _Store:
    """In-memory credential store. `fail_read` / `fail_write` name services
    whose access raises."""

    def __init__(self):
        self.data: dict[str, str] = {}
        self.fail_read: set[str] = set()
        self.fail_write: set[str] = set()

    def get(self, service, _user):
        if service in self.fail_read:
            raise RuntimeError(SENTINEL)
        return self.data.get(service)

    def set(self, service, _user, value):
        if service in self.fail_write:
            raise RuntimeError(SENTINEL)
        self.data[service] = value


@pytest.fixture
def store(monkeypatch):
    s = _Store()
    monkeypatch.setattr("keyring.get_password", s.get)
    monkeypatch.setattr("keyring.set_password", s.set)
    monkeypatch.setattr(pin_service, "_BCRYPT_ROUNDS", 4)
    pin_service.clear_failed_attempts()
    yield s
    pin_service.clear_failed_attempts()


@pytest.fixture
def owner(store):
    """The store of a user who has a PIN and a recovery passphrase."""
    pin_service.set_pin_and_passphrase(PIN, PHRASE)
    return store


@pytest.fixture
def post(keyless_client):
    return lambda name, body: keyless_client.post(f"/v1/security/pin/{name}", json=body)


def _failures() -> int:
    return len(pin_service._failed_attempts)


def _set_body(pin="9999", phrase="another synthetic phrase"):
    return {"pin": pin, "recovery_passphrase": phrase}


# --- set ---------------------------------------------------------------------

def test_set_refuses_to_replace_a_pin(owner, post):
    before = dict(owner.data)
    assert post("set", _set_body()).status_code == 409
    assert owner.data == before


def test_set_works_when_no_pin_exists(store, post):
    """Positive control: the same request writes both values."""
    assert post("set", _set_body()).status_code == 200
    assert pin_service.verify_pin("9999")
    assert pin_service.verify_recovery_passphrase("another synthetic phrase")


def test_set_answers_503_when_the_pin_cannot_be_read(owner, post):
    before = dict(owner.data)
    owner.fail_read = {"ember-2-pin"}
    response = post("set", _set_body())
    assert response.status_code == 503
    assert SENTINEL not in response.text
    assert owner.data == before


@pytest.mark.parametrize("phrase, status", [
    pytest.param("x" * 72, 200, id="72-bytes-control"),
    pytest.param("x" * 73, 400, id="73-bytes"),
    pytest.param("\u00e9" * 37, 400, id="74-bytes-37-characters"),
])
def test_set_checks_the_passphrase_byte_length_before_writing(store, post, phrase, status):
    assert post("set", _set_body(phrase=phrase)).status_code == status
    assert bool(store.data) is (status == 200)


@pytest.mark.parametrize("failing", ["ember-2-pin", "ember-2-recovery"])
def test_a_failed_set_leaves_no_pin_and_can_be_retried(store, post, failing):
    store.fail_write = {failing}
    assert post("set", _set_body()).status_code == 503
    assert "ember-2-pin" not in store.data
    store.fail_write = set()
    assert post("set", _set_body()).status_code == 200


@pytest.mark.parametrize("name", ["change", "recover"])
def test_a_new_pin_over_72_bytes_is_refused(owner, post, name):
    before = dict(owner.data)
    assert post(name, {**_CALLS[name], "new_pin": "x" * 73}).status_code == 400
    assert owner.data == before
    # Control: at the limit it is stored.
    assert post(name, {**_CALLS[name], "new_pin": "x" * 72}).status_code == 200


# --- credential store failures -----------------------------------------------

@pytest.mark.parametrize("name", list(_CALLS))
def test_a_store_read_failure_is_503_and_not_an_attempt(owner, post, caplog, name):
    owner.fail_read = {"ember-2-pin", "ember-2-recovery"}
    for _ in range(6):
        response = post(name, _CALLS[name])
        assert response.status_code == 503
    assert _failures() == 0
    assert "RuntimeError" in caplog.text
    assert SENTINEL not in response.text + caplog.text
    owner.fail_read = set()
    assert post(name, _CALLS[name]).status_code == 200


@pytest.mark.parametrize("name, status", [("verify", 200), ("change", 403), ("recover", 403)])
def test_a_wrong_value_is_an_attempt(owner, post, name, status):
    """Positive control for the test above."""
    assert post(name, _WRONG[name]).status_code == status
    assert _failures() == 1


@pytest.mark.parametrize("name", ["change", "recover"])
def test_a_failed_write_keeps_the_old_pin(owner, post, name):
    owner.fail_write = {"ember-2-pin"}
    assert post(name, _CALLS[name]).status_code == 503
    assert pin_service.verify_pin(PIN)
    assert _failures() == 0


# --- errors in Ember's own code ----------------------------------------------

_JUDGED_BY = {"verify": "verify_pin", "change": "change_pin", "recover": "verify_recovery_passphrase"}


def _assert_code_error(response, caplog, *trace):
    """500 with a fixed body; the log has the traceback but not the message."""
    assert response.status_code == 500
    assert response.json() == {"detail": "PIN request failed"}
    for part in trace:
        assert part in caplog.text
    assert SENTINEL not in caplog.text
    assert _failures() == 0


@pytest.mark.parametrize("name", list(_CALLS))
def test_a_code_error_is_500_and_not_an_attempt(owner, post, caplog, name):
    def broken(*_args):
        raise TypeError(SENTINEL)

    with pytest.MonkeyPatch.context() as mp, caplog.at_level(logging.INFO):
        mp.setattr(pin_service, _JUDGED_BY[name], broken)
        response = post(name, _CALLS[name])
    _assert_code_error(response, caplog, "TypeError", "Traceback", "in broken")
    # Control: the same request works without the error.
    assert post(name, _CALLS[name]).status_code == 200


def test_a_code_error_in_set_is_500_and_writes_nothing(store, post, caplog):
    def broken(_value):
        raise TypeError(SENTINEL)

    with pytest.MonkeyPatch.context() as mp, caplog.at_level(logging.INFO):
        mp.setattr(pin_service, "_hash", broken)
        response = post("set", _set_body())
    _assert_code_error(response, caplog, "TypeError", "Traceback", "in broken")
    assert not store.data
    assert post("set", _set_body()).status_code == 200


def test_a_pin_service_that_cannot_be_imported_is_500(owner, post, caplog, monkeypatch):
    monkeypatch.delattr(src.security, "pin_service")
    monkeypatch.setitem(sys.modules, "src.security.pin_service", None)
    with caplog.at_level(logging.INFO):
        response = post("verify", _CALLS["verify"])
    _assert_code_error(response, caplog, "Error", "Traceback")


# --- counting attempts -------------------------------------------------------

@pytest.mark.parametrize("name", list(_CALLS))
def test_success_clears_earlier_failures(owner, post, name):
    for _ in range(4):
        post("verify", _WRONG["verify"])
    assert _failures() == 4
    assert post(name, _CALLS[name]).status_code == 200
    assert _failures() == 0


def test_the_correct_pin_is_refused_while_locked_out(owner, post):
    """Clearing on success must not open a way out of the lockout."""
    for _ in range(5):
        post("verify", _WRONG["verify"])
    assert post("verify", _CALLS["verify"]).status_code == 429
    assert _failures() == 5


class _Clock:
    """Stands in for the `time` module: a PC clock that can be set, and one
    that only runs forward."""

    def __init__(self):
        self.wall = 1_000_000.0
        self.running = 5_000.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.running

    def wait(self, seconds):
        self.wall += seconds
        self.running += seconds


@pytest.mark.parametrize("moved", [
    pytest.param(3600, id="an-hour-ahead"),
    pytest.param(-3600, id="an-hour-back"),
    pytest.param(0, id="not-moved-control"),
])
def test_setting_the_pc_clock_does_not_change_the_lockout(owner, post, monkeypatch, moved):
    clock = _Clock()
    monkeypatch.setattr(pin_service, "time", clock)
    for _ in range(5):
        post("verify", _WRONG["verify"])
    clock.wall += moved
    clock.wait(299)
    assert post("verify", _CALLS["verify"]).status_code == 429
    clock.wait(2)
    assert post("verify", _CALLS["verify"]).json() == {"valid": True}


def test_parallel_guesses_share_five_attempts(owner, post, monkeypatch):
    """12 guesses at once over three endpoints: 5 are judged, 7 get 429."""
    judged = []
    names = list(_WRONG) * 4

    def slow_verify(value, stored):
        judged.append(1)
        time.sleep(0.05)
        return False

    monkeypatch.setattr(pin_service, "_verify", slow_verify)
    codes, errors = run_in_threads(
        lambda i: post(names[i], _WRONG[names[i]]).status_code, len(names))
    assert not errors
    assert len(codes) == 12
    assert len(judged) == 5
    assert codes.count(429) == 7


def test_a_new_address_for_each_guess_does_not_add_attempts(owner, keyless_client):
    from starlette.testclient import TestClient

    codes = []
    for i in range(8):
        client = TestClient(keyless_client.app, client=(f"203.0.113.{i}", 50000))
        codes.append(client.post("/v1/security/pin/verify", json=_WRONG["verify"]).status_code)
    assert codes == [200] * 5 + [429] * 3


def test_a_change_in_progress_cannot_overwrite_a_recovery(owner, post, monkeypatch):
    """The change is held after its PIN check; the recovery must wait, so the
    last write is the recovery's."""
    checked, release, recovered = (threading.Event() for _ in range(3))
    real = pin_service._verify
    codes = {}

    def held_verify(value, stored):
        ok = real(value, stored)
        if value == PIN:
            checked.set()
            release.wait(10)
        return ok

    def change():
        codes["change"] = post("change", {"current_pin": PIN, "new_pin": "2222"}).status_code

    def recover():
        codes["recover"] = post(
            "recover", {"recovery_passphrase": PHRASE, "new_pin": "3333"}).status_code
        recovered.set()

    monkeypatch.setattr(pin_service, "_verify", held_verify)
    threads = [threading.Thread(target=change), threading.Thread(target=recover)]
    threads[0].start()
    assert checked.wait(10)
    threads[1].start()
    try:
        assert not recovered.wait(0.5)
    finally:
        release.set()
        for t in threads:
            t.join(20)
    assert codes == {"change": 200, "recover": 200}
    assert pin_service.verify_pin("3333")
