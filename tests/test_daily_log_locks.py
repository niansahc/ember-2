"""
tests/test_daily_log_locks.py

Overlapping writes to the audit, deviation, vision and tiering logs keep every
line.

Windows appends in two steps: find the end of the file, then write there. Two
writers that both find the end first write over each other. Linux appends in
one step, so on CI a plain stress test loses nothing with or without a lock.
The append here takes the two steps on every platform and holds each writer
between them until the other has got as far.
"""

from __future__ import annotations

import contextlib
import io
import threading
from pathlib import Path

import pytest

import src.api.main as main
from src.core import daily_log
from src.llm import vision_service
from src.safety import deviation_detector
from src.tiering import tiering_service
from tests.conftest import run_in_threads

# With the lock held the second writer cannot arrive, so the first waits this out.
LOCKED_WAIT_S = 0.3
# Without the lock it does arrive; this only bounds a hang.
UNLOCKED_WAIT_S = 20

# name: (module, its log folder attribute, one write)
WRITERS = {
    "audit": (
        main, "_AUDIT_LOG_DIR",
        lambda: main._write_audit_log("GET", "/synthetic", "127.0.0.1", 200, 1),
    ),
    "deviation": (
        deviation_detector, "_LOG_DIR",
        lambda: deviation_detector._log_detection("synthetic", "YES", 0.5, 1, "default"),
    ),
    "vision": (
        vision_service, "_LOG_DIR",
        lambda: vision_service._log_vision("vision_triggered", image_count=1),
    ),
    "tiering": (
        tiering_service, "_LOG_DIR",
        lambda: tiering_service.TieringService()._log_transitions({"total": 1}),
    ),
}


def _lines_after_two_writes(name, log_dir, monkeypatch, *, wait_s) -> int:
    """Run one writer on two threads at once and count the lines it leaves."""
    module, dir_attr, write = WRITERS[name]
    monkeypatch.setattr(module, dir_attr, log_dir)
    both_at_the_end = threading.Barrier(2)
    real_open = Path.open

    @contextlib.contextmanager
    def staged_append(path):
        path.touch()
        with real_open(path, "r+b") as f:
            f.seek(0, 2)
            text = io.StringIO()
            yield text
            with contextlib.suppress(threading.BrokenBarrierError):
                both_at_the_end.wait(wait_s)
            f.write(text.getvalue().encode("utf-8"))

    def staged_open(self, mode="r", *args, **kwargs):
        if mode == "a" and self.parent == log_dir:
            return staged_append(self)
        return real_open(self, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", staged_open)
        _, errors = run_in_threads(lambda _i: write(), 2)
    assert errors == []
    return sum(len(path.read_text(encoding="utf-8").splitlines())
               for path in log_dir.glob("*.log"))


@pytest.mark.parametrize("name", WRITERS)
def test_overlapping_writes_keep_both_lines(name, tmp_path, monkeypatch):
    assert _lines_after_two_writes(name, tmp_path, monkeypatch, wait_s=LOCKED_WAIT_S) == 2


@pytest.mark.parametrize("name", WRITERS)
def test_control_without_the_lock_a_line_is_lost(name, tmp_path, monkeypatch):
    """The test above would also pass if the two writes never overlapped."""
    monkeypatch.setattr(daily_log, "_append_lock", contextlib.nullcontext())
    assert _lines_after_two_writes(name, tmp_path, monkeypatch, wait_s=UNLOCKED_WAIT_S) == 1
