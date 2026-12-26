"""
src/core/daily_log.py

Append one line to a daily log file under logs/.
"""

from __future__ import annotations

import threading
from pathlib import Path

# On Windows, overlapping appends to one file lose lines. This covers the
# threads of one process, not two processes writing the same file.
_append_lock = threading.Lock()


def append_line(path: Path, line: str) -> None:
    """Append `line` and a newline to `path`. Raises when the write fails;
    the caller decides whether that matters."""
    with _append_lock, path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
