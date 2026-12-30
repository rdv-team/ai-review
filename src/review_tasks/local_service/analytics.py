"""Daily history of successful review attempts."""
from __future__ import annotations

import re
import threading
from datetime import date, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, field_validator

from ..infrastructure.jsonl import (
    FileSignature, append_line, check_directory, open_checked, validated_prefix, verified_length,
)
from .contracts import ISSUE_KEY_RE, parse_iso
from .job_events import job_duration_fields, job_event_fields
from .opencode_usage import UsageSummary

_INVALID = (KeyError, OSError, ValueError, TypeError, RecursionError, OverflowError)


def _jira_origin(url: str | None, issue_key: str | None = None) -> str | None:
    if not isinstance(url, str) or re.search(r"[\x00-\x20\\\x7f]", url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            return None
        if issue_key is not None and (
            not parts.path.isascii() or parts.path.removesuffix("/").upper() != f"/BROWSE/{issue_key}"
        ):
            return None
        if not re.fullmatch(r"(?:[\w.-]+|\[[\da-fA-F:.]+\])(?::[0-9]+)?", parts.netloc):
            return None
        origin = f"https://{parts.netloc}"
        if parts.port == 0 or len(origin) > 256 or not parts.hostname.strip("."):
            return None
        return origin
    except ValueError:
        return None


class _Run(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_max_length=256)

    schemaVersion: int = Field(ge=1, le=1)
    jobId: str = Field(pattern=r"^[a-zA-Z0-9_.-]+$")
    startedAt: str = Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z$")
    executionDurationSec: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    ownerId: str | None
    ownerName: str | None
    projectKey: str
    issueKey: str = Field(pattern=ISSUE_KEY_RE.pattern)
    jiraOrigin: str | None
    model: str | None
    criticalCount: NonNegativeInt
    majorCount: NonNegativeInt
    minorCount: NonNegativeInt
    tokenUsage: NonNegativeInt | None
    opencodeCost: float | None = Field(ge=0, allow_inf_nan=False)
    partial: bool

    @field_validator("startedAt")
    @classmethod
    def validate_time(cls, value: str) -> str:
        if parse_iso(value) is None:
            raise ValueError("Invalid run timestamp")
        return value

    @field_validator("jiraOrigin")
    @classmethod
    def validate_origin(cls, value: str | None) -> str | None:
        if value is not None and _jira_origin(value) != value:
            raise ValueError("Invalid Jira origin")
        return value


def _daily_prefix(data: bytes, day: str, runs: list[dict[str, Any]] | None = None) -> bytes:
    def validate(record: dict[str, Any]) -> None:
        run = _Run.model_validate(record)
        if run.startedAt[:10] != day:
            raise ValueError("Unexpected review date")
        if runs is not None:
            runs.append(run.model_dump(exclude={"schemaVersion"}))

    return validated_prefix(data, validate)


class ReviewAnalytics:
    def __init__(self, root: Path) -> None:
        self.directory = root / "analytics"
        self._lock = threading.Lock()
        self._verified: FileSignature | None = None

    def record(self, status: dict[str, Any], usage: UsageSummary, jira_url: str | None) -> None:
        try:
            timestamp = status.get("startedAt")
            started = parse_iso(timestamp) if isinstance(timestamp, str) else None
            if started is None or started.tzinfo is None:
                return
            utc = started.astimezone(timezone.utc)
            summary = status["summary"]
            fields = {"ownerId": None, "ownerName": None, **job_event_fields(status)}
            run = _Run(
                schemaVersion=1, startedAt=utc.isoformat().replace("+00:00", "Z"),
                executionDurationSec=job_duration_fields(status)["executionDurationSec"],
                **fields,
                jiraOrigin=_jira_origin(jira_url, fields["issueKey"]),
                criticalCount=summary["criticalCount"], majorCount=summary["majorCount"],
                minorCount=summary["minorCount"], model=usage["model"], tokenUsage=usage["total"],
                opencodeCost=usage["opencodeCost"], partial=usage["partial"],
            )
            line = (run.model_dump_json() + "\n").encode("utf-8")
            path = self.directory / f"{utc.date()}.jsonl"
            with self._lock:
                previous, self._verified = self._verified, None
                self.directory.mkdir(parents=True, exist_ok=True)
                with open_checked(path, write=True) as stream:
                    length = verified_length(stream, previous, lambda: _daily_prefix(stream.read(), path.stem))
                    verified = append_line(stream, length, line)
                self._verified = verified
        except _INVALID:
            # A failed append must never affect the already committed review.
            return

    def _daily_files(self) -> Iterator[Path]:
        try:
            check_directory(self.directory)
        except FileNotFoundError:
            return
        for path in sorted(self.directory.iterdir()):
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.jsonl", path.name):
                continue
            try:
                date.fromisoformat(path.stem)
            except ValueError:
                continue
            yield path

    def snapshot(self) -> list[dict[str, Any]] | None:
        runs: list[dict[str, Any]] = []
        with self._lock:
            try:
                for path in self._daily_files():
                    with open_checked(path) as stream:
                        _daily_prefix(stream.read(), path.stem, runs)
                return runs
            except _INVALID:
                return None
