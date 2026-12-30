"""Read-only projection of completed review artifacts, including older runs."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from review_tasks.review_result.review_yaml import expand_review_result_inputs

from .contracts import DONE_DETAIL_STATUSES, identifies_opencode
from .opencode_usage import extract_opencode_token_usage
from .storage import JobStore, read_run_summary

_SEVERITY_KEYS = ("criticalCount", "majorCount", "minorCount")


def severity_counts(summary: dict[str, Any] | None) -> dict[str, int]:
    if not summary or not all(type(summary.get(key)) is int and summary[key] >= 0 for key in _SEVERITY_KEYS):
        return {}
    return {key: summary[key] for key in _SEVERITY_KEYS}


def read_summary(status: dict[str, Any]) -> dict[str, Any] | None:
    """Use one saved summary. An already_done attempt only contributes warnings."""
    saved = status.get("summary")
    if not isinstance(saved, dict):
        saved = {}
    warnings = status.get("warnings") if isinstance(status.get("warnings"), list) else []
    if status.get("detailStatus") == "already_done":
        return {"warnings": saved.get("warnings", warnings)}
    summary = saved or read_run_summary(status)
    return {"warnings": warnings, **summary} if summary is not None else None


def resolve_reasoning_path(status: dict[str, Any], summary: dict[str, Any] | None = None) -> str | None:
    """Use the same YAML for the status action and the reasoning endpoint."""
    path = status.get("reasoningPath")
    try:
        if path:
            return path if isinstance(path, str) and Path(path).is_file() else None
        if status.get("detailStatus") not in DONE_DETAIL_STATUSES:
            return None
        if summary is None:
            summary = read_summary(status) or {}
        path = summary.get("resultYamlPath")
        if isinstance(path, str) and Path(path).is_file():
            return path
        task_dir = status.get("taskDir")
        if not isinstance(task_dir, str) or not task_dir:
            return None
        info = Path(task_dir) / "_review_info"
        paths = expand_review_result_inputs([info]) if info.is_dir() else []
        return str(paths[0]) if paths and paths[0].is_file() else None
    except (OSError, ValueError):
        return None


def _token_usage(store: JobStore, status: dict[str, Any], summary: dict[str, Any]) -> int | None:
    for source in (status, summary):
        if source.get("tokenUsage") is not None:
            return source["tokenUsage"]
    job_id, run_dir = status.get("jobId"), status.get("runDir")
    if not job_id or not run_dir or not identifies_opencode(store.read_optional_request(job_id)):
        return None
    run = Path(run_dir)
    return extract_opencode_token_usage(run / "opencode.stdout.log", run / "opencode.stderr.log")


def project_status(store: JobStore, status: dict[str, Any]) -> dict[str, Any]:
    """Resolve missing metadata for this response without changing the saved job."""
    if status.get("detailStatus") not in DONE_DETAIL_STATUSES:
        return status
    summary = read_summary(status) or {}
    reasoning_path = resolve_reasoning_path(status, summary)
    if reasoning_path and not status.get("reasoningPath"):
        summary["resultYamlPath"] = reasoning_path
    token_usage = _token_usage(store, status, summary)
    if token_usage is not None:
        summary["tokenUsage"] = token_usage
    return {**status, "summary": summary or None, "reasoningPath": reasoning_path, "tokenUsage": token_usage}
