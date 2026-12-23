"""
tests/test_log_id_privacy.py

Session and record IDs are vault content, and so are the names of the files
that hold the records (a record's file name is its ID). None of them may reach
a file under logs/ or the application log.

Every ID, file name and vault folder here is a sentinel. Each absence check
has a control in the same test: the line or entry was written, so the check
covered it. All data is synthetic and every vault is a tmp_path.
"""

from __future__ import annotations

import ast
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import iter_route_contexts
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

import src.api.main as main
import src.api.openai_adapter as openai_adapter
import src.core.config as config
import src.core.jsonio as jsonio
import src.llm.vision_service as vision_service
import src.memory.lodestone_service as lodestone_service
import src.memory.project as project_mod
import src.memory.session as session_mod
import src.state.state_service as state_service_mod
import src.state.timer_service as timer_service
import src.tasks.task_handler as task_handler
from src.api.limiter import limiter
from src.context.conversation_buffer import ConversationBufferStore
from src.core.config import vault_binding
from src.core.jsonio import RecordExistsError
from src.memory.storage import MemoryStorage
from src.retrieval.vector_index import VectorIndex, clear_index_cache
from src.state.state_extractor import StateExtractor
from src.state.state_service import StateService
from src.tasks.task_service import TaskService
from tests.conftest import REPO_ROOT, UI_FIXTURE_API_KEY, PinnedSource, real_log_writes

_SRC = Path(__file__).resolve().parents[1] / "src"
_ID = "SENTINEL_ID"
_KEY = {"X-API-Key": UI_FIXTURE_API_KEY}


@pytest.fixture
def vault(tmp_path):
    """A bound vault whose folder name is a sentinel, so a logged path shows."""
    root = tmp_path / "SENTINEL_VAULT"
    root.mkdir()
    with vault_binding(root):
        yield root


# ---------------------------------------------------------------------------
# logs/audit/, [AUTH] and [ORIGIN]
# ---------------------------------------------------------------------------


