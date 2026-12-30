"""Saved decisions and comments on published report cards."""
from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from review_tasks.infrastructure.json_files import read_json_object
from .report_view import ReportSnapshot


class ReportStateError(Exception):
    def __init__(self, status: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status, self.code, self.extra = status, code, extra

    def response(self) -> dict[str, Any]:
        return {"ok": False, "error": {"code": self.code, "message": str(self)}, **self.extra}


class ReportStateMutation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reportId: str = Field(min_length=1)
    findingId: str = Field(min_length=1)
    decision: Literal["accepted", "rejected"] | None
    comment: str
    expectedRevision: int = Field(ge=0)
    submitToMemory: bool = False


class ReportStateEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    decision: Literal["accepted", "rejected"] | None
    comment: str
    revision: int = Field(ge=0)
    updatedAt: str | None
    memoryId: str | None = None


class ReportState(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schemaVersion: Literal[1]
    reportId: str
    reportVersion: str
    findings: dict[str, ReportStateEntry]


def empty_entry() -> dict[str, Any]:
    return {"decision": None, "comment": "", "revision": 0, "updatedAt": None, "memoryId": None}


def report_state_path(task_dir: Path) -> Path:
    return task_dir / "_review_info" / "report-state.json"


def read_existing_report_state(task_dir: Path, snapshot: ReportSnapshot, *,
                               allow_changed: bool = False) -> dict[str, Any] | None:
    """Validate saved state without reading or changing independent task memory."""
    try:
        raw = read_json_object(report_state_path(task_dir))
        if type(raw.get("schemaVersion")) is not int:
            raise ValueError("Неверная версия состояния отчёта.")
        state = ReportState.model_validate(raw).model_dump()
        if str(uuid.UUID(state["reportId"])) != state["reportId"]:
            raise ValueError("Invalid reportId")
        if not re.fullmatch(r"[0-9a-f]{64}", state["reportVersion"]):
            raise ValueError("Invalid reportVersion")
        for entry in state["findings"].values():
            if entry["memoryId"] is not None and str(uuid.UUID(entry["memoryId"])) != entry["memoryId"]:
                raise ValueError("Invalid memoryId")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise ReportStateError(500, "report_state_read_failed", f"Не удалось прочитать состояние отчёта: {exc}") from exc
    if state["reportVersion"] == snapshot.version:
        valid_ids = {item["id"] for item in snapshot.view["published"]}
        if not set(state["findings"]).issubset(valid_ids):
            raise ReportStateError(500, "report_state_read_failed", "Состояние содержит неизвестные замечания.")
        return state
    if not allow_changed:
        raise ReportStateError(409, "report_state_unavailable", "Версия состояния не соответствует отчёту.")
    return None
