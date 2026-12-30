"""Read the current comparison bundle without exposing filesystem paths as inputs."""
from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path
from typing import Any

from review_tasks.infrastructure.git import ToolError, git_result
from review_tasks.infrastructure.locks import ResourceBusyError, task_lock

from .contracts import ApiError

MAX_BYTES = 2 * 1024 * 1024
MAX_LINES = 40_000
SIDES = ("before", "after")


def _checked_stat(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError("Unexpected link in comparison")
    return info


def _root(task: Path) -> Path:
    root = task / "_review_info" / "changes"
    for folder in (task, root.parent, root, root / "before", root / "after"):
        if not stat.S_ISDIR(_checked_stat(folder).st_mode):
            raise OSError("Missing comparison directory")
    return root


def has_comparison(task: Path) -> bool:
    try:
        _root(task)
        return True
    except (OSError, ValueError):
        return False


def _inventory(root: Path) -> tuple[str, dict[str, set[str]]]:
    # The producer replaces the bundle under task_lock. Include both sides in
    # every file id so a repeat cannot silently change the meaning of a click.
    digest = hashlib.blake2b(digest_size=16)
    files: dict[str, set[str]] = {}
    for side in SIDES:
        base = root / side
        pending = [base]
        while pending:
            folder = pending.pop()
            for path in sorted(folder.iterdir()):
                info = _checked_stat(path)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                    name = path.relative_to(base).as_posix()
                    files.setdefault(name, set()).add(side)
                    digest.update(repr((side, name, info.st_ino, info.st_size, info.st_mtime_ns,
                                        info.st_ctime_ns)).encode())
                else:
                    raise OSError("Unexpected comparison entry")
    return digest.hexdigest(), files


def _diff(root: Path, options: list[str], left: str, right: str) -> bytes:
    result = git_result([
        "-c", "core.autocrlf=false", "-c", f"core.bigFileThreshold={MAX_BYTES}",
        "diff", "--no-index", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
        *options, "--", left, right,
    ], cwd=root, local_only=True, timeout=20)
    if result.returncode not in (0, 1):  # --no-index returns 1 for differences.
        raise ToolError("Cannot compare files")
    return result.stdout


def _statistics(root: Path) -> dict[str, tuple[int, int]]:
    raw = _diff(root, ["--numstat", "-z"], *SIDES)
    result = {}
    # With distinct directory prefixes Git emits counts, old path and new path
    # as three NUL-delimited fields. Names may contain whitespace, including tabs.
    fields = raw.split(b"\0")[:-1]
    for counts, old, new in zip(fields[::3], fields[1::3], fields[2::3], strict=True):
        added, removed, _ = counts.split(b"\t", 2)
        if added != b"-":
            path = old if new == b"/dev/null" else new
            _, name = path.split(b"/", 1)
            result[name.decode()] = int(added), int(removed)
    return result


def _preview(root: Path, name: str, sides: set[str]) -> dict[str, Any]:
    paths = [root / side / name for side in SIDES if side in sides]
    limit = {"notice": "Файл слишком большой для просмотра."}
    if any(path.stat().st_size > MAX_BYTES for path in paths):
        return limit
    line_count = 0
    for path in paths:
        data = path.read_bytes()
        if b"\0" in data:
            return {"notice": "Двоичный файл. Построчное сравнение недоступно."}
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            return {"notice": "Для просмотра нужен текст в кодировке UTF-8."}
        line_count += data.count(b"\n") + int(bool(data) and not data.endswith(b"\n"))
        if line_count > MAX_LINES:
            return limit
    # Full context keeps folding local to the page. A single hunk also makes
    # source lines that look like patch headers unambiguous.
    left, right = ((Path(side) / name).as_posix() if side in sides else "/dev/null" for side in SIDES)
    patch = _diff(root, ["--text", f"--unified={MAX_LINES}"], left, right)
    lines = patch.decode().split("\n")
    start = next((i + 1 for i, line in enumerate(lines) if line.startswith("@@ ")), len(lines))
    return {"lines": [line.removesuffix("\r") for line in lines[start:] if line]}


def read_changes(task: Path, file_id: str | None = None) -> dict[str, Any]:
    if not has_comparison(task):
        raise ApiError("changes_unavailable", "Сравнение недоступно.", status=404)
    try:
        with task_lock(task):
            root = _root(task)
            version, files = _inventory(root)
            names = sorted(files)
            if file_id is not None:
                match = re.fullmatch(r"([0-9a-f]{32})-([0-9]{1,9})", file_id)
                if not match:
                    raise ApiError("change_not_found", "Файл не найден.", status=404)
                if match[1] != version:
                    raise ApiError("changes_updated", "Изменения обновлены. Перезагрузите страницу.", status=409)
                index = int(match[2])
                if index >= len(names):
                    raise ApiError("change_not_found", "Файл не найден.", status=404)
                name = names[index]
                return _preview(root, name, files[name])

            counts = _statistics(root)
            entries = []
            for index, name in enumerate(names):
                sides = files[name]
                kind = "modified" if len(sides) == 2 else "added" if "after" in sides else "deleted"
                added, removed = counts.get(name, (None, None))
                entries.append({"id": f"{version}-{index}", "path": name, "kind": kind,
                                "added": added, "removed": removed})
            return {"files": entries}
    except ResourceBusyError as exc:
        raise ApiError("changes_busy", "Сравнение обновляется. Повторите попытку.", status=409) from exc
    except ApiError:
        raise
    except (OSError, ToolError, ValueError) as exc:
        raise ApiError("changes_unavailable", "Не удалось прочитать сравнение.", status=409) from exc
