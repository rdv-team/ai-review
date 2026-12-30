"""Строгие контракты двух стадий и renderer-owned совместимого результата."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from pydantic import model_validator

from review_tasks.sgr_schema.enums import FocusArea
from review_tasks.sgr_schema.finding import Finding
from review_tasks.sgr_schema.primitives import (
    CandidateName,
    LineNumber,
    NonBlankStr,
    ReviewSourcePath,
    SgrBaseModel,
)


class StandardHints(SgrBaseModel):
    dev_standard_ids: list[NonBlankStr]
    platform_index_files: list[NonBlankStr]
    bsp_files: list[NonBlankStr]

    @model_validator(mode="after")
    def _unique_lists(self) -> "StandardHints":
        for field in ("dev_standard_ids", "platform_index_files", "bsp_files"):
            values = getattr(self, field)
            if len(set(values)) != len(values):
                raise ValueError(f"`standard_hints.{field}` не должен содержать дубли")
        return self


class RiskCandidate(SgrBaseModel):
    name: CandidateName
    area: FocusArea
    file: ReviewSourcePath
    start_line: LineNumber
    end_line: LineNumber
    observation: NonBlankStr
    standard_hints: StandardHints

    @model_validator(mode="after")
    def _line_range(self) -> "RiskCandidate":
        if self.start_line > self.end_line:
            raise ValueError("`start_line` должен быть <= `end_line`")
        return self


class RiskCandidates(SgrBaseModel):
    items: list[RiskCandidate]

    @model_validator(mode="after")
    def _unique_names(self) -> "RiskCandidates":
        names = [item.name for item in self.items]
        if len(names) != len(set(names)):
            raise ValueError("поле `risk_candidates.items[].name` должно содержать уникальные значения")
        return self


class ReviewStage1Result(SgrBaseModel):
    risk_candidates: RiskCandidates


class ReviewStage2Result(SgrBaseModel):
    findings: list[Finding]
    missing_context: list[str]


_TRUNCATION = re.compile(
    r"\[opencode:(?:memory_read|stage1_list_candidates:([1-9][0-9]*)-([1-9][0-9]*|\*))\]"
)


@dataclass(frozen=True)
class ReviewCoverage:
    reasons: list[str]
    # Индекс в missing_context и включительные позиции в исходном списке Stage 1.
    candidate_ranges: list[tuple[int, int, int | None]]
    memory_truncated: bool

    def warning(self, *, has_findings: bool) -> str:
        messages = []
        if self.candidate_ranges:
            messages.append("Часть кандидатов не проверена." if has_findings else "Ни один кандидат не проверен.")
        if self.memory_truncated:
            messages.append("Память эксперта получена не полностью.")
        return "Охват ревью ограничен. " + " ".join(messages) if messages else ""


def parse_missing_context(items: Iterable[str]) -> ReviewCoverage:
    reasons = []
    ranges = []
    memory_truncated = False
    for index, item in enumerate(items):
        if not item.startswith("[opencode:"):
            reasons.append(item)
            continue
        match = _TRUNCATION.match(item)
        if not match:
            raise ValueError(f"missing_context[{index}]: неверная метка усечения ответа")
        reason = item[match.end():].strip()
        if not reason:
            raise ValueError(f"missing_context[{index}]: укажите причину ограничения после метки")
        start, end = match.groups()
        if start is None:
            memory_truncated = True
        else:
            ranges.append((index, int(start), None if end == "*" else int(end)))
        reasons.append(reason)
    return ReviewCoverage(reasons, ranges, memory_truncated)


def validate_candidate_coverage(
    candidates: list[RiskCandidate], seen: Collection[str], coverage: ReviewCoverage,
) -> None:
    unavailable: set[int] = set()
    for index, start, end in coverage.candidate_ranges:
        last = len(candidates) if end is None else end
        if not start <= last <= len(candidates):
            raise ValueError(
                f"missing_context[{index}]: недопустимый диапазон позиций при числе кандидатов {len(candidates)}"
            )
        for position in range(start, last + 1):
            if position in unavailable:
                raise ValueError(f"missing_context[{index}]: диапазоны пересекаются на позиции {position}")
            name = candidates[position - 1].name
            if name in seen:
                raise ValueError(f"missing_context[{index}]: для `{name}` на позиции {position} уже записан finding")
            unavailable.add(position)

    for position, candidate in enumerate(candidates, 1):
        if position not in unavailable and candidate.name not in seen:
            raise ValueError(
                f"candidate `{candidate.name}` не имеет finding. Добавьте только решение по этому кандидату "
                "и повторите валидацию. Не пересоздавайте YAML целиком."
            )


class ReviewResponse(SgrBaseModel):
    """Совместимая производная проекция, записываемая только renderer-ом."""

    # Field declaration order is the persisted compatibility contract.
    risk_candidates: RiskCandidates
    findings: list[Finding]
    missing_context: list[str]

    @model_validator(mode="after")
    def _cross_file_coverage(self) -> "ReviewResponse":
        candidates = {item.name: item for item in self.risk_candidates.items}
        seen: set[str] = set()
        for index, finding in enumerate(self.findings):
            candidate = candidates.get(finding.name)
            if finding.name in seen:
                raise ValueError(f"finding `{finding.name}` повторяется")
            seen.add(finding.name)
            if candidate is not None and finding.area != candidate.area:
                raise ValueError(
                    f"findings[{index}].area `{finding.area}` не совпадает с candidate "
                    f"`{finding.name}` (ожидалось `{candidate.area}`)"
                )
            if candidate is not None and _normalized_path(finding.file) != _normalized_path(candidate.file):
                raise ValueError(
                    f"findings[{index}].file `{finding.file}` не совпадает с candidate "
                    f"`{finding.name}` (ожидалось `{candidate.file}`)"
                )
        validate_candidate_coverage(self.risk_candidates.items, seen, parse_missing_context(self.missing_context))
        return self


def _normalized_path(value: str) -> str:
    normalized = value.replace("\\", "/").casefold()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


__all__ = [
    "ReviewCoverage",
    "ReviewResponse",
    "ReviewStage1Result",
    "ReviewStage2Result",
    "RiskCandidate",
    "RiskCandidates",
    "StandardHints",
    "parse_missing_context",
    "validate_candidate_coverage",
]
