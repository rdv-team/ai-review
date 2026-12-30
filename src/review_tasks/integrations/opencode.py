"""OpenCode v2 CLI contracts for automated reviews."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path


CLI_VERSION = "v2"
REVIEW_PROMPT = "Вызови task-local skill review-start-task и выполни ревью задачи."


def format_log_event(event: dict) -> str:
    """Render a JSONL event without exposing its transport envelope or IDs."""
    if not isinstance(event, dict):
        return ""
    stamp = "--:--:--"
    timestamp = event.get("timestamp")
    if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
        try:
            stamp = datetime.fromtimestamp(timestamp / 1000).astimezone().strftime("%H:%M:%S")
        except (ValueError, OverflowError, OSError):
            pass
    kind = event.get("type")
    if not isinstance(kind, str):
        return ""
    part = event.get("part")
    part = part if isinstance(part, dict) else {}
    if kind in {"text", "reasoning"}:
        text = part.get("text")
        if not isinstance(text, str) or not text.strip():
            return ""
        label = "Размышление" if kind == "reasoning" else "Ответ"
        return f"[{stamp}] {label}\n{text.strip()}"
    if kind == "step_start":
        return f"[{stamp}] Начало шага"
    if kind == "step_finish":
        reason = part.get("reason")
        suffix = f": {reason}" if isinstance(reason, str) and reason else ""
        return f"[{stamp}] Шаг завершён{suffix}"
    if kind == "error":
        return f"[{stamp}] Ошибка\n{_log_value(event.get('error'))}"
    if kind != "tool_use":
        return ""
    name = part.get("tool")
    name = name if isinstance(name, str) else ""
    state = part.get("state")
    state = state if isinstance(state, dict) else {}
    lines = [f"[{stamp}] Инструмент" + (f": {name}" if name else "")]
    for key, label in (("input", "Ввод"), ("output", "Результат"), ("error", "Ошибка")):
        if key in state:
            lines.extend([f"{label}:", _log_value(state[key])])
    return "\n".join(lines)


def _log_value(value: object) -> str:
    if isinstance(value, str):
        return value.replace("\r\n", "\n").replace("\r", "\n")
    if isinstance(value, dict) and isinstance(value.get("message"), str):
        return value["message"]
    return json.dumps(value, ensure_ascii=False, indent=2)


def validate_version(output: str) -> str:
    match = re.search(r"(?im)^\s*(?:opencode\s+)?v?(\d+)\.\d+\.\d+(?:[-+][\w.-]+)?\s*$", output)
    if not match:
        raise ValueError("OpenCode: не удалось распознать версию CLI.")
    actual = match.group(0).strip()
    if f"v{match.group(1)}" != CLI_VERSION:
        raise ValueError(f"Обнаружена версия {actual}. Для ревью требуется OpenCode {CLI_VERSION}. "
                         "Установите её или укажите путь к ней через --opencode-bin.")
    return actual


def required_run_flags(model: str = "") -> tuple[str, ...]:
    flags = ("--standalone", "--auto", "--format")
    return flags + (("--model",) if model else ())


def headless_argv(executable: str, *, model: str = "") -> list[str]:
    argv = [executable, "run", "--standalone", "--auto", "--format", "json"]
    if model:
        argv.extend(["--model", model])
    argv.append(REVIEW_PROMPT)
    return argv


def auth_argv(executable: str) -> list[str]:
    return [executable, "auth", "list", "--standalone", "--format", "json"]


def has_auth(output: str) -> bool:
    try:
        integrations = json.loads(output)
    except (ValueError, TypeError) as exc:
        raise ValueError("OpenCode auth list вернул некорректный JSON.") from exc
    if not isinstance(integrations, list):
        raise ValueError("OpenCode auth list: ожидался массив integrations.")
    found = False
    for integration in integrations:
        if (not isinstance(integration, dict) or not isinstance(integration.get("id"), str)
                or not integration["id"] or not isinstance(integration.get("connections"), list)):
            raise ValueError("OpenCode auth list: некорректная integration.")
        for connection in integration["connections"]:
            if not isinstance(connection, dict):
                raise ValueError("OpenCode auth list: некорректное подключение.")
            kind = connection.get("type")
            fields = ("id", "label", "method") if kind == "credential" else ("name",) if kind == "env" else ()
            if not fields or any(not isinstance(connection.get(key), str) for key in fields):
                raise ValueError("OpenCode auth list: неизвестный формат подключения.")
            if kind == "credential" and connection["method"] not in {"key", "oauth", "external"}:
                raise ValueError("OpenCode auth list: неизвестный credential method.")
            if not connection["id" if kind == "credential" else "name"]:
                raise ValueError("OpenCode auth list: отсутствует ID подключения.")
            status = connection.get("status")
            if "status" in connection and (not isinstance(status, dict) or status.get("status") != "needs_auth"
                                           or not isinstance(status.get("message"), str)):
                raise ValueError("OpenCode auth list: неизвестный статус подключения.")
            if "status" not in connection:
                found = True
    return found


_CMD_META = re.compile(r'([()\[\]%!^"`<>&|;, *?])')


def _batch_argument(value: str) -> str:
    # A batch shim expands %* once more before its native target parses argv.
    # Preserve native backslash/quote rules through both cmd parsing passes.
    value = re.sub(r'(\\*)"', r'\1\1\\"', value)
    value = re.sub(r'(\\*)$', r'\1\1', value)
    value = '"' + value + '"'
    value = _CMD_META.sub(r'^\1', value)
    return _CMD_META.sub(r'^\1', value)


def _process_argv(argv: list[str]) -> list[str] | str:
    if sys.platform == "win32" and Path(argv[0]).suffix.lower() in {".cmd", ".bat"}:
        command = _CMD_META.sub(r'^\1', argv[0])
        command += " " + " ".join(_batch_argument(arg) for arg in argv[1:])
        comspec = os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
        return f'{subprocess.list2cmdline([comspec])} /d /s /c "{command}"'
    return argv


def _bounded_run(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess:
    # Files avoid an inherited pipe keeping communicate() alive after a shim
    # exits. This also bounds failures of the best-effort process cleanup.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(_process_argv(argv), stdin=subprocess.DEVNULL,
                                   stdout=stdout, stderr=stderr)
        try:
            process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _stop_bounded_process(process)
            try:
                process.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
            raise
        stdout.seek(0)
        stderr.seek(0)
        return subprocess.CompletedProcess(argv, process.returncode,
                                           stdout.read().decode("utf-8", errors="replace"),
                                           stderr.read().decode("utf-8", errors="replace"))


def _stop_bounded_process(process: subprocess.Popen) -> None:
    if sys.platform == "win32":
        # A newly discovered shared service is detached but still retains its
        # Win32 parent PID. Exclude that branch rather than taskkill /T it.
        script = f"""
