"""File storage, rotation and snapshots of service events."""
from __future__ import annotations

import os
import tempfile
import threading
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple

from ..infrastructure.jsonl import FileSignature, append_line, file_info, open_checked, validated_prefix, verified_length
from .event_schema import encode_event, validate_event

MAX_BYTES = 10 * 1024 * 1024
ARCHIVES = 5
_INVALID = (OSError, ValueError, TypeError, RecursionError, OverflowError)


class EventSnapshot(NamedTuple):
    content: str | None
    available_archives: list[int]
    missing: bool


def _validated_bytes(stream: BinaryIO, *, current: bool) -> bytes:
    data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Oversized log")
    return validated_prefix(data, validate_event, allow_tail=current)


class ServiceEvents:
    def __init__(self, root: Path) -> None:
        self.directory = root / "logs"
        self._lock = threading.Lock()
        self._verified: FileSignature | None = None

    def _path(self, number: int) -> Path:
        if number not in range(ARCHIVES + 1):
            raise ValueError("Unknown archive")
        return self.directory / ("events.jsonl" if not number else f"events.jsonl.{number}")

    def _rotate(self, length: int) -> None:
        existing = []
        for number in range(ARCHIVES, 0, -1):
            try:
                with open_checked(self._path(number)) as stream:
                    _validated_bytes(stream, current=False)
                existing.append(number)
            except FileNotFoundError:
                continue
        with open_checked(self._path(0), write=True) as stream:
            if len(_validated_bytes(stream, current=True)) != length:
                raise OSError("Log changed")
            if os.fstat(stream.fileno()).st_size > length:
                stream.truncate(length)

        # A locked current file must fail before any archive moves. Keep the
        # oldest archive until all the renames have succeeded.
        staging = Path(tempfile.mkdtemp(dir=self.directory, prefix=".rotate-"))
        current, oldest = staging / "current", staging / "oldest"
        moved: list[tuple[Path, Path]] = []

        def move(source: Path, target: Path) -> None:
            source.replace(target)
            moved.append((source, target))

        try:
            move(self._path(0), current)
            for number in existing:
                move(self._path(number), oldest if number == ARCHIVES else self._path(number + 1))
            move(current, self._path(1))
            if ARCHIVES in existing:
                oldest.unlink()
        except OSError:
            for source, target in reversed(moved):
                target.replace(source)
            raise
        finally:
            # Never recursively discard files if rollback itself failed.
            staging.rmdir()

    def emit(self, event: str, level: str = "INFO", **fields: Any) -> None:
        with self._lock:
            try:
                line = encode_event(event, level, fields)
                if len(line) > MAX_BYTES:
                    return
                self.directory.mkdir(parents=True, exist_ok=True)
                with open_checked(self._path(0), write=True) as stream:
                    length = verified_length(stream, self._verified, lambda: _validated_bytes(stream, current=True))
                    if length + len(line) <= MAX_BYTES:
                        self._verified = append_line(stream, length, line)
                        return
                self._rotate(length)
                with open_checked(self._path(0), write=True) as stream:
                    if os.fstat(stream.fileno()).st_size == 0:
                        self._verified = append_line(stream, 0, line)
            except _INVALID:
                self._verified = None

    def snapshot(self, number: int) -> EventSnapshot:
        """Return content, selectable positions and whether the requested archive is missing."""
        with self._lock:
            available = []
            for other in range(ARCHIVES + 1):
                if other != number:
                    try:
                        file_info(self._path(other))
                        available.append(other)
                    except OSError:
                        continue
            try:
                with open_checked(self._path(number)) as stream:
                    data = _validated_bytes(stream, current=number == 0)
                return EventSnapshot(data.decode(), sorted([number, *available]), missing=False)
            except FileNotFoundError:
                return EventSnapshot(None, available, missing=number != 0)
            except _INVALID:
                return EventSnapshot(None, available, missing=False)
