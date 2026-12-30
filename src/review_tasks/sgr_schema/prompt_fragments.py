"""Список областей Stage 1 из канонического каталога ``sgr_schema``."""

from __future__ import annotations

from functools import lru_cache

from review_tasks.sgr_schema.enums import FOCUS_AREA_CATALOG


@lru_cache(maxsize=1)
def render_focus_areas_list() -> str:
    """Нумерованный Markdown-список SGR-областей в порядке `FOCUS_AREA_CATALOG`.

    Дополнительные ориентиры выводятся только для областей с ``source_hint``.
    """
    lines: list[str] = []
    for ordinal, meta in enumerate(FOCUS_AREA_CATALOG, start=1):
        line = f"{ordinal}. `{meta.name}` — {meta.description}"
        if meta.source_hint:
            line += f" Дополнительные ориентиры: {meta.source_hint}."
        lines.append(line)
    return "\n".join(lines) + "\n"


__all__ = ["render_focus_areas_list"]