$processes = @(Get-CimInstance Win32_Process)
$owned = [System.Collections.Generic.List[int]]::new()
$owned.Add({process.pid})
for ($index = 0; $index -lt $owned.Count; $index++) {{
    foreach ($child in $processes) {{
        if ($child.ParentProcessId -ne $owned[$index]) {{ continue }}
        if ($child.CommandLine -match '(?i)\\bserve\\s+--service(?:\\s|$)') {{ continue }}
        $owned.Add([int]$child.ProcessId)
    }}
}}
for ($index = $owned.Count - 1; $index -ge 0; $index--) {{
    taskkill.exe /PID $owned[$index] /F *> $null
}}
"""
        try:
            subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        process.kill()
    except OSError:
        pass


def session_model(executable: str, session_id: str) -> str:
    """Read the actual assistant model without a prompt or default lookup."""
    try:
        result = _bounded_run([executable, "api", "session.message.list", "--standalone",
                               "--param", f"sessionID={session_id}", "--param", "type=assistant", "--param", "limit=1"],
                              timeout=2)
        if result.returncode:
            return f"не определена (код выхода OpenCode {result.returncode})"
        model = json.loads(result.stdout)["data"][0]["model"]
        return f"{model['providerID']}/{model['id']}" + (f"#{model['variant']}" if model.get("variant") else "")
    except subprocess.TimeoutExpired as exc:
        return f"не определена (таймаут {exc.timeout} с)"
    except IndexError:
        return "не определена (нет сообщений ассистента)"
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, RecursionError) as exc:
        return f"не определена ({type(exc).__name__})"
