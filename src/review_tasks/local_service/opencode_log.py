"""Incremental readable companion to the untouched OpenCode JSONL streams."""
from __future__ import annotations

import json
from codecs import BOM_UTF8
from pathlib import Path

from ..integrations.opencode import format_log_event, session_model
from .opencode_usage import SessionModel

READABLE_LOG_FILENAME = "opencode.agent.log"


class OpenCodeReadableLog:
    def __init__(self, stdout: Path, stderr: Path, output: Path, *, executable: str | None = None) -> None:
        self.stdout = stdout
        self.stderr = stderr
        self.output = output
        self._offsets = [0, 0]
        self._pending = [b"", b""]
        self._initialized = False
        self._executable = executable
        self.session_model: SessionModel | None = None

    def update(self, final: bool = False) -> None:
        """Append newly completed records; I/O failures never fail a review."""
        try:
            if not self._initialized:
                self.output.parent.mkdir(parents=True, exist_ok=True)
                self.output.write_bytes(b"")
                self._initialized = True
            offsets = self._offsets.copy()
            pending = self._pending.copy()
            rendered = []
            for index, source in enumerate((self.stdout, self.stderr)):
                try:
                    with source.open("rb") as stream:
                        stream.seek(offsets[index])
                        chunk = stream.read()
                        offsets[index] = stream.tell()
                except FileNotFoundError:
                    chunk = b""
                data = pending[index] + chunk
                if len(data) == offsets[index]:  # At byte zero, even if a BOM spans two polls.
                    data = data.removeprefix(BOM_UTF8)
                lines = data.split(b"\n")
                pending[index] = lines.pop()
                if final and pending[index]:
                    lines.append(pending[index])
                    pending[index] = b""
                for line in lines:
                    block = self._line(line, is_stderr=index == 1)
                    if block:
                        rendered.append(block)
            if rendered:
                data = ("\n\n".join(rendered) + "\n\n").replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
                with self.output.open("r+b") as output:
                    output.seek(0, 2)
                    previous_size = output.tell()
                    try:
                        output.write(data)
                        output.flush()
                    except OSError:
                        output.truncate(previous_size)
                        raise
            self._offsets = offsets
            self._pending = pending
        except OSError:
            # Retain offsets and buffers, so the next poll retries this batch.
            return

    def _line(self, raw: bytes, *, is_stderr: bool) -> str:
        if not raw.strip():
            return ""
        try:
            text = raw.decode("utf-8").rstrip("\r")
        except UnicodeDecodeError:
            return "[Неполная или повреждённая строка UTF-8.]"
        try:
            event = json.loads(text)
        except (ValueError, RecursionError):
            if is_stderr and not text.lstrip().startswith(("{", "[")):
                return f"Ошибка: {text}"
            return "[Неполная или повреждённая строка JSONL.]"
        if not isinstance(event, dict):
            return "[Некорректная строка JSONL.]"
        block = format_log_event(event)
        if not block and is_stderr:
            block = "Ошибка:\n" + json.dumps(event, ensure_ascii=False, indent=2)
        session_id = event.get("sessionID")
        if self.session_model is None and self._executable and isinstance(session_id, str) and session_id:
            model = session_model(self._executable, session_id)
            self.session_model = SessionModel(session_id, model)
            block = f"Фактическая модель: {model}\n\n{block}"
        return block
