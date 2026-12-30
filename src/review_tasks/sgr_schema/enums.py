"""Закрытые перечисления значений SGR YAML-ответа и каталог областей ревью.

Этот модуль — единый источник истины для всех ``Literal``-типов и
описаний фокус-областей. После завершения миграции (Phase 2) python-кортежи
с теми же значениями НЕ должны существовать в ``review_yaml.py`` или
других местах вне ``sgr_schema/``.
"""

from __future__ import annotations

from typing import Literal, NamedTuple

ConfidenceLevel = Literal["high", "medium", "low"]
ChangeType = Literal[
    "feature",
    "bugfix",
    "refactor",
    "performance",
    "integration",
    "security_fix",
    "data_model",
    "unclear",
]
FindingSource = Literal[
    "ai_knowledge",
    "trigger_match",
    "std",
    "rdv",
    "ssl",
    "platform_docs",
    "v8std",
    "mixed",
]
SelfCheckDecision = Literal["keep", "drop"]
FalsePositiveRisk = Literal["low", "medium", "high"]
TraceStatus = Literal["satisfied", "violated", "not_visible"]
VerificationStatus = Literal["applied", "unavailable"]
VerificationSummary = Literal["verified", "limited_unverified", "self_evident"]
Severity = Literal["critical", "important", "desirable"]

FocusArea = Literal[
    "correctness",
    "data_integrity",
    "security",
    "transactions_locks",
    "overengineering",
    "deviations",
    "performance_query",
    "performance_collection",
    "integrations_exchange",
    "error_handling",
    "client_server",
    "forms_ui",
    "standards",
]

class FocusAreaMeta(NamedTuple):
    """Метаданные одной SGR-области.

    ``source_hint`` содержит дополнительные ориентиры для анализа области,
    если они есть.
    """

    name: FocusArea
    description: str
    source_hint: str | None = None


# Порядок этого кортежа — канонический порядок SGR-областей и используется
# в ``prompt_fragments.render_focus_areas_list()`` для генерации списка
# schema-derived candidate inventory in staged prompt templates. Поле
# ``source_hint`` хранит готовый Markdown-фрагмент (с backticks вокруг
# path-глобов), потому что его рендер в промпт идёт без дополнительного
# форматирования.
FOCUS_AREA_CATALOG: tuple[FocusAreaMeta, ...] = (
    # Критичные области
    FocusAreaMeta(
        name="correctness",
        description=(
            "Ищи сценарии, при которых логика выполнения кода приводит к неверному "
            "результату, непредусмотренному поведению или ошибке выполнения. "
            "Учитывай возможные состояния данных и условия выполнения операций."
        ),
    ),
    FocusAreaMeta(
        name="data_integrity",
        description=(
            "Ищи риски потери, дублирования, искажения данных и нарушения "
            "их целостности или согласованности при выполнении операций."
        ),
        source_hint="`dev-standarts/05-*`",
    ),
    FocusAreaMeta(
        name="security",
        description=(
            "Ищи возможности несанкционированного доступа, обхода ограничений, "
            "раскрытия или изменения защищаемых данных и небезопасной обработки "
            "недоверенных данных."
        ),
        source_hint="`dev-standarts/09-*`",
    ),
    FocusAreaMeta(
        name="transactions_locks",
        description=(
            "Ищи нарушения атомарности и изоляции операций, риски получения "
            "некорректного результата при конкурентном доступе к данным, "
            "избыточных блокировок и взаимоблокировок."
        ),
        source_hint="`dev-standarts/04-*`",
    ),
    FocusAreaMeta(
        name="overengineering",
        description=(
            "Ищи решения, сложность которых несоразмерна задаче и которые "
            "можно существенно упростить, сохранив требуемое поведение "
            "и значимые технические свойства."
        ),
        source_hint="требования задачи и видимый код",
    ),
    # Важные области
    FocusAreaMeta(
        name="deviations",
        description=(
            "Ищи расхождения между реализованным поведением и требованиями задачи, "
            "включая неполную реализацию и непредусмотренные изменения поведения. "
            "При недостатке формальных требований учитывай назначение операции, "
            "обоснованное доступным контекстом."
        ),
        source_hint="описание задачи, сообщения коммитов и видимый код",
    ),
    FocusAreaMeta(
        name="performance_query",
        description=(
            "Ищи причины избыточной нагрузки на СУБД. Оценивай соответствие "
            "объёма выполняемой работы требуемому результату, характер доступа "
            "к данным и масштабируемость запросов."
        ),
        source_hint=(
            "`dev-standarts/01-*`, `dev-standarts/02-*`, "
            "`dev-standarts/03-*` и `platform-database-indexes/*`"
        ),
    ),
    FocusAreaMeta(
        name="performance_collection",
        description=(
            "Ищи неоправданные затраты времени и памяти при обработке данных "
            "в памяти. Оценивай выбор структур данных, алгоритмы работы с ними "
            "и зависимость затрат от объёма данных."
        ),
        source_hint="`dev-standarts/11-*`",
    ),
    FocusAreaMeta(
        name="integrations_exchange",
        description=(
            "Ищи нарушения корректности и надёжности взаимодействия между "
            "системами, компонентами и зависимыми процессами. Учитывай поведение "
            "при сбоях, повторном выполнении и изменении последовательности операций."
        ),
        source_hint=(
            "`_review_info/reference-catalog.json` → релевантная локальная "
            "карточка `dev-standarts/08-*` (rdv3), карта имён общих модулей БСП "
            "`ssl/ssl-common-modules.md`"
        ),
    ),
    FocusAreaMeta(
        name="error_handling",
        description=(
            "Ищи сценарии, при которых ошибка остаётся незамеченной, теряется "
            "её причина, нарушается восстановление состояния или выполнение "
            "некорректно продолжается после сбоя."
        ),
        source_hint="`dev-standarts/10-*`",
    ),
    FocusAreaMeta(
        name="client_server",
        description=(
            "Ищи нарушения корректности и эффективности выполнения кода в "
            "клиентском и серверном контекстах. Оценивай распределение вычислений, "
            "взаимодействие между контекстами, передачу данных и влияние на "
            "отзывчивость приложения."
        ),
        source_hint="`dev-standarts/06-*`",
    ),
    # Желательные области
    FocusAreaMeta(
        name="forms_ui",
        description=(
            "Ищи нарушения корректности работы формы и обработки её событий, "
            "согласованности состояния формы с данными и ожидаемого поведения "
            "при взаимодействии с пользователем."
        ),
        source_hint="`dev-standarts/07-*`, `dev-standarts/08-*`",
    ),
    FocusAreaMeta(
        name="standards",
        description=(
            "Ищи нарушения применимых стандартов разработки 1С и корпоративных "
            "стандартов RDV с учётом назначения изменённого кода, условий "
            "применимости и предусмотренных исключений."
        ),
        source_hint=(
            "`_review_info/reference-catalog.json` → релевантные локальные "
            "карточки `dev-standarts/*`, карта имён общих модулей БСП "
            "`ssl/ssl-common-modules.md`, проектные стандарты RDV"
        ),
    ),
)


__all__ = [
    "ChangeType",
    "ConfidenceLevel",
    "FalsePositiveRisk",
    "FOCUS_AREA_CATALOG",
    "FindingSource",
    "FocusArea",
    "FocusAreaMeta",
    "SelfCheckDecision",
    "Severity",
    "TraceStatus",
    "VerificationStatus",
    "VerificationSummary",
]
