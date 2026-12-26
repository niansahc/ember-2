"""
tests/test_audit_log_lock.py

Audit log writes that overlap keep every line.
"""

from __future__ import annotations

import contextlib

import src.api.main as main
from tests.staged_append import LOCKED_WAIT_S, UNLOCKED_WAIT_S, lines_after_two_writes


def _write() -> None:
    main._write_audit_log("GET", "/synthetic", "127.0.0.1", 200, 1)


def test_overlapping_audit_writes_keep_both_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "_AUDIT_LOG_DIR", tmp_path)
    assert lines_after_two_writes(monkeypatch, tmp_path, _write, wait_s=LOCKED_WAIT_S) == 2


def test_control_without_the_lock_a_line_is_lost(tmp_path, monkeypatch):
    """The test above would also pass if the two writes never overlapped."""
    monkeypatch.setattr(main, "_AUDIT_LOG_DIR", tmp_path)
    monkeypatch.setattr(main, "_audit_log_lock", contextlib.nullcontext())
    assert lines_after_two_writes(monkeypatch, tmp_path, _write, wait_s=UNLOCKED_WAIT_S) == 1
