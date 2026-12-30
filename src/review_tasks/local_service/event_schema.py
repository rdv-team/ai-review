"""Version 1 of the JSONL records written and read by the review service."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, TypeAdapter, field_validator

Number = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Code = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]+$")]


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_max_length=256)

    schemaVersion: Annotated[int, Field(ge=1, le=1)]
    timestamp: Annotated[str, Field(pattern=r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")]
    level: Literal["INFO", "WARN", "ERROR"]

    @field_validator("timestamp")
    @classmethod
    def validate_time(cls, value: str) -> str:
        datetime.fromisoformat(value)
        return value


class _Started(_Event):
    event: Literal["service.started"]
    version: str
    mode: Literal["local", "remote"]
    maxConcurrentReviews: NonNegativeInt


class _Stopped(_Event):
    event: Literal["service.stopped"]
    interrupted: NonNegativeInt


class _Job(_Event):
    jobId: Code
    issueKey: str
    projectKey: str
    ownerId: str | None = None
    ownerName: str | None = None


class _Recovery(_Job):
    event: Literal["service.recovery"]
    decision: Literal["requeued", "reattached", "interrupted"]


class _Actor(BaseModel):
    actorId: str | None = None
    actorName: str | None = None
    actorRole: Literal["superuser", "admin", "reviewer", "viewer"] | None = None


class _Accepted(_Actor, _Job):
    event: Literal["review.accepted"]
    source: Literal["task", "mr"]
    force: bool
    mrId: NonNegativeInt | None = None


class _Refusal(_Actor, _Event):
    code: Code
    httpStatus: Annotated[int, Field(ge=400, le=599)]
    jobId: Code | None = None
    issueKey: str | None = None
    projectKey: str | None = None
    ownerId: str | None = None
    ownerName: str | None = None


class _Denied(_Refusal):
    event: Literal["access.denied"]
    operation: Literal["review.start", "review.cancel", "events.read"]


class _Rejected(_Refusal):
    event: Literal["review.rejected"]


class _Execution(_Job):
    event: Literal["review.started"]


class _Result(_Actor, _Job):
    event: Literal["review.finished", "review.interrupted", "review.cancelled"]
    outcome: Code
    stage: Code | None = None
    code: Code | None = None
    queueDurationSec: Number | None
    executionDurationSec: Number | None
    totalDurationSec: Number | None


class _Usage(_Job):
    event: Literal["review.usage"]
    model: str | None
    steps: NonNegativeInt | None
    input: NonNegativeInt | None
    output: NonNegativeInt | None
    reasoning: NonNegativeInt | None
    cacheRead: NonNegativeInt | None
    cacheWrite: NonNegativeInt | None
    total: NonNegativeInt | None
    opencodeCost: Number | None
    partial: bool = False


_RECORD = TypeAdapter(Annotated[
    _Started | _Stopped | _Recovery | _Accepted | _Denied | _Rejected | _Execution | _Result | _Usage,
    Field(discriminator="event"),
])


def validate_event(record: dict[str, Any]) -> None:
    _RECORD.validate_python(record)


def encode_event(event: str, level: str, fields: dict[str, Any]) -> bytes:
    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    record = dict(schemaVersion=1, timestamp=timestamp, level=level, event=event, **fields)
    _RECORD.validate_python(record)
    text = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return (text + "\n").encode("utf-8")
