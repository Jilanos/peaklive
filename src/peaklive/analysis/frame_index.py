"""Session-local raw CAN frames, grouped by identifier in bounded binary blocks."""

from __future__ import annotations

import heapq
import json
import sqlite3
import struct
from contextlib import closing
from pathlib import Path

from peaklive.domain import CanFrame

# Source position, timestamp, payload, channel entry, DLC, remote/Tx flags.
_FRAME = struct.Struct("<Qd8sHBB")
_FLUSH_FRAMES = 8192
_VERSION = 1


def frame_index_path(history_path: Path) -> Path:
    return history_path.with_suffix(".frames.sqlite3")


def _signature(source: Path) -> list:
    stat = source.stat()
    return [str(source.resolve()), stat.st_size, stat.st_mtime_ns, stat.st_ino, stat.st_dev]


class FrameIndexBuilder:
    """Publish an index only after a complete, unchanged source has been read."""

    def __init__(self, path: Path, source: Path) -> None:
        self.path = path
        self.source = source
        self.signature = _signature(source)
        self.partial = path.with_suffix(".partial")
        path.unlink(missing_ok=True)
        self.partial.unlink(missing_ok=True)
        self.connection = sqlite3.connect(self.partial)
        try:
            self.connection.execute("CREATE TABLE blocks (id INTEGER, data BLOB)")
            self.connection.execute("CREATE INDEX by_id ON blocks(id)")
            self.connection.execute("CREATE TABLE metadata (data TEXT)")
        except Exception:
            self.close()
            raise
        self.buffers: dict[int, bytearray] = {}
        self.channels: dict[str, int] = {}
        self.pending = 0
        self.position = 0

    def append(self, frame: CanFrame) -> None:
        key = (frame.arbitration_id << 1) | int(frame.is_extended_id)
        channel = self.channels.get(frame.channel)
        if channel is None:
            channel = len(self.channels)
            self.channels[frame.channel] = channel
        block = self.buffers.get(key)
        if block is None:
            block = self.buffers[key] = bytearray()
        flags = int(frame.is_remote_frame) | (int(frame.direction == "tx") << 1)
        block.extend(
            _FRAME.pack(self.position, frame.timestamp, frame.data, channel, frame.dlc, flags)
        )
        self.position += 1
        self.pending += 1
        if self.pending >= _FLUSH_FRAMES:
            self.flush()

    def flush(self) -> None:
        self.connection.executemany("INSERT INTO blocks VALUES (?, ?)", self.buffers.items())
        self.connection.commit()
        self.buffers.clear()
        self.pending = 0

    def finish(self) -> None:
        if _signature(self.source) != self.signature:
            raise RuntimeError("Source capture changed during indexing")
        self.flush()
        self.connection.execute(
            "INSERT INTO metadata VALUES (?)",
            (
                json.dumps(
                    {
                        "version": _VERSION,
                        "source": self.signature,
                        "channels": list(self.channels),
                    }
                ),
            ),
        )
        self.connection.commit()
        self.connection.close()
        self.partial.replace(self.path)

    def close(self) -> None:
        self.connection.close()
        self.partial.unlink(missing_ok=True)


def indexed_frames(path: Path, source: Path, keys: set[tuple[int, bool]]):
    """Read requested IDs in source order, rejecting incomplete or obsolete indexes."""
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
        row = connection.execute("SELECT data FROM metadata").fetchone()
        metadata = json.loads(row[0]) if row else {}
        if metadata.get("version") != _VERSION or metadata.get("source") != _signature(source):
            raise RuntimeError("Source frame index is incomplete or obsolete")
        channels = metadata["channels"]

        def frames(arbitration_id: int, extended: bool):
            key = (arbitration_id << 1) | int(extended)
            blocks = connection.execute("SELECT data FROM blocks WHERE id=? ORDER BY rowid", (key,))
            for (data,) in blocks:
                for position, timestamp, payload, channel, dlc, flags in _FRAME.iter_unpack(data):
                    frame = CanFrame(
                        timestamp,
                        arbitration_id,
                        b"" if flags & 1 else payload[:dlc],
                        channels[channel],
                        extended,
                        bool(flags & 1),
                        "tx" if flags & 2 else "rx",
                        dlc,
                    )
                    yield position, frame

        streams = [frames(identifier, extended) for identifier, extended in keys]
        for _, frame in heapq.merge(*streams, key=lambda item: item[0]):
            yield frame
