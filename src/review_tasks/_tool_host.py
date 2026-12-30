"""Handle one task-local review tool request over UTF-8 stdin and stdout."""

from __future__ import annotations

import json
import sys
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .infrastructure.git import ToolError
from .infrastructure.locks import ResourceBusyError, task_lock
from .integrations.mcp_registry import IdeAdapterError
from .review_result.memory import MemoryOperationError
from .review_result.operation_errors import CandidateLineRangeError, ReviewResultCorrupted
from .review_result.stage1_storage import normalize_candidate_file
from .review_tools import CONTRACT_VERSION, OPERATIONS, STAGE1_FILE, STAGE2_FILE, ToolRequestError
from .task_capsule.inspection import REVIEW_INFO_DIR
from .task_capsule.metadata import (
    InvalidPromptLayoutError, MetadataNotUtf8Error, MetadataReadError, MetadataWriteError,
    TaskMetadataError, read_task_key,
)
from .task_capsule.naming import report_filename


def _operation_name(request: object) -> str | None:
    if isinstance(request, dict) and isinstance(request.get("operation"), str):
        return request["operation"]
    return None


def _path_in_task(cwd: Path, value: str | Path) -> Path:
    try:
        path = (cwd / value).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolRequestError(f"Недопустимый путь задачи: {value}.") from exc
    if not path.is_relative_to(cwd):
        raise ToolRequestError(f"Путь находится за пределами текущей задачи: {value}.")
    return path


def _restricted_path(cwd: Path, value: str, *allowed: Path) -> Path:
    requested = _path_in_task(cwd, value)
    for relative in allowed:
        expected = cwd / relative
        # A link must not alias another managed artifact even inside the task.
        if requested == expected:
            return expected
    raise ToolRequestError(f"Укажите штатный путь задачи: {', '.join(path.as_posix() for path in allowed)}.")


def _check_boundaries(cwd: Path, operation: str, arguments: dict[str, Any]) -> None:
    if "task" in arguments:
        expected_task = read_task_key(cwd)
        if expected_task is None or arguments["task"].strip() != expected_task:
            raise ToolRequestError("Укажите ключ текущей задачи из _review_info/meta.txt.")
        arguments["task"] = expected_task
    if operation == "validate-review-yaml":
        arguments["input"] = str(_restricted_path(cwd, arguments["input"], STAGE1_FILE, STAGE2_FILE))
    elif operation == "render-review-report":
        arguments["input"] = str(_restricted_path(cwd, arguments["input"], REVIEW_INFO_DIR, STAGE2_FILE))
        task = read_task_key(cwd)
        if task is None:
            raise ToolRequestError("Отсутствует ключ задачи в _review_info/meta.txt.")
        arguments["output"] = str(_restricted_path(cwd, arguments["output"], Path(report_filename(task))))
        if "template" in arguments:
            arguments["template"] = str(_path_in_task(cwd, arguments["template"]))
        _require_managed_path(cwd, REVIEW_INFO_DIR / "review_result.yaml")
    elif operation in {"stage1-link-platform-index", "stage1-unlink-platform-index"}:
        _path_in_task(cwd, normalize_candidate_file(arguments["file"]))
    elif operation in {"stage1-link-dev-standard", "stage1-unlink-dev-standard"}:
        _path_in_task(cwd, "dev-standarts")


def _require_managed_path(cwd: Path, artifact: Path) -> None:
    if _path_in_task(cwd, artifact) != cwd / artifact:
        raise ToolRequestError(f"Артефакт должен иметь штатный путь задачи: {artifact.as_posix()}.")


def execute_request(request: object, *, cwd: Path) -> dict[str, Any]:
    if not isinstance(request, dict) or set(request) != {"contractVersion", "operation", "arguments"}:
        raise ToolRequestError("Запрос должен содержать contractVersion, operation и arguments.")
    version = request["contractVersion"]
    if type(version) is not int:
        raise ToolRequestError("contractVersion должен быть целым числом.")
    if version != CONTRACT_VERSION:
        raise ToolRequestError(
            "Версия контракта инструментов несовместима. Обновите ресурсы задачи штатным init.",
            code="incompatible_contract",
        )
    name = _operation_name(request)
    if name not in OPERATIONS:
        raise ToolRequestError("Неизвестная операция инструментов ревью.")
    operation = OPERATIONS[name]
    if not isinstance(request["arguments"], dict):
        raise ToolRequestError("arguments должен быть JSON-объектом.")
    arguments = operation.arguments.model_validate(request["arguments"]).model_dump(exclude_unset=True)
    cwd = cwd.resolve()
    lock = task_lock(cwd) if operation.task_lock and (cwd / REVIEW_INFO_DIR).is_dir() else nullcontext()
    with lock:
        for artifact in operation.artifacts:
            _require_managed_path(cwd, artifact)
        _check_boundaries(cwd, operation.identifier, arguments)
        result = operation.handler(cwd=cwd, **arguments)
    return {"ok": True, "operation": operation.identifier, **result}


def _error_fields(exc: Exception) -> dict[str, Any]:
    message = str(exc)
    code = "operation_failed"
    if isinstance(exc, ToolRequestError):
        code = exc.code
    elif isinstance(exc, ValidationError):
        code = "invalid_input"
        message = "Аргументы операции не соответствуют входной схеме."
        return {"code": code, "message": message, "details": [
            {"field": ".".join(map(str, issue["loc"])), "type": issue["type"]}
            for issue in exc.errors(include_url=False, include_context=False, include_input=False)
        ]}
    elif isinstance(exc, CandidateLineRangeError):
        return {"code": "line_range_out_of_bounds", "message": message, "details": exc.details}
    elif isinstance(exc, ReviewResultCorrupted):
        code = "review_result_corrupted"
    elif isinstance(exc, ResourceBusyError):
        code = "resource_busy"
    elif isinstance(exc, IdeAdapterError):
        code = "registry_invalid"
    elif isinstance(exc, TaskMetadataError):
        messages = {
            MetadataNotUtf8Error: "_review_info/meta.txt не является корректным UTF-8.",
            MetadataReadError: "Не удалось прочитать _review_info/meta.txt.",
            MetadataWriteError: "Не удалось записать _review_info/meta.txt.",
            InvalidPromptLayoutError: "Структура каталога задачи неполная или повреждена.",
        }
        message = messages.get(type(exc), "Ошибка метаданных задачи.")
    return {"code": code, "message": message or "Не удалось выполнить операцию."}


def _parse_request(data: bytes) -> object:
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise ToolRequestError("Ожидается один корректный JSON-объект в UTF-8.") from exc


def run_request(data: bytes, *, cwd: Path) -> tuple[int, dict[str, Any]]:
    request: object = None
    try:
        request = _parse_request(data)
        return 0, execute_request(request, cwd=cwd)
    except (ValueError, OSError, IdeAdapterError, MemoryOperationError, TaskMetadataError, ToolError) as exc:
        return 1, {"ok": False, "operation": _operation_name(request), "error": _error_fields(exc)}


def main() -> int:
    with redirect_stdout(sys.stderr):
        code, result = run_request(sys.stdin.buffer.read(), cwd=Path.cwd())
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n"
    sys.stdout.buffer.write(encoded.encode("utf-8"))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
