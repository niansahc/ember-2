"""
src/core/preferences.py

User preferences store. Simple mutable JSON file in the vault root.

Unlike memory records, preferences are mutable by design — they represent
the user's current choices, not historical artifacts. The file is created
on first write if it does not exist.

Location: private_vault/preferences.json
"""

from __future__ import annotations

import functools
import logging
import threading
from pathlib import Path

from src.core.config import get_private_vault_path
from src.core.jsonio import JsonIoError, JsonMissingError, safe_read_json, safe_write_json

logger = logging.getLogger("ember.preferences")

# Held for every read and every read-then-save. On Windows an open reader and
# os.replace can refuse each other, so an overlap would fail the save or make
# a good file look unreadable. Re-entrant because update() calls read().
_lock = threading.RLock()


def _locked(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)
    return wrapper


class PreferencesUnavailableError(Exception):
    """The preferences file cannot be read, or the vault folder is missing, so
    the user's choices are unknown. Not a JsonIoError: callers that report a
    failed write as "could not save" must not catch it."""


class WeakerLockError(Exception):
    """The update turns a UI lock off or lengthens the idle time, and the
    caller did not say that is allowed. Nothing was saved."""


_LOCK_SWITCHES = ("lock_on_launch", "idle_lock_enabled")
_DEFAULT_IDLE_MINUTES = 15  # what the UI uses when no usable time is stored


def _weakens_lock(stored: dict, updates: dict) -> bool:
    if any(stored.get(k) and k in updates and not updates[k] for k in _LOCK_SWITCHES):
        return True
    if "idle_timeout" not in updates:
        return False
    current = stored.get("idle_timeout")
    if isinstance(current, bool) or not isinstance(current, (int, float)) or not current > 0:
        current = _DEFAULT_IDLE_MINUTES
    return updates["idle_timeout"] > current


# S9: tracks vault paths whose B-WEB-001 migration write has permanently
# failed (e.g. read-only vault, full disk). After the first failure for a
# given path, subsequent reads skip the write attempt and downgrade the log
# to DEBUG to avoid log flooding. Cleared on successful migration write so
# a recovered vault re-enables the warning + retry path.
_migration_write_failed_paths: set[Path] = set()

# Default values for all known preference fields. GET /v1/preferences
# merges these under the stored values so the response always includes
# every known field, even if the user has never set it. New preference
# fields should be added here with their default value.
PREFERENCE_DEFAULTS: dict = {
    "conversational_style": "balanced",
    "web_search_autonomous": True,
    "first_run_tour_complete": False,
    # context_length defaults to None — num_ctx_for resolves it from
    # MODEL_CONTEXT_WINDOWS for the active model when no explicit override is
    # set (B-QUAL-001). The key is present (not absent) so the GET /v1/preferences
    # response contract — every known field always returned — is preserved.
    "context_length": None,
    "bare_mode": False,
    # Issue #138: gates whether an attached image is sent to the vision
    # preprocessor at all. Defaults True so existing installs keep the
    # ADR-032 auto-trigger behavior unless a user explicitly opts out.
    "vision_enabled": True,
    # ADR-049: the Thinking setting. Off by default: conversation turns send
    # think=False. On sends no think argument, so the model uses its own
    # default. Read only through generation_thinking_enabled().
    "generation_think": False,
}


def _get_prefs_path(vault_path: Path | None = None) -> Path:
    """Return the path to the preferences file."""
    vault = vault_path or get_private_vault_path()
    return vault / "preferences.json"


def _load(path: Path) -> dict:
    """The stored values; {} when the vault has no such file (a new vault)."""
    try:
        stored = safe_read_json(path)
    except JsonMissingError:
        if path.parent.is_dir():
            return {}
        reason = "vault folder missing"
    except JsonIoError as exc:
        reason = type(exc.__cause__).__name__
    else:
        if isinstance(stored, dict):
            return stored
        reason = "not a JSON object"
    logger.warning("[PREFERENCES] stored preferences unavailable: %s", reason)
    raise PreferencesUnavailableError(reason)


