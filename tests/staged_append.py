"""
tests/staged_append.py

Two overlapping appends to one daily log, for the tests of the log locks.

Windows appends in two steps: find the end of the file, then write there. Two
writers that both find the end first write over each other. Linux appends in
one step, so on CI a plain stress test loses nothing with or without a lock.
The append here takes the two steps on every platform and holds each writer
between them until the other has got as far.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path

from tests.conftest import run_in_threads

# With the lock held the second writer cannot arrive, so the first waits this out.
LOCKED_WAIT_S = 0.3
# Without the lock it does arrive; this only bounds a hang.
UNLOCKED_WAIT_S = 20


class _StagedAppend:
    def __init__(self, path: Path, wait_for_other: Callable[[], None]) -> None:
        self._file = path.open("r+b")
        self._end = self._file.seek(0, 2)
        self._wait_for_other = wait_for_other

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self._file.close()

    def write(self, text: str) -> None:
        self._wait_for_other()
        self._file.seek(self._end)
        self._file.write(text.encode("utf-8"))


def lines_after_two_writes(monkeypatch, log_dir: Path, write: Callable[[], None],
                           *, wait_s: float) -> int:
    """Call write() on two threads at once and count the lines in log_dir."""
    arrivals: list[int] = []
    both_arrived = threading.Event()
    real_open = Path.open

    def wait_for_other() -> None:
        arrivals.append(threading.get_ident())
        if len(arrivals) == 2:
            both_arrived.set()
        both_arrived.wait(wait_s)

    def staged_open(self, mode="r", *args, **kwargs):
        if mode == "a" and self.parent == log_dir:
            real_open(self, "a").close()
            return _StagedAppend(self, wait_for_other)
        return real_open(self, mode, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", staged_open)
        _, errors = run_in_threads(lambda _i: write(), 2)
    assert errors == []
    return sum(len(path.read_text(encoding="utf-8").splitlines())
               for path in log_dir.glob("*.log"))
