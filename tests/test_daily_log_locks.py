"""
tests/test_daily_log_locks.py

Overlapping writes to the deviation, vision and tiering logs keep every line.
The audit log is covered in test_audit_log_lock.py.
"""

from __future__ import annotations

import contextlib

import pytest

from src.llm import vision_service
from src.safety import deviation_detector
from src.tiering import tiering_service
from tests.staged_append import LOCKED_WAIT_S, UNLOCKED_WAIT_S, lines_after_two_writes

WRITERS = {
    "deviation": (
        deviation_detector,
        lambda: deviation_detector._log_detection("synthetic", "YES", 0.5, 1, "default"),
    ),
    "vision": (
        vision_service,
        lambda: vision_service._log_vision("vision_triggered", image_count=1),
    ),
    "tiering": (
        tiering_service,
        lambda: tiering_service.TieringService()._log_transitions({"total": 1}),
    ),
}


@pytest.mark.parametrize("name", WRITERS)
def test_overlapping_writes_keep_both_lines(name, tmp_path, monkeypatch):
    module, write = WRITERS[name]
    monkeypatch.setattr(module, "_LOG_DIR", tmp_path)
    assert lines_after_two_writes(monkeypatch, tmp_path, write, wait_s=LOCKED_WAIT_S) == 2


@pytest.mark.parametrize("name", WRITERS)
def test_control_without_the_lock_a_line_is_lost(name, tmp_path, monkeypatch):
    """The test above would also pass if the two writes never overlapped."""
    module, write = WRITERS[name]
    monkeypatch.setattr(module, "_LOG_DIR", tmp_path)
    monkeypatch.setattr(module, "_log_lock", contextlib.nullcontext())
    assert lines_after_two_writes(monkeypatch, tmp_path, write, wait_s=UNLOCKED_WAIT_S) == 1
