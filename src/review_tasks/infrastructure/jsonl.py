"""Checked access to regular JSONL files with recoverable incomplete tails."""
from __future__ import annotations

import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator

FileSignature = tuple[str, int, int, int, int, int]


def check_directory(path: Path) -> None:
    directory = path.lstat()
    if not stat.S_ISDIR(directory.st_mode) or getattr(directory, "st_reparse_tag", 0):
        raise OSError("Unsafe JSONL directory")


def file_info(path: Path) -> os.stat_result:
    check_directory(path.parent)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or getattr(info, "st_reparse_tag", 0):
        raise OSError("Unsafe JSONL file")
    return info


@contextmanager
def open_checked(path: Path, *, write: bool = False) -> Iterator[BinaryIO]:
    try:
        info = file_info(path)
    except FileNotFoundError:
        if not write:
            raise
        with path.open("xb"):
            pass
        info = file_info(path)
    with path.open("r+b" if write else "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(info, opened) or opened.st_nlink != 1:
            raise OSError("JSONL file replaced")
        yield stream


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return record


def validated_prefix(
    data: bytes, validate: Callable[[dict[str, Any]], None], *, allow_tail: bool = True,
) -> bytes:
    if data and not data.endswith(b"\n"):
        end = data.rfind(b"\n")
        if not allow_tail or end < 0:
            raise ValueError("Invalid JSONL file")
        data = data[:end + 1]
    if b"\r" in data:
        raise ValueError("Invalid line ending")
    for line in data.splitlines():
        record = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_fields)
        if not isinstance(record, dict):
            raise ValueError("Expected JSON object")
        validate(record)
    return data


def _signature(stream: BinaryIO, info: os.stat_result) -> FileSignature:
    # A different path can have different validation rules, even for the same inode.
    return stream.name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def verified_length(stream: BinaryIO, verified: FileSignature | None, read_prefix: Callable[[], bytes]) -> int:
    info = os.fstat(stream.fileno())
    return info.st_size if _signature(stream, info) == verified else len(read_prefix())


def append_line(stream: BinaryIO, length: int, line: bytes) -> FileSignature:
    stream.seek(length)
    if os.fstat(stream.fileno()).st_size > length:
        stream.truncate()
    stream.write(line)
    stream.flush()
    return _signature(stream, os.fstat(stream.fileno()))
