"""Registry and catalog of the task-local Python review operations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, get_args

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt, TypeAdapter, create_model

from .integrations.mcp_registry import load_mcp_registry
from .reference_catalog import resolve_reference_id
from .repository_context.queries import code_search, file_find, file_read
from .repository_context.sources import select_sources
from .review_result import memory, stage1_storage as stage1, stage2_storage as stage2
from .review_result.review_yaml import validate_review_yaml_file, write_review_report
from .sgr_schema.enums import (
    ConfidenceLevel, FalsePositiveRisk, FindingSource, FocusArea, SelfCheckDecision,
    Severity, TraceStatus, VerificationStatus,
)
from .sgr_schema.stage_results import RiskCandidate
from .task_capsule.inspection import META_FILE, REQUIRED_TASK_FILES, REVIEW_INFO_DIR
from .task_capsule.metadata import RunStatus, is_mcp_enabled, read_meta_summary, set_completed
from .task_capsule.start import TaskStartOutcome, prepare_task_start


CONTRACT_VERSION = 1
MCP_REGISTRY = Path(".review-tasks/mcp/registry.json")
REPOSITORY_CONTEXT = REVIEW_INFO_DIR / "repository_context.json"
STAGE1_FILE = REVIEW_INFO_DIR / stage1.STAGE1_NAME
STAGE2_FILE = REVIEW_INFO_DIR / stage1.STAGE2_NAME
STAGE1_FILES = (STAGE1_FILE, REVIEW_INFO_DIR / stage1.LINE_MAP_NAME)
STAGE_FILES = (*STAGE1_FILES, STAGE2_FILE)
RENDER_FILES = (*STAGE_FILES, META_FILE, REVIEW_INFO_DIR / "review_source_links.json")
REFERENCE_CATALOG = REVIEW_INFO_DIR / "reference-catalog.json"


class ToolRequestError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_input") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Operation:
    identifier: str
    description: str
    handler: Callable[..., dict[str, Any]]
    arguments: type[BaseModel]
    result_fields: dict[str, Any]
    artifacts: tuple[Path, ...]
    task_lock: bool

    @property
    def name(self) -> str:
        return self.identifier.replace("-", "_")


def _expand_schema(schema: dict[str, Any]) -> dict[str, Any]:
    definitions = schema.get("$defs", {})

    def visit(value: Any) -> Any:
        if isinstance(value, dict):
            if "$ref" in value:
                ref = value["$ref"].removeprefix("#/$defs/")
                return {**visit(definitions[ref]), **visit({k: v for k, v in value.items() if k != "$ref"})}
            return {k: visit(v) for k, v in value.items() if k not in {"$defs", "title"}}
        if isinstance(value, list):
            return [visit(item) for item in value]
        return value

    return visit(schema)


def _field(kind: Any, description: str, *, default: Any = ...) -> tuple[Any, Any]:
    if default is None:
        # The field may be omitted, while explicit null still follows the declared type.
        return kind, Field(default_factory=lambda: None, description=description)
    return kind, Field(default=default, description=description)


def _optional(kind: Any, description: str) -> tuple[Any, Any]:
    return _field(kind, description, default=None)


def _suggest_values(kind: Any, description: str, *, default: Any = ...) -> tuple[Any, Any]:
    return _field(str, f"{description} Значения: {', '.join(get_args(kind))}.", default=default)


def _result(*, optional: tuple[str, ...] = (), **fields: Any) -> dict[str, Any]:
    return {
        "properties": {
            name: _expand_schema(TypeAdapter(kind).json_schema(mode="serialization"))
            for name, kind in fields.items()
        },
        "required": [name for name in fields if name not in optional],
    }


def _operation(
    identifier: str, description: str, handler: Callable[..., dict[str, Any]],
    *, result: dict[str, Any] | None = None, artifacts: tuple[Path, ...] = (),
    task_lock: bool = False, **fields: Any,
) -> Operation:
    model = create_model(
        "".join(part.title() for part in identifier.split("-")) + "Arguments",
        __config__=ConfigDict(extra="forbid", strict=True),
        **fields,
    )
    return Operation(identifier, description, handler, model, result or _result(), artifacts, task_lock)


def _check_ready(*, cwd: Path) -> dict[str, Any]:
    outcome = prepare_task_start(cwd)
    if outcome is TaskStartOutcome.READY:
        return {"ready": True}
    if outcome is TaskStartOutcome.REPEAT_REVIEW_SKIPPED:
        return {"ready": False, "reason": outcome.value}
    messages = {
        TaskStartOutcome.REVIEW_ROOT: "Это корневой каталог ревью. Откройте каталог задачи.",
        TaskStartOutcome.INCOMPLETE: "Структура каталога задачи неполная или повреждена.",
        TaskStartOutcome.NOT_PREPARED: "Каталог задачи не подготовлен для ревью.",
    }
    raise ToolRequestError(messages[outcome], code=outcome.value)


def _set_status(*, cwd: Path, run_status: RunStatus = "review_completed") -> dict[str, Any]:
    set_completed(cwd, run_status=run_status)
    return {}


def _mcp_ready(*, cwd: Path) -> dict[str, Any]:
    return {"ready": is_mcp_enabled(cwd)}


def _read_meta(*, cwd: Path) -> dict[str, Any]:
    return read_meta_summary(cwd)


def _mcp_registry_entry(*, cwd: Path, server_id: str) -> dict[str, Any]:
    registry_path = cwd / MCP_REGISTRY
    if not server_id:
        raise ToolRequestError("Укажите идентификатор MCP-сервера.")
    if not registry_path.is_file():
        raise ToolRequestError("Локальный MCP registry отсутствует.", code="registry_missing")
    entry = next((item for item in load_mcp_registry(registry_path) if item.server_id == server_id), None)
    if entry is None:
        raise ToolRequestError("MCP-сервер отсутствует в локальном реестре.", code="server_id_not_found")
    result = {
        "server_id": entry.server_id, "url": entry.url, "headers": entry.headers,
        "expectedTools": list(entry.expected_tools),
    }
    if entry.connection_id is not None:
        result["connection_id"] = entry.connection_id
    return result


def _validate_yaml(*, cwd: Path, input: str) -> dict[str, Any]:
    result = validate_review_yaml_file(cwd / input)
    return {"valid": True, **({"warnings": list(result.warnings)} if result.warnings else {})}


def _render_report(*, cwd: Path, input: str, output: str, template: str | None = None) -> dict[str, Any]:
    input_path = cwd / input
    review_info = input_path if input_path.name == REVIEW_INFO_DIR.name else input_path.parent
    report_path = cwd / output
    task_suffix = report_path.stem.removeprefix("review-report-")
    write_review_report(
        review_info, report_path, task=task_suffix,
        template=cwd / template if template is not None else None,
    )
    return {}


def _page(items: list[dict[str, Any]], offset: int, limit: int | None) -> dict[str, Any]:
    end = offset + limit if limit is not None else None
    return {"total": len(items), "offset": offset, "items": items[offset:end]}


def _read_memory(*, cwd: Path, task: str, offset: int = 0, limit: int | None = None) -> dict[str, Any]:
    return _page(memory.list_task_memory(task), offset, limit)


def _add_memory(
    *, cwd: Path, task: str, comment: str, context: dict[str, Any] | None = None,
    replace: str | None = None,
) -> dict[str, Any]:
    value = memory.MemoryInput.model_validate({"comment": comment, "context": context})
    result = memory.add_task_memory(task, value, replace_id=replace)
    return {"id": result["id"], "changed": result["changed"]}


def _delete_memory(*, cwd: Path, task: str, id: str) -> dict[str, Any]:
    result = memory.delete_task_memory(task, id)
    return {"id": result["id"], "changed": result["changed"]}


def _read_code(
    *, cwd: Path, file_path: str, start_line: int | None = None,
    end_line: int | None = None, repository: str | None = None,
) -> dict[str, Any]:
    return {"text": file_read(select_sources(cwd, repository), file_path, start_line=start_line, end_line=end_line)}


def _find_files(
    *, cwd: Path, query_name: str, case_sensitive: bool = False, repository: str | None = None,
) -> dict[str, Any]:
    return {"text": file_find(select_sources(cwd, repository), query_name, case_sensitive=case_sensitive)}


def _search_code(
    *, cwd: Path, search_text: str, file_pattern: list[str] | None = None,
    case_sensitive: bool = False, use_perl_regexp: bool = False, repository: str | None = None,
) -> dict[str, Any]:
    return {"text": code_search(
        select_sources(cwd, repository), search_text, file_patterns=file_pattern,
        case_sensitive=case_sensitive, use_perl_regexp=use_perl_regexp,
    )}


def _add_candidate(*, cwd: Path, **arguments: Any) -> dict[str, Any]:
    candidate, changed = stage1.add_candidate(cwd=cwd, **arguments)
    return {"candidate": candidate, "changed": changed}


def _list_candidates(*, cwd: Path, offset: int = 0, limit: int | None = None) -> dict[str, Any]:
    return _page(stage1.list_candidates(cwd=cwd), offset, limit)


def _remove_candidate(*, cwd: Path, candidate: str) -> dict[str, Any]:
    return {"candidate": candidate, "changed": stage1.remove_candidate(candidate, cwd=cwd)}


def _change_hint(
    *, cwd: Path, candidate: str, field: str, parameter: str, add: bool, **arguments: Any,
) -> dict[str, Any]:
    value = arguments[parameter]
    if parameter == "id":
        resolve_reference_id(value, task_root=cwd)
    elif parameter == "file":
        value = stage1._safe_relative_file(value, root="platform-database-indexes/", cwd=cwd)
    else:
        value = stage1.normalize_bsp_module(value)
    changed = stage1.change_hint(candidate=candidate, field=field, value=value, add=add, cwd=cwd)
    return {"candidate": candidate, "changed": changed}


def _upsert(
    writer: Callable[..., bool], *, cwd: Path, candidate: str, **arguments: Any,
) -> dict[str, Any]:
    return {"candidate": candidate, "changed": writer(cwd=cwd, candidate=candidate, **arguments)}


def _stage2_result(*, cwd: Path, missing_context: list[str] | None = None) -> dict[str, Any]:
    return {"changed": stage2.set_result(cwd=cwd, missing_context=missing_context)}


_CANDIDATE = _field(str, "Имя кандидата candidate-N из Stage 1.")
_START = _field(int, "Начальная строка диапазона TARGET.")
_END = _field(int, "Конечная строка диапазона TARGET.")
_OBSERVATION = _field(str, "Наблюдаемое поведение кода и его последствие.")
_TASK = _field(str, "Ключ текущей задачи из контекста ревью.")
_OFFSET = _field(NonNegativeInt, "Сколько записей пропустить с начала списка.", default=0)
_LIMIT = _optional(PositiveInt, "Максимальное число записей. По умолчанию возвращаются все оставшиеся.")
_PAGE_DESCRIPTION = "total — размер всего списка, offset — запрошенное смещение, items — записи в исходном порядке."
_REPOSITORY = _optional(str, "ID репозитория в задаче. По умолчанию используются все сохранённые источники.")
_CASE_SENSITIVE = _field(bool, "Учитывать регистр.", default=False)
_CHANGE = _result(changed=bool)
_CANDIDATE_CHANGE = _result(candidate=str, changed=bool)
_MEMORY_CHANGE = _result(id=str, changed=bool)
_TEXT = _result(text=str)


def _hint_operations() -> tuple[Operation, ...]:
    operations: list[Operation] = []
    for add, verb, action in ((True, "link", "Привязать к кандидату"), (False, "unlink", "Отвязать от кандидата")):
        for kind, field, parameter, source, label, artifacts in (
            ("dev-standard", "dev_standard_ids", "id", "стандарт разработки",
             "ID стандарта из reference-catalog.json (stdN или rdvN).", (REFERENCE_CATALOG,)),
            ("platform-index", "platform_index_files", "file", "файл индексов платформы",
             "Путь к существующему файлу относительно каталога задачи, включая platform-database-indexes/.", ()),
            ("bsp-file", "bsp_files", "module", "общий модуль БСП",
             "Имя общего модуля БСП без пути и имени метода.", ()),
        ):
            operation = _operation(
                f"stage1-{verb}-{kind}", f"{action} Stage 1 {source}. Повтор без изменений возвращает changed: false.",
                partial(_change_hint, field=field, parameter=parameter, add=add),
                result=_CANDIDATE_CHANGE, artifacts=(*STAGE1_FILES, *artifacts), task_lock=True,
                candidate=_CANDIDATE, **{parameter: _field(str, label)},
            )
            operations.append(operation)
    return tuple(operations)


_OPERATIONS = (
    _operation("check-ready", "Проверить структуру задачи и готовность к ревью. Для завершённой задачи каждый вызов "
               "записывает пропуск в историю и возвращает ready: false с reason: repeat_review_skipped.",
               _check_ready, result=_result(ready=bool, reason=str, optional=("reason",)),
               artifacts=REQUIRED_TASK_FILES, task_lock=True),
    _operation("mcp-ready", "Прочитать разрешение MCP из метаданных задачи без изменения статуса и обращения к серверам. "
               "ready: false означает явное отключение MCP.",
               _mcp_ready, result=_result(ready=bool), artifacts=(META_FILE,), task_lock=True),
    _operation("read-meta-summary", "Прочитать ключ, статус и приоритет задачи.",
               _read_meta, result=_result(task=str, status=str, priority=int | None),
               artifacts=REQUIRED_TASK_FILES, task_lock=True),
    _operation("set-status", "Установить status: completed. Каждый успешный вызов добавляет запись в историю "
               "(по умолчанию review_completed).",
               _set_status, artifacts=(META_FILE,), task_lock=True,
               run_status=_field(RunStatus, "Статус этого запуска.", default="review_completed")),
    _operation("mcp-registry-entry", "Прочитать одну запись локального реестра MCP задачи, сохраняя ссылки на переменные "
               "окружения. expectedTools перечисляет ожидаемые инструменты сервера без проверки их доступности.",
               _mcp_registry_entry, artifacts=(MCP_REGISTRY,),
               result=_result(server_id=str, url=str, headers=dict[str, str], expectedTools=list[str],
                              connection_id=str, optional=("connection_id",)),
               server_id=_field(str, "Точное значение Registry server id из выбранной reference.")),
    _operation("validate-review-yaml", "Проверить результат одной стадии, для Stage 2 также покрытие Stage 1. "
               "При успехе возвращает valid: true и предупреждения, если они есть. Файлы не изменяет.",
               _validate_yaml, artifacts=STAGE1_FILES, task_lock=True,
               result=_result(valid=bool, warnings=list[str], optional=("warnings",)),
               input=_field(str, f"Для Stage 1 — {STAGE1_FILE.as_posix()}, для Stage 2 — {STAGE2_FILE.as_posix()}.")),
    _operation("render-review-report", "Проверить обе стадии, записать {{REPORT}} и затем _review_info/review_result.yaml. "
               "Статус задачи не меняется.",
               _render_report, artifacts=RENDER_FILES, task_lock=True,
               input=_field(str, f"Каталог _review_info или файл {STAGE2_FILE.as_posix()}."),
               output=_field(str, "Имя Markdown-отчёта из описания инструмента, относительно корня задачи."),
               template=_optional(str, "Необязательный Markdown-шаблон внутри задачи.")),
    _operation("memory-read", "Прочитать правила памяти задачи из отчёта и обсуждения с ID, источником, текстом "
               "(comment) и контекстом замечания (context), если он есть. " + _PAGE_DESCRIPTION,
               _read_memory, result=_result(total=int, offset=int, items=list[memory.MemoryRecord]),
               artifacts=(META_FILE,), task_lock=True, task=_TASK, offset=_OFFSET, limit=_LIMIT),
    _operation("memory-add", "Сохранить правило из обсуждения (source: discussion) и вернуть новый ID и changed: true. "
               "Без replace каждый вызов создаёт отдельную запись, даже при совпадении текста. "
               "Замена не меняет карточку отчёта и её решение.",
               _add_memory, result=_MEMORY_CHANGE, artifacts=(META_FILE,), task_lock=True, task=_TASK,
               comment=_field(str, "Непустой текст правила с условиями применения и пояснениями."),
               context=_optional(memory.FindingContext | None, "Снимок исходного замечания при адресном обсуждении."),
               replace=_optional(str, "ID правила из report или discussion для замены целиком за одно сохранение "
                                 "без истории. Неизвестный ID вызывает ошибку.")),
    _operation("memory-delete", "Удалить только указанное правило из report или discussion, сохранив карточку "
               "отчёта и её решение. Если записи уже нет, вернуть changed: false без ошибки.",
               _delete_memory, result=_MEMORY_CHANGE, artifacts=(META_FILE,), task_lock=True, task=_TASK,
               id=_field(str, "ID удаляемого правила.")),
    _operation("code-search", "Найти текст в сохранённых ревизиях TARGET. В text — совпавшие строки с номерами "
               "по файлам или No matches found. До 100 строк суммарно с предупреждением при усечении. "
               "Общий таймаут Git 10 секунд. Чтобы избежать таймаута на крупных конфигурациях, "
               'для поиска только в BSL задай file_pattern: ["*.bsl"]. Связанные идентификаторы '
               'с общей областью поиска можно найти за один вызов с search_text: "Метод1|Метод2" и use_perl_regexp: true.',
               _search_code, artifacts=(REPOSITORY_CONTEXT,), result=_TEXT, repository=_REPOSITORY,
               search_text=_field(str, "Непустой текст поиска. По умолчанию поиск буквальный."),
               file_pattern=_optional(list[str], "Массив Git pathspec с исключениями в исходном порядке, "
                                      "без компонента '..'. По умолчанию поиск по всем файлам выбранных репозиториев."),
               case_sensitive=_CASE_SENSITIVE,
               use_perl_regexp=_field(bool, "Искать по регулярному выражению PCRE в Git.", default=False)),
    _operation("file-find", "Найти файлы в сохранённых ревизиях TARGET. Имена без точки пропускаются, кроме "
               "Makefile, Dockerfile, LICENSE, Vagrantfile и Containerfile. В text — до 100 относительных путей "
               "суммарно без предупреждения об усечении или // The file was not found. Общий таймаут Git 10 секунд.",
               _find_files, artifacts=(REPOSITORY_CONTEXT,), result=_TEXT, repository=_REPOSITORY,
               query_name=_field(str, "Буквальная подстрока. Поиск по имени файла, затем по относительному пути, "
                                 "только если имён не найдено ни в одном выбранном репозитории."),
               case_sensitive=_CASE_SENSITIVE),
    _operation("file-read", "Прочитать участок файла в сохранённой ревизии TARGET. Без repository путь должен "
               "встречаться ровно в одном источнике. В text — нумерованные строки, общее число строк файла, "
               "фактический LINE_RANGE и признак усечения запрошенного диапазона IS_TRUNCATED. "
               "До 500 строк, общий таймаут Git 30 секунд.",
               _read_code, artifacts=(REPOSITORY_CONTEXT,), result=_TEXT, repository=_REPOSITORY,
               file_path=_field(str, "Путь относительно корня репозитория без компонента '..'."),
               start_line=_optional(int, "Начало включительно. По умолчанию и при значении ≤ 0 — строка 1."),
               end_line=_optional(int, "Конец включительно. По умолчанию и при значении ≤ 0 — конец файла.")),
    _operation("stage1-add-candidate", "Проверить файл и границы TARGET, записать кандидата Stage 1 и вернуть его имя в candidate. "
               "При совпадении всех полей после нормализации вернуть прежнее имя и changed: false.",
               _add_candidate, artifacts=STAGE1_FILES, task_lock=True, result=_CANDIDATE_CHANGE,
               area=_suggest_values(FocusArea, "Фокус-область."),
               file=_field(str, "Идентификатор файла в карте строк TARGET."),
               start_line=_START, end_line=_END,
               observation=_field(str, "Наблюдаемый факт и направление проверки без вердикта.")),
    _operation("stage1-remove-candidate", "До создания результата Stage 2 удалить кандидата со всеми его привязками "
               "без перенумерации остальных. Если кандидат уже отсутствует, вернуть changed: false.",
               _remove_candidate, artifacts=STAGE_FILES, task_lock=True, result=_CANDIDATE_CHANGE, candidate=_CANDIDATE),
    _operation("stage1-list-candidates", "Прочитать кандидатов Stage 1 со всеми подсказками. "
               "Для записи решений используй имена из items[].name. " + _PAGE_DESCRIPTION,
               _list_candidates, artifacts=STAGE1_FILES, task_lock=True,
               result=_result(total=int, offset=int, items=list[RiskCandidate]), offset=_OFFSET, limit=_LIMIT),
    *_hint_operations(),
    _operation("stage2-upsert-finding", "Создать находку по имени кандидата Stage 1 или полностью заменить её "
               "базовые поля и рекомендацию. area и file копируются из Stage 1. По умолчанию verification "
               "и traces сохраняются. Повтор без изменений возвращает changed: false.",
               partial(_upsert, stage2.upsert_finding), result=_CANDIDATE_CHANGE,
               artifacts=(STAGE1_FILE, STAGE2_FILE), task_lock=True, candidate=_CANDIDATE, start_line=_START, end_line=_END,
               observation=_OBSERVATION,
               source=_suggest_values(FindingSource, "Основной источник вывода."),
               confidence=_suggest_values(ConfidenceLevel, "Уверенность после контр-проверки."),
               false_positive_risk=_suggest_values(FalsePositiveRisk, "Риск ложного срабатывания."),
               decision=_suggest_values(SelfCheckDecision, "Решение по находке."),
               alternative_interpretation=_optional(str, "Сильнейшее правдоподобное безопасное объяснение."),
               drop_reason=_optional(str, "Причина отклонения. Обязательна при drop, запрещена при keep."),
               severity=_suggest_values(Severity, "Влияние дефекта. Обязательно при keep, запрещено при drop.", default=None),
               suggestion_text=_optional(str, "Текст исправления. Обязателен при keep, запрещён при drop."),
               suggestion_code=_optional(str, "Один фрагмент BSL без Markdown в дополнение к suggestion_text только при keep. "
                                         "Блок кода оформляется автоматически."),
               reset_details=_field(bool, "Удалить все каналы и трассы находки и вернуть verification в начальное "
                                    "состояние, даже если базовые поля не изменились.", default=False),
               question_to_author=_optional(str, "Непустой вопрос автору при keep или drop. "
                                            "Пропуск поля удаляет прежний вопрос.")),
    _operation("stage2-upsert-verification-channel", "Добавить канал существующей находки или заменить его при точном "
               "совпадении capability. По всем каналам пересчитываются needed и verification_summary. "
               "Повтор без изменений возвращает changed: false.",
               partial(_upsert, stage2.upsert_verification_channel), result=_CANDIDATE_CHANGE,
               artifacts=(STAGE2_FILE,), task_lock=True, candidate=_CANDIDATE,
               capability=_field(str, "Стабильный непустой ключ канала в пределах находки. Для независимых проверок "
                                      "используй разные ключи, даже если источник один и тот же."),
               hypothesis=_field(str, "Утверждение, которое проверялось."),
               status=_suggest_values(VerificationStatus, "Итог проверки."),
               result_note=_field(str, "Установленный факт или причина недоступности.")),
    _operation("stage2-upsert-trace", "Добавить трассу существующей находки или заменить её при точном совпадении "
               "established_at и obligation. Повтор без изменений возвращает changed: false.",
               partial(_upsert, stage2.upsert_trace), result=_CANDIDATE_CHANGE,
               artifacts=(STAGE2_FILE,), task_lock=True, candidate=_CANDIDATE,
               established_at=_field(int, "Номер видимой строки TARGET, где возникло обязательство."),
               obligation=_field(str, "Непустое описание требуемого действия или результата."),
               status=_suggest_values(TraceStatus, "Исход трассы."),
               satisfied_at=_optional(int, "Номер видимой строки TARGET, связанной с исходом трассы. "
                                      "При satisfied обязательна строка выполнения. Пропуск поля очищает прежнее значение.")),
    _operation("stage2-set-result", "Заменить весь список missing_context Stage 2, сохраняя находки и вопросы. "
               "Пропуск параметра очищает список. Повтор без изменений возвращает changed: false.",
               _stage2_result, result=_CHANGE, artifacts=(STAGE2_FILE,), task_lock=True,
               missing_context=_field(list[str], "Недостающие материалы и ограничения проверки в порядке отчёта.", default=[])),
)


OPERATIONS = {operation.identifier: operation for operation in _OPERATIONS}
if len(OPERATIONS) != len(_OPERATIONS) or len({operation.name for operation in _OPERATIONS}) != len(_OPERATIONS):
    raise RuntimeError("Идентификаторы и локальные имена инструментов ревью должны быть уникальными.")


def build_catalog(task: str, report: str) -> dict[str, Any]:
    return {
        "contractVersion": CONTRACT_VERSION,
        "context": {"task": task, "report": report},
        "tools": [
            {
                "operation": operation.identifier,
                "name": operation.name,
                "description": operation.description.replace("{{REPORT}}", report),
                "inputSchema": _expand_schema(operation.arguments.model_json_schema()),
                "resultFields": operation.result_fields,
            }
            for operation in OPERATIONS.values()
        ],
    }