@_locked
def read(vault_path: Path | None = None) -> dict:
    """
    Read all preferences. Returns PREFERENCE_DEFAULTS merged with stored
    values — stored values take priority. The response always includes
    every known field so callers don't need to handle missing keys.

    Raises PreferencesUnavailableError when the file exists but cannot be
    read, or the vault folder is missing: returning defaults would drop the
    lock settings, and the next update would save those defaults over the
    user's choices.

    B-WEB-001 / v0.16.0 migration: v0.15.x vaults stored
    web_search_autonomous=False as the active default. v0.16.0 flipped the
    default to True but did not migrate stored values, so users with old
    vaults silently kept the False — first weather query triggered ask-first
    instead of autonomous search. This function performs a one-shot, atomic
    in-read migration: if the stored file has web_search_autonomous=False AND
    no prefs_schema_version sentinel, the value is upgraded to True and a
    schema version is written before this function returns. Files written by
    v0.17.1+ carry the sentinel and are immune to re-migration. A user who
    deliberately sets False after the v0.17.0 ask-first UI ships will have
    the sentinel present and their choice will be preserved.

    The check + migration + write happen inside the same read() invocation —
    a two-pass design (read → check → migrate → re-read) opens a window
    where a deliberate user choice could be clobbered by an interleaved read.
    """
    path = _get_prefs_path(vault_path)
    stored = _load(path)

    # Atomic migration: gated on the schema-version sentinel so this fires
    # at most once per vault. The check inspects the in-memory stored dict
    # before any caller sees the value.
    if (
        stored.get("web_search_autonomous") is False
        and "prefs_schema_version" not in stored
    ):
        stored["web_search_autonomous"] = True
        stored["prefs_schema_version"] = 1
        # S9: skip the write attempt if a prior write already failed
        # permanently for this path. The in-memory migration still applies,
        # but we stop hammering the disk and flooding logs.
        if path in _migration_write_failed_paths:
            logger.debug(
                "[PREFERENCES] Skipping migration write for %s (prior failure)",
                path.name,
            )
        else:
            try:
                safe_write_json(path, stored)
                # Only log the success message after the write actually
                # succeeded -- avoids the misleading "one-shot" claim when
                # the write later raises.
                logger.info(
                    "[PREFERENCES] Migrated v0.15.x web_search_autonomous=False -> True (one-shot, sentinel set)"
                )
                # In case this path was previously failing and the underlying
                # condition cleared, stop suppressing future attempts.
                _migration_write_failed_paths.discard(path)
            except JsonIoError as exc:
                logger.warning(
                    "[PREFERENCES] Migration write failed for %s: %s", path.name, type(exc).__name__
                )
                _migration_write_failed_paths.add(path)

    return {**PREFERENCE_DEFAULTS, **stored}


def get(key: str, default=None, vault_path: Path | None = None):
    """Get a single preference value, with a default if not set.

    Falls back to PREFERENCE_DEFAULTS when the file cannot be read, so a
    damaged file does not fail a chat turn (ADR-039).
    """
    try:
        return read(vault_path).get(key, default)
    except PreferencesUnavailableError:
        return PREFERENCE_DEFAULTS.get(key, default)


def generation_thinking_enabled(vault_path: Path | None = None, *, strict: bool = False) -> bool:
    """True when the user has turned the Thinking setting on (ADR-049).

    Only the JSON boolean true counts as on. A missing key, null, or any
    other value (PATCH /v1/preferences accepts arbitrary JSON, so a client
    can store "true" or 1) reads as off, the default. The chat handler calls
    this once per request and passes the result down, so a change applies
    from the next exchange and never to one already running.

    An unreadable file reads as off, or raises PreferencesUnavailableError
    with strict=True (the settings endpoint).
    """
    if strict:
        return read(vault_path).get("generation_think") is True
    return get("generation_think", False, vault_path) is True


def write(key: str, value, vault_path: Path | None = None) -> None:
    """Set a single preference value. Creates the file if needed."""
    update({key: value}, vault_path)


@_locked
def update(updates: dict, vault_path: Path | None = None, *,
           allow_weaker_lock: bool = False) -> None:
    """Update multiple preference values at once. Raises WeakerLockError, and
    saves nothing, for a weaker UI lock unless `allow_weaker_lock`."""
    path = _get_prefs_path(vault_path)
    prefs = read(path.parent)
    if not allow_weaker_lock and _weakens_lock(prefs, updates):
        raise WeakerLockError
    prefs.update(updates)
    # Marks every value here as the user's own, so read() never takes a saved
    # web_search_autonomous=False for the v0.15 default.
    prefs["prefs_schema_version"] = 1
    safe_write_json(path, prefs)
