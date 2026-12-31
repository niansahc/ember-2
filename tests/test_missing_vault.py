"""
tests/test_missing_vault.py

A vault folder that is not there (a drive not connected, a folder moved) must
be reported, not replaced by an empty one: an empty vault reads as a new
install, with every lock off.

Temp folders only.
"""

from __future__ import annotations

import pytest

from src.core import preferences
from src.core.config import set_vault_path_override
from tests.conftest import run_fresh_pythons
from tests.test_preferences_unavailable import _DETAIL, _ENDPOINTS

_READS = [
    "/v1/preferences", "/v1/security/pin/status", "/v1/conversations", "/v1/projects",
    "/v1/tasks", "/v1/lodestone", "/v1/deviations", "/v1/vault/storage", "/state",
    "/read-memories", "/search-memories?query=synthetic",
]


@pytest.fixture
def vault(tmp_path, monkeypatch):
    """The configured vault. Its folder does not exist yet."""
    from src.llm import adapter

    monkeypatch.setattr(adapter, "model_supports_thinking", lambda model: True)
    monkeypatch.setattr("keyring.get_password", lambda service, user: None)
    path = tmp_path / "vault"
    set_vault_path_override(str(path), "test")
    return path


@pytest.mark.parametrize("method, path, body", _ENDPOINTS)
def test_settings_answer_503_and_create_nothing(vault, keyless_client, method, path, body):
    response = keyless_client.request(method, path, json=body)
    assert response.status_code == 503
    assert response.json() == _DETAIL
    assert not vault.exists()


@pytest.mark.parametrize("method, path, body", _ENDPOINTS)
def test_settings_work_in_an_existing_empty_vault(vault, keyless_client, method, path, body):
    """Positive control: only the folder differs, and saves do write to it."""
    vault.mkdir()
    assert keyless_client.request(method, path, json=body).status_code == 200
    assert (vault / "preferences.json").exists() is (body is not None)


def test_an_empty_vault_still_gets_defaults(vault):
    vault.mkdir()
    assert preferences.read() == preferences.PREFERENCE_DEFAULTS


def test_chat_settings_still_fall_back_to_defaults(vault):
    assert preferences.get("conversational_style") == "balanced"


@pytest.mark.parametrize("path", _READS)
def test_reads_do_not_create_the_vault(vault, keyless_client, path):
    from fastapi.testclient import TestClient

    # Some reads may answer an error here; the folder is what matters.
    TestClient(keyless_client.app, raise_server_exceptions=False).get(path)
    assert not vault.exists()


def test_reads_do_create_folders_in_an_existing_vault(vault, keyless_client):
    """Positive control: these reads reach code that makes folders."""
    vault.mkdir()
    assert keyless_client.get("/v1/tasks").status_code == 200
    assert (vault / "memory" / "task").is_dir()


def test_loading_an_index_does_not_create_the_vault(vault):
    from src.retrieval.vector_index import VectorIndex

    path = VectorIndex().get_index_path(vault, "state")
    assert path == vault / "embeddings" / "state_index.json"
    assert not vault.exists()
    vault.mkdir()
    VectorIndex().get_index_path(vault, "state")
    assert (vault / "embeddings").is_dir()


_START = """
import sys
from pathlib import Path
import keyring
keyring.get_password = lambda service, user: None
import src.api.main as main
from starlette.testclient import TestClient
with TestClient(main.app):
    pass
print(sorted(p.name for p in Path(sys.argv[1]).iterdir()) if Path(sys.argv[1]).exists() else "missing")
"""


def test_startup_does_not_create_the_vault(tmp_path):
    """The same start in an existing vault is the control: it does write."""
    missing, existing = tmp_path / "a" / "vault", tmp_path / "b" / "vault"
    missing.parent.mkdir()
    existing.mkdir(parents=True)
    runs = run_fresh_pythons({
        name: (["-c", _START, str(vault)], vault)
        for name, vault in (("missing", missing), ("existing", existing))
    })
    assert [r.returncode for r in runs.values()] == [0, 0], runs["missing"].stderr[-2000:]
    assert runs["missing"].stdout.split() == ["missing"]
    assert "system" in runs["existing"].stdout
