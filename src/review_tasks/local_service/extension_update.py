"""Serve the unpacked Chrome extension from the operator's application checkout."""

from __future__ import annotations

import io
import os
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from pydantic import BaseModel, Field

from .contracts import ApiError

# Never walk the operator's checkout or accept a path from the client.
_FILES = (
    "agent-log.css", "agent-log.html", "agent-log.js",
    "analytics.css", "analytics.html", "analytics.js",
    "events.html", "events.js", "icons/events.svg",
    "api.js", "artifact-page-utils.js", "background.js", "changes-action.js",
    "changes.css", "changes.html", "changes.js", "commit-selection-store.js",
    "config.css", "config.html", "config.js", "content.js", "extractor.js",
    "instruction.css", "instruction.html", "instruction.js", "issue.js",
    "popup.css", "popup.html", "popup.js", "prefix-config.js",
    "reasoning.css", "reasoning.html", "reasoning.js",
    "report.css", "report.html", "report.js", "service.html", "service.js",
    "status.js", "ui.css", "ui-feedback.js", "user-instruction-store.js",
    "users.html", "users.js", "icons/users.svg",
    "vendor/highlight.github.min.css", "vendor/highlight.min.js", "vendor/marked.min.js",
    "icons/agent-log.svg", "icons/clipboard-check.svg", "icons/compare.svg",
    "icons/copy.svg", "icons/rdv-swift.svg",
    "icons/chart.svg", "icons/check.svg", "icons/code.svg", "icons/cross.svg",
    "icons/download.svg", "icons/message.svg", "icons/pencil.svg", "icons/plug.svg",
    "icons/exclamation.svg", "icons/question.svg",
    "icons/refresh.svg", "icons/send.svg", "icons/settings.svg", "icons/timer.svg",
    *(f"icons/review-{state}-{size}.png" for state in ("default", "done", "error", "running")
      for size in (16, 32, 48, 128)),
)


class _Manifest(BaseModel):
    version: str = Field(pattern=r"^(0|[1-9][0-9]{0,4})(\.(0|[1-9][0-9]{0,4})){0,3}$")


def _read(root: Path, name: str) -> bytes:
    path = root / name
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Invalid extension file")
    return path.read_bytes()


def _manifest() -> tuple[Path, bytes, str]:
    configured = os.environ.get("REVIEW_TASKS_EXTENSION_DIR")
    directory = Path(configured) if configured else Path("extension") / "jira-local-review-extension"
    root = directory.resolve(strict=True)
    data = _read(root, "manifest.json")
    version = _Manifest.model_validate_json(data).version
    if not 0 < max(map(int, version.split("."))) <= 65535:
        raise ValueError("Invalid extension version")
    return root, data, version


def extension_version() -> str | None:
    try:
        return _manifest()[2]
    except (OSError, ValueError, RuntimeError):
        return None


def extension_archive() -> bytes:
    try:
        root, manifest, _ = _manifest()
        buffer = io.BytesIO()
        with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", manifest)
            for name in _FILES:
                archive.writestr(name, _read(root, name))
        return buffer.getvalue()
    except (OSError, ValueError, RuntimeError) as exc:
        raise ApiError(
            "extension_unavailable", "Не удалось собрать архив расширения. Обратитесь к администратору.", status=503
        ) from exc
