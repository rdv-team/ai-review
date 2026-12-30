"""Project only known review and participant fields into service events."""
from __future__ import annotations

from typing import Any

from .access import Participant
from .contracts import parse_iso
from .service_events import ServiceEvents


def _actor_event_fields(user: Participant | None) -> dict[str, str]:
    if user is None:
        return {}
    return {"actorId": user.id[:256], "actorName": user.name[:256], "actorRole": user.role}


def job_event_fields(status: dict[str, Any]) -> dict[str, str]:
    return {
        key: status[key][:256]
        for key in ("jobId", "issueKey", "projectKey", "ownerId", "ownerName")
        if isinstance(status.get(key), str)
    }


def record_review_accepted(
    events: ServiceEvents, request: dict[str, Any], status: dict[str, Any], actor: Participant | None,
) -> None:
    init = request["init"]
    mr_id = init.get("mrId")
    source = "mr" if mr_id or init.get("mrFromTasks") else "task"
    events.emit(
        "review.accepted", source=source, force=request["force"],
        **({"mrId": mr_id} if mr_id else {}), **_actor_event_fields(actor), **job_event_fields(status),
    )


def record_review_rejected(
    events: ServiceEvents, actor: Participant | None, *, code: str, http_status: int,
    job: dict[str, Any] | None = None,
) -> None:
    events.emit(
        "review.rejected", "WARN", code=code, httpStatus=http_status,
        **_actor_event_fields(actor), **job_event_fields(job or {}),
    )


def record_access_denied(
    events: ServiceEvents, actor: Participant | None, *, operation: str, code: str, http_status: int,
    job: dict[str, Any] | None = None,
) -> None:
    events.emit(
        "access.denied", "WARN", operation=operation, code=code, httpStatus=http_status,
        **_actor_event_fields(actor), **job_event_fields(job or {}),
    )


def _seconds(start: Any, end: Any) -> float | None:
    first = parse_iso(start) if isinstance(start, str) else None
    last = parse_iso(end) if isinstance(end, str) else None
    if first is None or last is None or bool(first.tzinfo) != bool(last.tzinfo):
        return None
    return max(0.0, (last - first).total_seconds())


def job_duration_fields(status: dict[str, Any], *, queued: bool = False) -> dict[str, float | None]:
    started = status.get("startedAt")
    finished = status.get("finishedAt") or status.get("updatedAt")
    execution = finished if queued else status.get("executionStartedAt")
    return {
        "queueDurationSec": _seconds(started, execution),
        "executionDurationSec": _seconds(execution, finished),
        "totalDurationSec": _seconds(started, finished),
    }


def record_result(
    events: ServiceEvents, status: dict[str, Any], previous: str,
    actor: Participant | None, reason: str | None,
) -> None:
    outcome = status["detailStatus"]
    fields: dict[str, Any] = {
        **job_event_fields(status), **_actor_event_fields(actor), "outcome": outcome,
        **job_duration_fields(status, queued=previous == "queued"),
    }
    event, level = "review.finished", "INFO"
    code = reason or (status.get("error") or {}).get("code")
    if outcome == "init_failed" and code not in {
        "init_failed", "init_result_protocol_error", "no_new_commits", "report_archive_failed",
    }:
        code = "init_failed"
    if outcome in {"cancelled", "interrupted"}:
        event, level = f"review.{outcome}", "WARN"
    elif code and code != "no_new_commits":
        level = "ERROR"
    if code or level == "WARN":
        fields["stage"] = {
            "queued": "queue", "preflight_running": "preflight", "init_running": "init",
            "init_done": "preflight", "review_starting": "review", "review_running": "review",
            "postprocess_running": "postprocess",
        }[previous]
        fields["code"] = code or outcome
    events.emit(event, level, **fields)
