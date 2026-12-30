"""Aggregate completed root-session steps from the two OpenCode streams."""
from __future__ import annotations

import json
import math
import re
from codecs import BOM_UTF8
from decimal import Decimal, DecimalException
from pathlib import Path
from typing import Any, NamedTuple, TypedDict


class SessionModel(NamedTuple):
    session_id: str
    model: str


class UsageSummary(TypedDict):
    model: str | None
    steps: int | None
    input: int | None
    output: int | None
    reasoning: int | None
    cacheRead: int | None
    cacheWrite: int | None
    total: int | None
    opencodeCost: float | None
    partial: bool


class _UsageStep(NamedTuple):
    total: int
    counts: dict[str, int]
    cost: Decimal | None

    def merge(self, other: _UsageStep) -> _UsageStep | None:
        if self.total != other.total or any(
            name in self.counts and self.counts[name] != count for name, count in other.counts.items()
        ):
            return None
        cost = self.cost if self.cost == other.cost else None
        return _UsageStep(self.total, self.counts | other.counts, cost)


def extract_opencode_token_usage(stdout_path: Path, stderr_path: Path) -> int | None:
    return collect_usage(stdout_path, stderr_path)["total"]


def collect_usage(
    stdout_path: Path, stderr_path: Path, session_model: SessionModel | None = None,
) -> UsageSummary:
    usage = _UsageAccumulator()
    usage.read(stdout_path)
    usage.read(stderr_path)
    return usage.result(session_model)


class _UsageAccumulator:
    def __init__(self) -> None:
        self.root_session: str | None = None
        self.legacy_total: int | None = None
        self.partial = False
        self.has_steps = False
        self.steps: dict[str, _UsageStep | None] = {}

    def read(self, path: Path) -> None:
        try:
            with path.open("rb") as stream:
                for index, line in enumerate(stream):
                    if index == 0:
                        line = line.removeprefix(BOM_UTF8)
                    if not line.lstrip().startswith(b"{"):
                        continue
                    try:
                        event = json.loads(line.decode("utf-8"), parse_float=Decimal)
                    except (ValueError, DecimalException, RecursionError, OverflowError):
                        self.partial = True
                        continue
                    self._consume(event)
        except OSError:
            self.partial = True

    def _consume(self, event: dict[str, Any]) -> None:
        session = event.get("sessionID")
        if self.root_session is None and isinstance(session, str) and session:
            self.root_session = session
        if event.get("type") != "step_finish":
            value = _token_usage_from_json_payload(event)
            if value is not None:
                self.legacy_total = value
            return

        # A step event rules out the legacy total even if no valid steps remain.
        self.has_steps = True
        if self.root_session and session and session != self.root_session:
            return
        part = event.get("part")
        message_id = part.get("messageID") if isinstance(part, dict) else None
        if (
            not self.root_session or session != self.root_session
            or not isinstance(message_id, str) or not message_id
        ):
            self.partial = True
            return
        step = _read_step(part) if part.get("sessionID") == self.root_session else None
        if message_id in self.steps:
            previous = self.steps[message_id]
            step = previous.merge(step) if previous and step else None
        self.steps[message_id] = step

    def result(self, session_model: SessionModel | None) -> UsageSummary:
        steps = [step for step in self.steps.values() if step is not None]

        def sum_counter(name: str) -> int | None:
            total = 0
            for step in steps:
                if name not in step.counts:
                    return None
                total += step.counts[name]
            return total if steps else None

        total = sum(step.total for step in steps) if steps else None
        costs = [step.cost for step in steps if step.cost is not None]
        cost = float(sum(costs)) if costs and len(costs) == len(steps) else None
        summary: UsageSummary = {
            "model": _root_model(session_model, self.root_session),
            "steps": len(steps) or None,
            "total": total if self.has_steps else self.legacy_total,
            "input": sum_counter("input"),
            "output": sum_counter("output"),
            "reasoning": sum_counter("reasoning"),
            "cacheRead": sum_counter("cache.read"),
            "cacheWrite": sum_counter("cache.write"),
            "opencodeCost": cost if cost is not None and math.isfinite(cost) else None,
            "partial": self.partial or len(steps) != len(self.steps),
        }
        if None in summary.values():
            summary["partial"] = True
        return summary


def _root_model(session_model: SessionModel | None, root_session: str | None) -> str | None:
    if not session_model or not root_session or session_model.session_id != root_session:
        return None
    model = session_model.model
    if not isinstance(model, str) or len(model) > 256 or not re.fullmatch(
        r"[\w.+-]+(?:/~?[\w.+-]+)+(?::[\w.+-]+)?(?:#[\w.-]+)?", model
    ):
        return None
    return model


def _price(value: object) -> Decimal | None:
    if type(value) not in (int, Decimal):
        return None
    price = Decimal(value)
    if price.is_finite() and price >= 0 and math.isfinite(float(price)):
        return price
    return None


def _read_step(part: dict[str, Any]) -> _UsageStep | None:
    tokens = part.get("tokens")
    if not isinstance(tokens, dict):
        return None
    counters = {name: tokens[name] for name in ("input", "output", "reasoning", "total") if name in tokens}
    if "cache" in tokens:
        cache = tokens["cache"]
        if not isinstance(cache, dict):
            return None
        counters.update({f"cache.{name}": cache[name] for name in ("read", "write") if name in cache})
    if any(not isinstance(value, int) or isinstance(value, bool) or value < 0 for value in counters.values()):
        return None
    total = counters.get("total")
    if total is None:
        required = ("input", "output", "reasoning", "cache.read", "cache.write")
        if not all(name in counters for name in required):
            return None
        total = sum(counters[name] for name in required)
    return _UsageStep(total, counters, _price(part.get("cost")))


def _token_usage_from_json_payload(payload: object) -> int | None:
    if not isinstance(payload, dict):
        return None
    for key in ("tokenUsage", "token_usage", "usage"):
        if key in payload:
            value = _token_usage_value(payload[key])
            if value is not None:
                return value
    return None


def _token_usage_value(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if not isinstance(value, dict):
        return None
    for key in ("total", "totalTokens", "total_tokens", "tokens"):
        item = value.get(key)
        if isinstance(item, int) and not isinstance(item, bool) and item >= 0:
            return item
    input_tokens = value.get("input_tokens", value.get("inputTokens"))
    output_tokens = value.get("output_tokens", value.get("outputTokens"))
    if (
        isinstance(input_tokens, int)
        and not isinstance(input_tokens, bool)
        and input_tokens >= 0
        and isinstance(output_tokens, int)
        and not isinstance(output_tokens, bool)
        and output_tokens >= 0
    ):
        return input_tokens + output_tokens
    return None