@pytest.fixture
def audit_entries(tmp_path, monkeypatch):
    """Callable returning every audit entry written so far."""
    log_dir = tmp_path / "audit"
    log_dir.mkdir()
    monkeypatch.setattr(main, "_AUDIT_LOG_DIR", log_dir)
    return lambda: [json.loads(line) for f in sorted(log_dir.iterdir())
                    for line in f.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("method, path, headers, status, pattern", [
    pytest.param("GET", f"/v1/conversations/{_ID}", _KEY, 404,
                 "/v1/conversations/{session_id}", id="not-found"),
    pytest.param("GET", f"/v1/conversations/{_ID}", {}, 401,
                 "/v1/conversations/{session_id}", id="no-key"),
    pytest.param("DELETE", f"/v1/conversations/{_ID}", {**_KEY, "Origin": "http://foreign.example"}, 403,
                 "/v1/conversations/{session_id}", id="foreign-origin"),
    pytest.param("PUT", f"/v1/conversations/{_ID}", _KEY, 405,
                 "/v1/conversations/{session_id}", id="wrong-method"),
    pytest.param("GET", f"/v1/projects/{_ID}/conversations", _KEY, 404,
                 "/v1/projects/{project_id}/conversations", id="nested"),
    pytest.param("GET", f"/v1/no-such-route/{_ID}", _KEY, 200, "/{path:path}", id="ui-fallback"),
    pytest.param("POST", f"/no-such-route/{_ID}", _KEY, 405, "/{path:path}", id="unknown-post"),
    pytest.param("POST", "/v1/chat/completions", {}, 401, "/v1/chat/completions", id="chat-router"),
    pytest.param("POST", "/ingest/upload", {}, 401, "/ingest/upload", id="ingest-router"),
])
def test_audit_log_holds_the_route_pattern_not_the_path(
    loopback_keyed_client, audit_entries, caplog, method, path, headers, status, pattern,
):
    with caplog.at_level(logging.INFO, logger="ember"):
        response = loopback_keyed_client.request(method, path, headers=headers)
    assert response.status_code == status
    [entry] = audit_entries()
    # The pattern doubles as the control: the entry was written for this route.
    assert (entry["path"], entry["status"]) == (pattern, status)
    ember_lines = [r.getMessage() for r in caplog.records if r.name.startswith("ember")]
    assert _ID not in "".join(ember_lines)
    if status in (401, 403):
        assert any(pattern in m for m in ember_lines if m.startswith(("[AUTH]", "[ORIGIN]")))


def test_static_file_request_logs_the_mount(
    loopback_keyed_client, audit_entries, monkeypatch, tmp_path,
):
    """The app mounts /assets only when a UI build exists, so the test mounts
    its own. Serving from a mount rewrites the request scope."""
    mount = Mount("/assets", StaticFiles(directory=tmp_path))
    monkeypatch.setattr(main.app.router, "routes", [mount, *main.app.router.routes])
    assert loopback_keyed_client.get(f"/assets/{_ID}.js").status_code == 404
    assert [e["path"] for e in audit_entries()] == ["/assets"]


def test_a_newly_included_router_logs_its_prefixed_pattern(
    loopback_keyed_client, audit_entries, monkeypatch,
):
    router = APIRouter()
    router.add_api_route("/{item_id}", lambda item_id: {}, methods=["GET"])
    app = FastAPI()
    app.include_router(router, prefix="/v1/synthetic")
    monkeypatch.setattr(main.app.router, "routes", [*app.routes, *main.app.router.routes])
    assert loopback_keyed_client.get(f"/v1/synthetic/{_ID}").status_code == 401
    assert [e["path"] for e in audit_entries()] == ["/v1/synthetic/{item_id}"]


def test_every_route_with_a_parameter_logs_its_pattern(loopback_keyed_client, audit_entries):
    """Requests carry no key, so each stops at the key gate and no handler runs."""
    routes = [(method, route.path) for route in iter_route_contexts(main.app.routes)
              for method in sorted(route.methods or ())
              if "{" in route.path and route.path != "/{path:path}"]
    for method, pattern in routes:
        path = re.sub(r"\{[^}]+\}", _ID, pattern)
        assert loopback_keyed_client.request(method, path).status_code == 401
    assert ("DELETE", "/v1/conversations/{session_id}") in routes
    assert [(e["method"], e["path"]) for e in audit_entries()] == routes


@pytest.fixture
def rate_limited_client(loopback_keyed_client):
    """conftest turns the shared limiter off; on here, with an empty bucket."""
    limiter.reset()
    limiter.enabled = True
    yield loopback_keyed_client
    limiter.enabled = False
    limiter.reset()


@pytest.mark.parametrize("slowapi_level, id_logged", [
    pytest.param(None, False, id="as-configured"),
    pytest.param(logging.WARNING, True, id="control-held-at-warning"),
])
def test_rate_limited_request_keeps_its_path_out_of_the_app_log(
    rate_limited_client, audit_entries, caplog, slowapi_level, id_logged,
):
    caplog.set_level(logging.INFO)
    if slowapi_level is not None:
        caplog.set_level(slowapi_level, logger="slowapi")
    # The limit is 60 in a clock minute; 121 requests cross it even when the
    # minute turns over partway.
    statuses = []
    while 429 not in statuses and len(statuses) < 121:
        statuses.append(rate_limited_client.get(f"/v1/conversations/{_ID}", headers=_KEY).status_code)
    assert statuses[-1] == 429
    assert (_ID in caplog.text) == id_logged
    assert audit_entries()[-1]["status"] == 429


# ---------------------------------------------------------------------------
# logs/vision/ (logs/safety_reviews/ is covered in test_review_logger.py)
# ---------------------------------------------------------------------------


def test_vision_log_drops_a_session_id(tmp_path, monkeypatch):
    monkeypatch.setattr(vision_service, "_LOG_DIR", tmp_path)
    vision_service._log_vision("vision_triggered", session_id=_ID, image_count=3)
    [log_file] = tmp_path.iterdir()
    content = log_file.read_text(encoding="utf-8")
    assert _ID not in content and "session_id" not in content
    assert json.loads(content)["image_count"] == 3  # control: same call, kept field


# ---------------------------------------------------------------------------
# Application log: one runner per audited line
# ---------------------------------------------------------------------------


def _raise_exists(*args, **kwargs):
    raise RecordExistsError("synthetic")


def _raise_os(*args, **kwargs):
    raise OSError("synthetic")


def _cascade_delete(vault, monkeypatch):
    folder = vault / "memory" / "state"
    folder.mkdir(parents=True)
    (folder / f"{_ID}.json").write_text(
        json.dumps({"id": _ID, "metadata": {"session_id": _ID}}), encoding="utf-8")
    main._cascade_soft_delete(_ID)


def _pending(vault, monkeypatch, **metadata):
    """The adapter's state service on `vault`, holding one pending record with
    a sentinel id."""
    service = StateService(vault_path=vault)
    monkeypatch.setattr(openai_adapter, "state_service", service)
    record = service.make_record("pending_confirmation", "Synthetic offer.", metadata=metadata)
    record.id = _ID
    service.write(record)
    return service, record


def _resolve_unsent(vault, monkeypatch):
    _pending(vault, monkeypatch)
    openai_adapter._resolve_unsent_pending(_ID)


def _resolve_original(vault, monkeypatch):
    openai_adapter._resolve_original_pending(_pending(vault, monkeypatch)[1])


def _pending_not_written(vault, monkeypatch):
    _pending(vault, monkeypatch, session_id=_ID, query="q")
    openai_adapter._write_pending_record("Offer.", "other", _ID, only_if_session_free=True)


def _pending_duplicate(vault, monkeypatch):
    _pending(vault, monkeypatch, session_id=_ID, query="q")
    openai_adapter._write_pending_record("Offer.", "q", _ID)


def _generated_session(vault, monkeypatch):
    monkeypatch.setattr(openai_adapter.uuid, "uuid4", lambda: SimpleNamespace(hex=_ID))
    assert _ID in openai_adapter._extract_session_id(SimpleNamespace(headers={}))


def _buffer_evicted(vault, monkeypatch):
    store = ConversationBufferStore(max_buffers=1)
    store.get(None, _ID)
    store.get(None, "sess_test_002")


def _session_create(vault, monkeypatch):
    session_mod.create_session(_ID, "Synthetic")


def _session_update(vault, monkeypatch):
    session_mod.create_session(_ID, "Synthetic")
    session_mod.update_session(_ID, project_id=f"{_ID}_PROJECT")


def _session_delete(vault, monkeypatch):
    session_mod.create_session(_ID, "Synthetic")
    session_mod.delete_session(_ID)


def _corrupt(folder):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{_ID}.json"
    path.write_text("{not json", encoding="utf-8")
    return path


def _session_corrupt(vault, monkeypatch):
    _corrupt(vault / "memory" / "session")
    monkeypatch.setattr(MemoryStorage, "read_json", _raise_os)
    session_mod.list_sessions()


def _project_corrupt(vault, monkeypatch):
    _corrupt(vault / "memory" / "project")
    monkeypatch.setattr(MemoryStorage, "read_json", _raise_os)
    project_mod.list_projects()


def _project_create(vault, monkeypatch):
    monkeypatch.setattr(project_mod, "_generate_project_id", lambda: _ID)
    project_mod.create_project("Synthetic")


def _project_update(vault, monkeypatch):
    _project_create(vault, monkeypatch)
    project_mod.update_project(_ID, name="Renamed")


def _project_delete(vault, monkeypatch):
    _project_create(vault, monkeypatch)
    project_mod.delete_project(_ID)


def _lodestone_update(vault, monkeypatch):
    monkeypatch.setattr(lodestone_service, "_timestamps", PinnedSource(_ID, f"{_ID}-2"))
    record = lodestone_service.write("synthetic value", "synthetic_category", confirmed=False)
    assert lodestone_service.update(record["id"], {"user_note": "synthetic"})


def _state_resolved(vault, monkeypatch):
    assert _pending(vault, monkeypatch)[0].resolve_record(_ID, resolution="synthetic")


def _state_collision(vault, monkeypatch):
    monkeypatch.setattr("src.state.state_service.safe_create_json", _raise_exists)
    record = StateService.make_record("open_loop", "Synthetic.")
    record.id = record.timestamp = _ID
    with pytest.raises(RecordExistsError):
        StateService(vault_path=vault).write(record)


def _state_found(vault, monkeypatch):
    monkeypatch.setattr(state_service_mod, "_state_timestamps", PinnedSource(_ID))
    records = StateExtractor.__new__(StateExtractor)._parse_response(json.dumps({"extractions": [
        {"type": "open_loop", "text": "finish the synthetic report draft", "confidence": "high"}]}))
    assert [r.timestamp for r in records] == [_ID]


def _parse_one(**fields):
    extraction = {"type": "open_loop", "text": "finish the synthetic report draft", **fields}
    return StateExtractor.__new__(StateExtractor)._parse_response(
        json.dumps({"extractions": [extraction]}))


def _state_invalid_type(vault, monkeypatch):
    assert _parse_one(type="SENTINEL_TYPE", confidence="high") == []


def _state_unknown_confidence(vault, monkeypatch):
    [record] = _parse_one(confidence="SENTINEL_CONFIDENCE")
    assert record.metadata["confidence"] == "SENTINEL_CONFIDENCE"  # the record keeps it


def _offer_reply(message, **kwargs):
    """Answer a pending whose metadata was written by an API caller."""
    def run(vault, monkeypatch):
        _pending(vault, monkeypatch, session_id="sess_test_001", query="q", action="SENTINEL_ACTION")
        result = openai_adapter._check_pending_confirmation("sess_test_001", message, **kwargs)
        assert result["action"] == "SENTINEL_ACTION"  # the turn still sees it
    return run


def _offer_written(vault, monkeypatch):
    monkeypatch.setattr(openai_adapter, "state_service", StateService(vault_path=vault))
    assert openai_adapter._write_pending_record(
        "Offer.", "q", "sess_test_001", offer_kind="SENTINEL_OFFER")


def _timer_started(vault, monkeypatch):
    monkeypatch.setattr(timer_service, "_new_timer_id", lambda: _ID)
    monkeypatch.setattr(timer_service, "_next_timestamp", PinnedSource(_ID, f"{_ID}-2").next)
    return timer_service.start_timer("synthetic", _ID, service=StateService(vault_path=vault))


def _timer_stopped(vault, monkeypatch):
    started = _timer_started(vault, monkeypatch)
    stopped = timer_service._write_stop(started, StateService(vault_path=vault))
    assert started.id == _ID and stopped.timestamp == f"{_ID}-2"


def _task_offer(vault, monkeypatch):
    monkeypatch.setattr(task_handler, "_pending_offers", {})
    task_handler.store_pending_offer(_ID, "Synthetic task")


def _task_collision(vault, monkeypatch):
    monkeypatch.setattr("src.tasks.task_service.safe_create_json", _raise_exists)
    record = TaskService.make_record(title="Synthetic", status="active", source="test", text="x")
    record.id = record.timestamp = _ID
    with pytest.raises(RecordExistsError):
        TaskService(vault_path=vault).write(record)


def _task_cancelled(vault, monkeypatch):
    service = TaskService(vault_path=vault)
    monkeypatch.setattr(main, "task_service", service)
    monkeypatch.setattr("src.tasks.task_service.next_timestamp", PinnedSource(_ID, f"{_ID}-2").next)
    record = TaskService.make_record(title="Synthetic", status="active", source="test", text="x")
    assert record.id == _ID
    service.write(record)
    assert main.delete_task_endpoint(_ID)["status"] == "cancelled"


def _storage_collision(vault, monkeypatch):
    path = _corrupt(vault / "memory" / "journal")
    with pytest.raises(RecordExistsError):
        MemoryStorage().create_json(path, {})


def _json_read(vault, monkeypatch):
    jsonio.safe_read_json(_corrupt(vault / "memory" / "journal"), default=None)


def _json_read_elsewhere(vault, monkeypatch):
    jsonio.safe_read_json(_corrupt(vault), default=None)


def _json_write(vault, monkeypatch):
    jsonio._write_failed(vault / "memory" / "journal" / f"{_ID}.json", OSError("synthetic"))


def _index(vault, content="[]"):
    path = vault / "state_index.json"
    path.write_text(content, encoding="utf-8")
    return path


def _index_cache_cleared(vault, monkeypatch):
    path = _index(vault)
    monkeypatch.setattr("src.retrieval.vector_index._index_cache", {str(path): []})
    clear_index_cache(str(path))


def _index_missing(vault, monkeypatch):
    VectorIndex().load_index(vault / "state_index.json")


def _index_oversized(vault, monkeypatch):
    index = VectorIndex()
    index.max_index_size_mb = -1
    index.load_index(_index(vault))


def _index_not_a_list(vault, monkeypatch):
    VectorIndex().load_index(_index(vault, "{}"))


def _index_failed(vault, monkeypatch):
    monkeypatch.setattr("src.retrieval.vector_index.safe_read_json", _raise_os)
    VectorIndex().load_index(_index(vault))


def _vault_bind(vault, monkeypatch):
    monkeypatch.setattr(config, "_vault_path_override", str(vault / "other"))
    config.spawn_vault_bound_thread(lambda: None, vault=vault).join(10)


# site -> (run, how the line it logs must start)
APP_LOG_SITES = {
    "cascade_delete": (_cascade_delete, "[CASCADE_DELETE] Soft-deleted 1 derived records"),
    "resolve_unsent": (_resolve_unsent, "[ASK_FIRST] Resolved pending: its reply was not stored"),
    "resolve_original": (_resolve_original, "[CONFIRM] Resolved original pending append-only"),
    "pending_not_written": (_pending_not_written, "[ASK_FIRST] Not written"),
    "pending_duplicate": (_pending_duplicate, "[ASK_FIRST] Duplicate suppressed"),
    "generated_session": (_generated_session, "[SESSION] No X-Session-ID header"),
    "buffer_evicted": (_buffer_evicted, "[BUFFER] Evicted least recently used buffer"),
    "session_create": (_session_create, "Created session"),
    "session_update": (_session_update, "Updated session"),
    "session_delete": (_session_delete, "Soft-deleted session"),
    "session_corrupt": (_session_corrupt, "Skipping corrupt session file"),
    "project_create": (_project_create, "Created project"),
    "project_update": (_project_update, "Updated project"),
    "project_delete": (_project_delete, "Soft-deleted project"),
    "project_corrupt": (_project_corrupt, "Skipping corrupt project file"),
    "lodestone_update": (_lodestone_update, "[LODESTONE] Updated record"),
    "state_resolved": (_state_resolved, "[STATE] resolve_record: appended tombstone"),
    "state_collision": (_state_collision, "[STATE_SERVICE] Filename collision"),
    "state_found": (_state_found, "[STATE_EXTRACT] Found: open_loop"),
    "state_invalid_type": (_state_invalid_type, "[STATE_EXTRACT] Skipping invalid type"),
    "state_unknown_confidence": (_state_unknown_confidence,
                                 "[STATE_EXTRACT] Found: open_loop (confidence: other)"),
    "offer_confirmed": (_offer_reply("yes"), "[CONFIRM] User confirmed pending other action"),
    "offer_declined": (_offer_reply("no"), "[CONFIRM] User declined pending other action"),
    "offer_unmatched": (_offer_reply("synthetic unrelated remark"), "[CONFIRM] Unmatched response"),
    "offer_image": (_offer_reply("yes", has_image=True), "[CONFIRM] Image exchange: pending other"),
    "offer_clarified": (_offer_reply("yes", after_clarification=True),
                        "[CONFIRM] Clarification superseded the pending other"),
    "offer_written": (_offer_written, "[ASK_FIRST] Wrote pending_confirmation offer=other"),
    "timer_started": (_timer_started, "[TIMER] Started"),
    "timer_stopped": (_timer_stopped, "[TIMER] Stopped"),
    "task_offer": (_task_offer, "[TASK_HANDLER] Stored pending offer"),
    "task_collision": (_task_collision, "[TASK_SERVICE] Filename collision"),
    "task_cancelled": (_task_cancelled, "[TASK] Cancel record written"),
    "storage_collision": (_storage_collision, "[VAULT] Filename collision, record not written: journal"),
    "json_read": (_json_read, "[JSONIO] read failed: journal (JSONDecodeError)"),
    "json_read_elsewhere": (_json_read_elsewhere, "[JSONIO] read failed: other (JSONDecodeError)"),
    "json_write": (_json_write, "[JSONIO] write failed: journal (OSError)"),
    "index_cache_cleared": (_index_cache_cleared, "[VECTOR_INDEX] Cache cleared for: state_index.json"),
    "index_missing": (_index_missing, "[VECTOR_INDEX] Missing index"),
    "index_oversized": (_index_oversized, "[VECTOR_INDEX] Skipping oversized index"),
    "index_not_a_list": (_index_not_a_list, "[VECTOR_INDEX] Invalid index format"),
    "index_failed": (_index_failed, "[VECTOR_INDEX] Failed to load index"),
    "vault_bind": (_vault_bind, "[VAULT_BIND] vault swapped mid-flight"),
}


@pytest.mark.parametrize("site", APP_LOG_SITES)
def test_app_log_line_carries_no_id_and_no_path(site, vault, monkeypatch, caplog):
    run, line = APP_LOG_SITES[site]
    with caplog.at_level(logging.INFO):
        run(vault, monkeypatch)
    assert "SENTINEL" not in "\n".join(caplog.messages)
    # Control: the site logged its line, so the absence check covered it.
    assert [m for m in caplog.messages if m.startswith(line)], caplog.messages


@pytest.mark.parametrize("offer, logged", [
    ("ask_first", "ask_first"), ("repeat_search", "repeat_search"), (None, "-"),
])
def test_known_offer_and_action_are_logged_by_name(vault, monkeypatch, caplog, offer, logged):
    monkeypatch.setattr(openai_adapter, "state_service", StateService(vault_path=vault))
    with caplog.at_level(logging.INFO):
        openai_adapter._write_pending_record("Offer.", "q", "sess_test_001", offer_kind=offer)
        openai_adapter._check_pending_confirmation("sess_test_001", "yes")
    assert f"[ASK_FIRST] Wrote pending_confirmation offer={logged} (6 chars)" in caplog.messages
    assert "[CONFIRM] User confirmed pending web_search action (follow-up 0 chars)" in caplog.messages


# ---------------------------------------------------------------------------
# Vault swap: the reason reaches the app log, the write block and the client
# ---------------------------------------------------------------------------


@pytest.fixture
def swap(tmp_path, monkeypatch, keyless_client):
    """POST a swap to a vault whose folder name is a sentinel."""
    root = tmp_path / "SENTINEL_VAULT"
    root.mkdir()
    monkeypatch.setenv("EMBER_DEV_MODE", "true")
    monkeypatch.setenv("VAULT_PATH_TEST", str(root))
    return lambda: keyless_client.post("/v1/developer/vault/swap", json={"vault_label": "test"})


def _accessor_raises():
    raise RuntimeError("SENTINEL_EXCEPTION")


def _store_outside():
    return SimpleNamespace(db_path=Path("SENTINEL_ELSEWHERE/memory.db"))


@pytest.mark.parametrize("accessor, reason", [
    pytest.param(_accessor_raises, "memory store failed to resolve: RuntimeError", id="exception"),
    pytest.param(_store_outside, "memory store resolved outside the requested vault", id="outside"),
])
def test_failed_swap_reason_carries_no_exception_text_and_no_path(
    swap, monkeypatch, caplog, accessor, reason,
):
    monkeypatch.setattr(main, "_get_memory_store", accessor)
    with caplog.at_level(logging.INFO):
        response = swap()
        # The class state_service holds: a config reload in another test
        # leaves config.VaultWriteBlocked a different object.
        with pytest.raises(state_service_mod.VaultWriteBlocked):
            StateService().write(StateService.make_record("open_loop", "Synthetic."))
    assert response.status_code == 500
    assert response.json()["detail"] == f"Vault swap not verified: {reason}"
    lines = [m for m in caplog.messages if m.startswith(("[VAULT_SWAP]", "[VAULT_BLOCK]"))]
    assert len(lines) == 2 and all(reason in m for m in lines)
    assert "SENTINEL" not in "\n".join(caplog.messages)


def test_wrong_active_vault_reason_carries_no_path(vault):
    assert main._verify_active_vault(vault / "other") == "active vault is not the requested one"


def test_verified_swap_logs_the_label_not_the_path(swap, caplog):
    with caplog.at_level(logging.INFO):
        assert swap().status_code == 200
    assert "[VAULT_SWAP] verified vault test" in caplog.messages
    assert "SENTINEL" not in "\n".join(caplog.messages)


# ---------------------------------------------------------------------------
# Test isolation: no test writes to the repo's own logs/ folder
# ---------------------------------------------------------------------------


def test_every_log_folder_is_redirected(redirect_log_folders):
    """Every folder src/ builds under logs/ has a temp stand-in, except the
    guard counters, whose recorder is off under pytest."""
    named = {match for file in _SRC.rglob("*.py")
             for match in re.findall(r'/ "logs" / "(\w+)"', file.read_text(encoding="utf-8-sig"))}
    assert "audit" in named  # control: the pattern finds the writers
    redirected = {folder.name for folder in redirect_log_folders.iterdir()}
    assert named - {"observability"} <= redirected


def test_a_write_to_the_watched_log_folder_is_recorded(tmp_path, monkeypatch):
    """Control for conftest's fail_on_real_log_write, on a stand-in folder."""
    assert real_log_writes.root == REPO_ROOT / "logs"
    monkeypatch.setattr(real_log_writes, "root", tmp_path / "watched")
    (tmp_path / "watched").mkdir()
    (tmp_path / "elsewhere.log").write_text("x", encoding="utf-8")
    assert real_log_writes.paths == []
    log_file = tmp_path / "watched" / "a.log"
    log_file.write_text("x", encoding="utf-8")
    assert len(real_log_writes.paths) == 1
    log_file.read_text(encoding="utf-8")
    assert len(real_log_writes.paths) == 1
    real_log_writes.paths.clear()


# ---------------------------------------------------------------------------
# Source guard: a new log line has to keep IDs and paths out
# ---------------------------------------------------------------------------

_LEVELS = {"debug", "info", "warning", "error", "exception", "critical", "log"}
_EXCEPTION_NAMES = {"e", "ex", "exc", "err", "error"}
_EXCEPTION_TEXT = "exception text"
# A record's timestamp is its ID, and names its file. "f" and "p" are the names
# this repo gives a file in a loop.
_ID_OR_PATH = re.compile(
    r"^(id|(.*_)?(session|record|project|task|timer|pending|doc|chunk)_id|"
    r"(.*_)?(ids|path|paths|timestamp|filename)|f|p|" + _EXCEPTION_TEXT + r")$")
# Holds a record's file in this repo, so its .name is an ID too.
_RECORD_FILES = {"f", "p", "file_path"}
# Debug-gated (EMBER_DEBUG): the review log's own file name, a write time.
_ALLOWED = {
    ("llm/adapter.py", "log_path"),
    # Debug-gated too: the loop variable is a message part, not a file.
    ("api/openai_adapter.py", "p"),
    # Rule names from config/constitution.yaml, not record IDs.
    ("safety/review_service.py", "active_principle_ids"),
}


def _is_exception(node) -> bool:
    return isinstance(node, ast.Name) and node.id in _EXCEPTION_NAMES


def _logged_names(node):
    """Identifiers whose value a logged expression prints. A length, a type, a
    label, a comparison and the .name of a file that is no record print
    something else. An exception passed as its own argument is left alone:
    ExceptionTextRedactor reduces it to its type, but it cannot see text that
    str(), repr() or an f-string already baked in."""
    if isinstance(node, ast.FormattedValue) and _is_exception(node.value):
        yield _EXCEPTION_TEXT
        return
    if isinstance(node, ast.Call):
        if (isinstance(node.func, ast.Name) and node.func.id in ("str", "repr")
                and any(_is_exception(arg) for arg in node.args)):
            yield _EXCEPTION_TEXT
            return
        if (isinstance(node.func, ast.Attribute) and node.func.attr == "get"
                and node.args and isinstance(node.args[0], ast.Constant)):
            yield str(node.args[0].value)
            for default in node.args[1:]:
                yield from _logged_names(default)
            return
    if isinstance(node, ast.Compare):
        return
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ("len", "type", "_log_label")):
        return
    if isinstance(node, ast.Attribute) and node.attr == "name":
        if isinstance(node.value, ast.Name) and node.value.id in _RECORD_FILES:
            yield node.value.id
        return
    if isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, ast.Attribute):
        yield node.attr
    elif isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
        yield str(node.slice.value)
    else:
        for child in ast.iter_child_nodes(node):
            yield from _logged_names(child)


