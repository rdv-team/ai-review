"""Bounded interprocess locks for resources updated by atomic replacement."""

from __future__ import annotations

import errno
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class ResourceBusyError(TimeoutError):
    """Another process held the resource for the full wait period."""


@contextmanager
def file_lock(lock_path: Path, *, busy_message: str, timeout: float = 5.0) -> Iterator[None]:
    # Keep the separate lock file so all processes keep using the same inode.
    with lock_path.open("a+b") as handle:
        deadline = time.monotonic() + timeout
        while True:
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ResourceBusyError(busy_message) from None
                time.sleep(min(0.05, remaining))
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def task_lock(task_dir: Path, *, timeout: float = 5.0) -> Iterator[None]:
    task_dir = task_dir.resolve()
    task_dir.parent.mkdir(parents=True, exist_ok=True)
    # The task may be rebuilt under the lock, so place it beside the directory.
    with file_lock(
        task_dir.parent / f".{task_dir.name}.changes.lock",
        busy_message=f"Каталог сравнения занят: {task_dir}",
        timeout=timeout,
    ):
        yield
