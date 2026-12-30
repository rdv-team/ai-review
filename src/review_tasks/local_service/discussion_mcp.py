"""Stateless, read-only MCP tools for an addressed review discussion."""
from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model

from review_tasks.infrastructure.git import GitTimeoutError, ToolError
from review_tasks.infrastructure.locks import ResourceBusyError, task_lock
from review_tasks.repository_context.sources import QueryError
from review_tasks.review_result import MemoryOperationError, ReportStateError, read_task_memory
from review_tasks.review_tools import OPERATIONS, REPOSITORY_CONTEXT

from .access import Participant
from .contracts import ApiError, package_version
from .service import LocalReviewService


class _Address(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    jobId: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    reportId: str = Field(min_length=1)
    findingId: str = Field(min_length=1)


class _Context(_Address):
    skillVersion: str = ""


_CODE = {OPERATIONS[key].name: OPERATIONS[key] for key in ("code-search", "file-find", "file-read")}
_TOOLS = {
    "discussion_context": (_Context, "Получить замечание и версию review-discuss. Передай имеющуюся skillVersion."),
    "report_read": (_Address, "Прочитать текущий отчёт в Markdown."),
    "memory_read": (_Address, "Прочитать правила памяти задачи."),
    **{name: (create_model(name, __base__=(_Address, op.arguments)), op.description) for name, op in _CODE.items()},
}


def _read(service: LocalReviewService, user: Participant, name: str, args: _Address) -> dict[str, Any]:
    status = service.store.read_status(args.jobId)
    if not status or status.get("jobId") != args.jobId:
        raise ApiError("not_found", "Задание не найдено.", status=404)
    user.require_job(status)
    directory, task = service._report_state_context(status)
    report_path = status.get("reportPath")
    if not isinstance(report_path, str) or not directory.is_dir():
        raise ReportStateError(409, "discussion_unavailable", "Отчёт недоступен.")
    with nullcontext() if name in _CODE else task_lock(directory):
        report = Path(report_path).resolve()
        if report.parent != directory:
            raise ReportStateError(409, "discussion_unavailable", "Отчёт недоступен.")
        finding = service.report_feature.discussion_snapshot(
            directory, task, report, args.reportId, args.findingId)
        if isinstance(args, _Context):
            skill = (Path(__file__).parents[1] / "runtime/task/skills/review-discuss/SKILL.md").read_text(encoding="utf-8")
            version = yaml.safe_load(skill.partition("\n---")[0])["metadata"]["version"]
            result = {"task": task, "finding": finding, "skillVersion": version}
            if version != args.skillVersion:
                result["skill"] = skill
            return result
        if name == "report_read":
            return {"text": report.read_text(encoding="utf-8")}
        if name == "memory_read":
            return {"text": read_task_memory(task, service.report_feature.memory_root)}
        if (directory / REPOSITORY_CONTEXT).resolve() != directory / REPOSITORY_CONTEXT:
            raise ToolError("Недоступен контекст репозитория.")
        values = args.model_dump(exclude=set(_Address.model_fields), exclude_unset=True)
        return _CODE[name].handler(cwd=directory, **values)


def _tool_error(message: str) -> dict[str, Any]:
    return {"isError": True, "content": [{"type": "text", "text": message}]}


def handle_mcp(service: LocalReviewService, user: Participant, request: Any) -> tuple[int, dict]:
    """Streamable HTTP with JSON responses and no server-initiated stream."""
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
        return 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Некорректный запрос."}}
    if "id" not in request:
        return 202, {}
    envelope = {"jsonrpc": "2.0", "id": request["id"]}
    method = request["method"]
    params = request.get("params", {})
    if not isinstance(params, dict):
        return 200, {**envelope, "error": {"code": -32602, "message": "Некорректные параметры."}}
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in ("2025-03-26", "2025-06-18") else "2025-11-25",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "rdv-air", "version": package_version()},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [
            {"name": name, "description": description, "inputSchema": schema.model_json_schema(),
             "annotations": {"readOnlyHint": True}}
            for name, (schema, description) in _TOOLS.items()
        ]}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in _TOOLS:
            return 200, {**envelope, "error": {"code": -32602, "message": "Неизвестный инструмент."}}
        try:
            args = _TOOLS[name][0].model_validate(params.get("arguments"))
            data = _read(service, user, name, args)
            body = data.get("text") or json.dumps(data, ensure_ascii=False)
            result = {"content": [{"type": "text", "text": body}], "structuredContent": data}
        except ApiError:
            raise
        except ValidationError:
            return 200, {**envelope, "error": {"code": -32602, "message": "Проверьте аргументы инструмента."}}
        except QueryError as exc:
            result = _tool_error(exc.public_message)
        except GitTimeoutError:
            result = _tool_error("Превышено время поиска кода (10 с). Сузьте file_pattern или выберите repository."
                                 if name == "code_search" else "Превышено время ожидания Git-команды. Уточните repository.")
        except ResourceBusyError:
            result = _tool_error("Задача занята другим запросом. Повторите вызов после завершения предыдущего.")
        except ReportStateError as exc:
            result = _tool_error(str(exc) if exc.code in ("report_changed", "invalid_discussion")
                                 else "Отчёт недоступен. Проверьте запрос и обновите отчёт.")
        except (MemoryOperationError, ToolError, OSError, ValueError, yaml.YAMLError):
            result = _tool_error("Не удалось прочитать материалы задачи.")
    else:
        return 200, {**envelope, "error": {"code": -32601, "message": "Метод не поддерживается."}}
    return 200, {**envelope, "result": result}