def _ids_and_paths_logged(source: str) -> list[tuple[int, str]]:
    return [(call.lineno, name) for call in ast.walk(ast.parse(source))
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr in _LEVELS
            for arg in (*call.args, *(k.value for k in call.keywords))
            for name in _logged_names(arg) if _ID_OR_PATH.match(name)]


def test_no_logger_call_in_src_is_passed_an_id_or_a_path():
    found = []
    for file in sorted(_SRC.rglob("*.py")):
        relative = file.relative_to(_SRC).as_posix()
        found += [f"{relative}:{line} {name}"
                  for line, name in _ids_and_paths_logged(file.read_text(encoding="utf-8-sig"))
                  if (relative, name) not in _ALLOWED]
    assert found == []


@pytest.mark.parametrize("call, flagged", [
    pytest.param("logger.info('x %s', session_id)", True, id="control-name"),
    pytest.param("logger.info('x %s', record.id)", True, id="control-attribute"),
    pytest.param("logger.info('x %s', meta['timer_id'])", True, id="control-key"),
    pytest.param("logger.info(f'x {file_path}')", True, id="control-f-string"),
    pytest.param("logger.info('x %s', record.timestamp)", True, id="control-timestamp"),
    pytest.param("logger.info('x %s', file_path.name)", True, id="control-record-file-name"),
    pytest.param("logger.info('x', extra={'s': session_id})", True, id="control-keyword"),
    pytest.param("logger.info('x %s', r.get('id'))", True, id="control-get"),
    pytest.param("logger.info('x %s', r.get('kind', session_id))", True, id="control-get-default"),
    pytest.param("logger.info('x %s', source_record_ids)", True, id="control-plural"),
    pytest.param("logger.info('x %s', str(exc))", True, id="control-exception-str"),
    pytest.param("logger.info('x %s', repr(e))", True, id="control-exception-repr"),
    pytest.param("logger.info(f'x {exc}')", True, id="control-exception-f-string"),
    pytest.param("logger.log(logging.INFO, 'x %s', session_id)", True, id="control-log-level"),
    pytest.param("logger.info('x %s', r.get('kind'))", False, id="get-other-key"),
    pytest.param("logger.info('x %s', exc)", False, id="exception-argument"),
    pytest.param("logger.info(f'x {type(exc).__name__}')", False, id="exception-type"),
    pytest.param("logger.info('x %s', index_path.name)", False, id="index-file-name"),
    pytest.param("logger.info('x %s', _log_label(p))", False, id="label"),
    pytest.param("logger.info('x %s', project_id is not None)", False, id="comparison"),
    pytest.param("logger.info('x %d', len(session_id))", False, id="length"),
])
def test_guard_flags_ids_and_paths(call, flagged):
    assert bool(_ids_and_paths_logged(call)) == flagged
