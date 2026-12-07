"""Committed history metadata shared by a session's in-process connections.

Readers use an immutable snapshot without waiting for the writer's lock.
Only store mutations take that lock. SQLite connections remain thread-owned.
The weak registry retains no session after its store instances are released.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from threading import RLock
from weakref import WeakValueDictionary


class HistoryMetadata:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.lock = RLock()
        self.reload(connection)

    def reload(self, connection: sqlite3.Connection) -> None:
        low, high, count, last = connection.execute(
            "SELECT MIN(timestamp), MAX(timestamp), COUNT(*), "
            "COALESCE(MAX(sample_id), 0) FROM samples"
        ).fetchone()
        bounds = None if low is None else (float(low), float(high))
        self.snapshot = bounds, (int(count), int(last))

    def appended(self, low: float, high: float, count: int, last: int) -> None:
        bounds, revision = self.snapshot
        if bounds is not None:
            low, high = min(low, bounds[0]), max(high, bounds[1])
        self.snapshot = (low, high), (revision[0] + count, last)


_registry: WeakValueDictionary[Path, HistoryMetadata] = WeakValueDictionary()
_registry_lock = RLock()


def session_metadata(path: Path, connection: sqlite3.Connection) -> HistoryMetadata:
    key = path.resolve()
    with _registry_lock:
        metadata = _registry.get(key)
        if metadata is None:
            metadata = HistoryMetadata(connection)
            _registry[key] = metadata
        return metadata
