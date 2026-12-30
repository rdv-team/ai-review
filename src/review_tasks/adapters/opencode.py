from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from review_tasks.infrastructure.text_files import read_text_required, write_text_lf
from review_tasks.integrations.mcp_registry import IdeAdapterError, load_mcp_registry, opencode_mcp_entry
from review_tasks.review_tools import build_catalog

_OPENCODE_SCHEMA = "https://opencode.ai/config.json"
_OPENCODE_REVIEW_START_TASK_DESCRIPTION = "Автономное ревью текущей подготовленной задачи"
_PYTHON_PLACEHOLDER = "__REVIEW_TASKS_PYTHON__"


class OpenCodeAdapter:
    name = "opencode"

    def generate_files(
        self,
        templates_dir: Path,
        *,
        tasks: Mapping[Path, tuple[str, str]],
        mcp_enabled: bool = True,
    ) -> None:
        registry_path = templates_dir / "task" / "mcp" / "registry.json"

        task_command_src = templates_dir / "task" / "commands" / "review-start-task.md"
        task_command = format_opencode_command(
            _OPENCODE_REVIEW_START_TASK_DESCRIPTION,
            read_text_required(task_command_src),
        )
        task_config = format_opencode_config(registry_path) if mcp_enabled else None
        plugin_source = templates_dir / "task" / "plugins" / "review-tasks"
        index = (plugin_source / "index.ts").read_text(encoding="utf-8-sig")
        executor = (plugin_source / "executor.ts").read_text(encoding="utf-8-sig")
        if executor.count(_PYTHON_PLACEHOLDER) != 1:
            raise IdeAdapterError("Шаблон executor.ts должен содержать одну метку интерпретатора Python.")
        if not sys.executable:
            raise IdeAdapterError("Не удалось определить путь интерпретатора Python для плагина OpenCode.")
        executor = executor.replace(_PYTHON_PLACEHOLDER, json.dumps(os.path.abspath(sys.executable)))
        for task_dir, (task, report) in tasks.items():
            opencode_dir = task_dir / ".opencode"
            write_text_lf(opencode_dir / "commands" / "review-start-task.md", task_command)
            plugin_dir = opencode_dir / "plugins" / "review-tasks"
            plugin_dir.mkdir(parents=True, exist_ok=True)
            write_text_lf(plugin_dir / "index.ts", index)
            write_text_lf(plugin_dir / "executor.ts", executor)
            write_text_lf(
                plugin_dir / "tools.json",
                json.dumps(build_catalog(task, report), ensure_ascii=False, indent=2) + "\n",
            )
            if task_config is not None:
                write_text_lf(task_dir / "opencode.json", task_config)


def format_opencode_command(description: str, body: str) -> str:
    return f"---\ndescription: {description}\n---\n\n{body.rstrip()}\n"


def format_opencode_config(registry_path: Path) -> str:
    config: dict[str, Any] = {
        "$schema": _OPENCODE_SCHEMA,
        "mcp": {
            server.server_id: opencode_mcp_entry(server)
            for server in load_mcp_registry(registry_path)
        },
    }
    return json.dumps(config, ensure_ascii=False, indent=2) + "\n"
