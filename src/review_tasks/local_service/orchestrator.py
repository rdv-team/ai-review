from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from review_tasks.cli import has_completed_result_status, read_text_safe, sanitize_task, task_to_kebab, validate_review_dir_name
from review_tasks.integrations.mcp_registry import (
    IdeAdapterError,
    load_mcp_registry,
    mcp_bearer_env_var_names,
    mcp_url_env_var_names,
)
from review_tasks.infrastructure.executables import resolve_executable
from review_tasks.integrations import opencode
from review_tasks.review_init import prefix_config
from review_tasks.review_init.comparison import task_lock
from review_tasks.review_result.review_yaml import expand_review_result_inputs, read_review_yaml_documents
from review_tasks.review_tools import STAGE1_FILES

from .access import Participant
from .analytics import ReviewAnalytics
from .contracts import (
    ApiError, DETAIL_TEXT, actions_for, has_runnable_opencode_context, normalize_opencode_model,
    is_active_status, now_iso, status_to_popup, validate_prefix_entry_ide,
)
from .gitlab import GitLabInstance, GitRemoteCommandOutput, normalize_gitlab_project_path, repository_id, resolve_git_remote
from .job_events import job_event_fields, record_result, record_review_accepted, record_review_rejected
from .job_logs import build_detail_diagnostics, build_log_diagnostics
from .opencode_log import OpenCodeReadableLog, READABLE_LOG_FILENAME
from .opencode_usage import collect_usage, extract_opencode_token_usage as extract_opencode_token_usage
from .problem_details import (
    InitResultProtocolError,
    build_feedback,
    diagnostic_entry,
    load_init_result,
    unique_diagnostics,
)
from .process_liveness import check_review_process_liveness, pid_exists
from .service_events import ServiceEvents
from .storage import JobStore, read_json, safe_tail, write_json

_EXTERNALLY_FINALIZED_DETAIL_STATUSES = frozenset({"timeout", "cancelled", "interrupted"})

OPENCODE_REVIEW_COMMAND = "review-start-task"
OPENCODE_PLUGIN_FILES = tuple(
    Path(".opencode/plugins/review-tasks") / name for name in ("index.ts", "executor.ts", "tools.json")
)
OPENCODE_AUTH_ENV_VARS = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "ROUTERAI_API_KEY",
    "ROUTERAI_DEEPSEEK_API_KEY",
    "ROUTERAI_CLAUDE_API_KEY",
)


@dataclass(frozen=True)
class CommandResult:
    returncode: int


class ProcessLike(Protocol):
    pid: int

    def poll(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...


@dataclass
class PidProcess:
    """Process handle reconstructed from a persisted pid (post-restart reattach)."""

    pid: int
    _returncode: int | None = None

    def poll(self) -> int | None:
        if self._returncode is not None:
            return self._returncode
        alive, _ = pid_exists(self.pid)
        if not alive:
            self._returncode = 1
            return self._returncode
        return None

    def terminate(self) -> None:
        terminate_process_tree(self)

    def kill(self) -> None:
        terminate_process_tree(self)


class CommandBackend:
    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        stdout_path: Path,
        stderr_path: Path,
        timeout: int | None = None,
    ) -> CommandResult:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
            standalone = "--standalone" in argv
            process = subprocess.Popen(
                argv,
                cwd=str(cwd),
                env=env,
                stdout=stdout,
                stderr=stderr,
                stdin=subprocess.DEVNULL,
                start_new_session=standalone and os.name != "nt",
            )
            if standalone and os.name != "nt":
                process._review_tasks_process_group = process.pid
            try:
                returncode = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                terminate_process_tree(process)
                process.wait(timeout=5)
                raise
        return CommandResult(returncode)

    def start(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        stdout_path: Path,
        stderr_path: Path,
    ) -> ProcessLike:
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform.startswith("win") else 0
        standalone = argv[1:2] == ["run"] and "--standalone" in argv
        process = subprocess.Popen(
            argv,
            cwd=str(cwd),
            env=env,
            stdout=stdout_path.open("wb"),
            stderr=stderr_path.open("wb"),
            stdin=subprocess.DEVNULL if standalone else None,
            creationflags=creationflags,
            start_new_session=standalone and os.name != "nt",
        )
        if standalone and os.name != "nt":
            process._review_tasks_process_group = process.pid
        return process


class PreflightError(RuntimeError):
    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


class JobOrchestrator:
    def __init__(
        self,
        store: JobStore,
        *,
        events: ServiceEvents,
        analytics: ReviewAnalytics,
        backend: CommandBackend | None = None,
        poll_interval: float = 2.0,
        gitlab_instances: tuple[GitLabInstance, ...] = (),
    ) -> None:
        self.store = store
        self.events = events
        self.analytics = analytics
        self._transition_lock = threading.RLock()
        self.shutdown_interruptions = 0
        self.backend = backend or CommandBackend()
        self.poll_interval = poll_interval
        self.gitlab_instances = gitlab_instances
        self._processes: dict[str, ProcessLike] = {}
        self._processes_lock = threading.Lock()
        self._reattach_job_ids: set[str] = set()
        self._reattach_lock = threading.Lock()

    def run_job(self, job_id: str) -> None:
        try:
            self._run_job(job_id)
        except PreflightError as exc:
            if exc.code == "cancelled":
                return
            self._fail(job_id, exc.code, str(exc), detail_status=exc.code, details=exc.details)
        except subprocess.TimeoutExpired as exc:
            self._fail(job_id, "timeout", f"Process timeout: {exc}", detail_status="timeout")
        except Exception as exc:
            self._fail(job_id, "service_error", str(exc), detail_status="review_failed")

    def should_reattach(self, job_id: str) -> bool:
        with self._reattach_lock:
            return job_id in self._reattach_job_ids

    def mark_for_reattach(self, job_id: str) -> None:
        with self._reattach_lock:
            self._reattach_job_ids.add(job_id)

    def clear_reattach(self, job_id: str) -> None:
        with self._reattach_lock:
            self._reattach_job_ids.discard(job_id)

    def tracked_job_ids(self) -> set[str]:
        with self._processes_lock:
            return set(self._processes)

    def accept_job(
        self, request: dict[str, Any], *, actor: Participant | None,
    ) -> tuple[dict[str, Any], bool]:
        """Publish the acceptance before a worker or cancellation can transition the job."""
        owner = (actor.id, actor.name) if actor else None
        with self._transition_lock:
            status, created = self.store.create_job_if_idle(request, owner=owner)
            if created:
                record_review_accepted(self.events, request, status, actor)
            else:
                if actor:
                    actor.require_job(status, request["issueKey"])
                record_review_rejected(self.events, actor, code="already_running", http_status=409, job=status)
            return status, created

    def _transition(
        self, job_id: str, target: str, *, actor: Participant | None = None,
        reason: str | None = None, detail_text: str | None = None,
        available_actions: list[str] | None = None, **updates: Any,
    ) -> tuple[dict[str, Any] | None, bool]:
        # Publish in transition order, including cancellation during worker startup.
        with self._transition_lock:
            status, previous = self.store.transition(
                job_id, owner_id=actor.id if actor else None,
                status=target, detailStatus=target,
                detailText=DETAIL_TEXT[target] if detail_text is None else detail_text,
                availableActions=actions_for(target) if available_actions is None else available_actions,
                **updates,
            )
            if status is None or previous is None:
                return status, False
            if status["detailStatus"] == "preflight_running":
                self.events.emit("review.started", **job_event_fields(status))
            elif not is_active_status(status):
                record_result(self.events, status, previous, actor, reason)
                if reason == "service_shutdown":
                    self.shutdown_interruptions += 1
            return status, True

    def interrupt_job(
        self, job_id: str, message: str, *, reason: str = "process_lost",
    ) -> dict[str, Any] | None:
        with self._transition_lock:
            # A storage failure must not leave the tracked process running.
            current = None
            try:
                current = self.store.read_status(job_id)
            finally:
                if current is None or is_active_status(current):
                    with self._processes_lock:
                        process = self._processes.pop(job_id, None)
                    if process is not None:
                        terminate_process_tree(process)
                    self.clear_reattach(job_id)
            if not is_active_status(current):
                return current
            status, _ = self._transition(
                job_id, "interrupted", reason=reason,
                error={"code": "interrupted", "message": message},
            )
            return status

    def monitor_reattached_job(self, job_id: str) -> None:
        try:
            self._monitor_reattached_job(job_id)
        finally:
            self.clear_reattach(job_id)

    def _monitor_reattached_job(self, job_id: str) -> None:
        status = self.store.read_status(job_id)
        if status is None:
            return
        try:
            request = self._read_opencode_request(job_id)
        except PreflightError as exc:
            self.interrupt_job(job_id, str(exc))
            return
        run_dir = Path(str(status.get("runDir") or ""))
        pid_path = run_dir / "pid.json"
        if not pid_path.exists():
            self.interrupt_job(job_id, "pid.json missing during reattach monitoring")
            return
        try:
            pid_data = read_json(pid_path)
        except (OSError, json.JSONDecodeError):
            self.interrupt_job(job_id, "pid.json unreadable during reattach monitoring")
            return
        alive, reason = check_review_process_liveness(pid_data)
        if not alive:
            self.interrupt_job(job_id, reason)
            return
        launcher_pid = pid_data.get("launcherPid")
        if not isinstance(launcher_pid, int):
            self.interrupt_job(job_id, "invalid launcherPid during reattach monitoring")
            return
        process = PidProcess(launcher_pid)
        with self._processes_lock:
            self._processes[job_id] = process
        stdout = run_dir / "opencode.stdout.log"
        stderr = run_dir / "opencode.stderr.log"
        readable_log = None
        if status.get("opencodeCliVersion") == "v2":
            argv = status.get("opencodeArgv") or []
            executable = argv[0] if isinstance(argv, list) and argv and isinstance(argv[0], str) else None
            readable_log = OpenCodeReadableLog(
                stdout, stderr, run_dir / READABLE_LOG_FILENAME, executable=executable,
            )
            readable_log.update()
        started = time.monotonic()
        timeout_sec = int(request.get("timeoutSec") or 1800)
        try:
            returncode = self._wait_process(
                job_id,
                process,
                run_dir,
                stdout,
                stderr,
                timeout_sec,
                started,
                readable_log=readable_log,
            )
        finally:
            with self._processes_lock:
                self._processes.pop(job_id, None)
        current_status = self.store.read_status(job_id) or {}
        if current_status.get("detailStatus") in _EXTERNALLY_FINALIZED_DETAIL_STATUSES:
            return
        if returncode != 0:
            self._fail(
                job_id,
                "review_failed",
                f"Reattached review process exited with code {returncode}.",
                detail_status="review_failed",
            )
            return
        task_dir = Path(str(status.get("taskDir") or ""))
        if not task_dir.exists():
            self.interrupt_job(job_id, "task directory missing after reattached process exit")
            return
        self._postprocess(job_id, request, task_dir, run_dir, readable_log)

    def cancel(self, job_id: str, *, actor: Participant | None = None) -> dict[str, Any] | None:
        status, cancelled = self._transition(
            job_id, "cancelled", actor=actor, cancelRequested=True,
            feedback=build_feedback("cancelled", detail_status="cancelled"),
            error=None,
            diagnostics=[],
        )

        if cancelled:
            with self._processes_lock:
                process = self._processes.get(job_id)
            if process is not None:
                terminate_process_tree(process)
            elif self.should_reattach(job_id) and status:
                # The worker may still be queued after startup reconciliation.
                try:
                    pid_data = read_json(Path(status["runDir"]) / "pid.json")
                except (OSError, ValueError):
                    pid_data = {}
                if check_review_process_liveness(pid_data)[0]:
                    terminate_process_tree(PidProcess(pid_data["launcherPid"]))
                self.clear_reattach(job_id)
        return status

    def _read_opencode_request(self, job_id: str) -> dict[str, Any]:
        try:
            request = self.store.read_request(job_id)
        except (OSError, ValueError) as exc:
            raise PreflightError("preflight_failed", "Persisted review request is unavailable.") from exc
        if not has_runnable_opencode_context(request):
            raise PreflightError("preflight_failed", "Persisted request does not identify a supported OpenCode run.")
        return request

    def _run_job(self, job_id: str) -> None:
        self._check_cancel(job_id)
        _, applied = self._transition(job_id, "preflight_running")
        if not applied:
            return
        request = self._read_opencode_request(job_id)
        resolved_init = self._preflight(job_id, request)
        selected_source = resolved_init.get("source")
        if isinstance(selected_source, dict):
            request = self._persist_selected_mr_source(job_id, request, selected_source)

        self._check_cancel(job_id)
        run_dir = self._run_dir(job_id)
        init_stdout = run_dir / "init.stdout.log"
        init_stderr = run_dir / "init.stderr.log"
        init_result_path = run_dir / "init.result.json"
        init_argv = build_init_argv(
            request,
            resolved_init=resolved_init,
            executable=str(resolved_init["reviewTasksBin"]),
            result_path=init_result_path,
        )
        diagnostic_init_argv = redact_init_argv(init_argv)
        _, applied = self._transition(job_id, "init_running", initArgv=diagnostic_init_argv)
        if not applied:
            return
        init_result = self.backend.run(
            init_argv,
            cwd=run_dir,
            env=controlled_env(),
            stdout_path=init_stdout,
            stderr_path=init_stderr,
            timeout=request["timeoutSec"],
        )
        try:
            init_contract = load_init_result(init_result_path, init_result.returncode)
        except InitResultProtocolError as exc:
            self._fail(
                job_id,
                "init_result_protocol_error",
                str(exc),
                detail_status="init_failed",
                details={"exitCode": init_result.returncode},
                diagnostic_entries=[
                    diagnostic_entry(
                        "init.result.protocol",
                        "Протокол результата init",
                        "text",
                        value=str(exc),
                    ),
                    *build_log_diagnostics(run_dir, ["init.stderr"]),
                ],
            )
            return

        selection = getattr(init_contract, "commit_selection", None)
        if selection is not None:
            if hasattr(selection, "model_dump"):
                selection = selection.model_dump(mode="json", by_alias=True)
            selection = dict(selection)
            from review_tasks.review_init.commit_source import normalize_after_commits

            requested_boundaries = (request.get("init") or {}).get("afterCommits")
            expected_mode = "after" if requested_boundaries else "all"
            requested_init = request.get("init") or {}
            expected_source = {"mode": "mr", "mrId": requested_init["mrId"]} if requested_init.get("mrId") else {"mode": "task"}
            if isinstance(request.get("source"), dict):
                expected_source.update({key: request["source"][key] for key in ("mode", "mrId", "gitlabInstanceId", "gitlabProjectPath")
                                        if key in request["source"]})
            actual_source = selection.get("source") or {}
            source_matches = all(actual_source.get(key) == value for key, value in expected_source.items())
            if selection.get("task") != request["issueKey"] or not source_matches or selection.get("mode") != expected_mode or (requested_boundaries and
                    normalize_after_commits(selection.get("boundaries"), Path.cwd()) !=
                    normalize_after_commits(requested_boundaries, Path.cwd())):
                self._fail(job_id, "init_result_protocol_error", "Init returned a different requested commit scope.",
                           detail_status="init_failed")
                return
            request["commitSelection"] = selection
            self.store.write_request(job_id, request)
            remote = resolved_init["remote"]
            self.store.update_status(
                job_id, commitSelection=selection, branch=resolved_init["branch"], remote=remote,
                repositoryIds={
                    repo["repoPath"]: repository_id(Path(repo["repoPath"]), remote, self.gitlab_instances)
                    for repo in selection["repositories"]
                },
            )
        elif (request.get("init") or {}).get("afterCommits") and init_contract.outcome == "success":
            self._fail(job_id, "init_result_protocol_error", "Limited init did not return its effective commit scope.",
                       detail_status="init_failed")
            return

        comparisons = getattr(init_contract, "comparisons", [])
        expected_dir = Path(str(resolved_init["reviewsRoot"])) / str(resolved_init.get("reviewDirName") or request["issueKey"])
        matching = [item for item in comparisons if item.task == request["issueKey"]
                    and Path(item.task_dir).resolve() == expected_dir.resolve()]
        if len(matching) == 1:
            comparison = matching[0]
            self.store.update_status(job_id, comparison=comparison.model_dump(by_alias=True),
                                     taskDir=comparison.task_dir)

        if init_contract.outcome == "expected_stop":
            if init_contract.code == "already_done":
                task_dir_value = init_contract.context.task_dir
                task_dir = Path(task_dir_value).resolve() if task_dir_value else detect_task_dir(
                    init_stdout, request["issueKey"], resolved_init
                )
                self._complete_already_done(job_id, request, task_dir)
            else:
                self._complete_expected_stop(job_id, init_contract.code)
            return
        if init_contract.outcome == "failure":
            self._fail(
                job_id,
                init_contract.code,
                init_contract.message,
                detail_status="init_failed",
                details={"exitCode": init_result.returncode},
                diagnostic_entries=build_log_diagnostics(run_dir, ["init.stderr"]),
            )
            return

        task_dir_value = init_contract.context.task_dir
        task_dir = Path(task_dir_value).resolve() if task_dir_value else detect_task_dir(
            init_stdout, request["issueKey"], resolved_init
        )
        artifact_error = verify_init_artifacts(task_dir, mcp_mode=resolved_init["mcpMode"])
        if artifact_error:
            self._fail(
                job_id,
                "init_failed",
                artifact_error,
                detail_status="init_failed",
                details={"taskDir": str(task_dir), "stderrPath": str(init_stderr)},
                diagnostic_entries=build_log_diagnostics(run_dir, ["init.stderr"]),
            )
            return
        self._check_cancel(job_id)
        accepted = self.store.move_to_task_run_dir(job_id, task_dir)
        with task_lock(task_dir):
            self._check_cancel(job_id)
            launch = {"jobId": job_id}
            if accepted.get("ownerName"):
                started = datetime.fromisoformat(accepted["startedAt"]).astimezone(timezone.utc)
                launch.update(name=accepted["ownerName"], startedAt=started.isoformat())
            write_json(task_dir / "_review_info" / "review_launch.json", launch)
        run_dir = self._run_dir(job_id)
        self._transition(job_id, "init_done", taskDir=str(task_dir), runDir=str(run_dir))
        if not self._post_init_mcp_preflight(job_id, task_dir, run_dir, mcp_mode=resolved_init["mcpMode"]):
            return
        self._check_cancel(job_id)
        self._run_opencode(
            job_id,
            request,
            task_dir,
            run_dir,
            str(resolved_init["opencodeBin"]),
            resolved_init["opencodeModel"],
        )

    def _preflight(self, job_id: str, request: dict[str, Any]) -> dict[str, Any]:
        run_dir = self._run_dir(job_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        resolved = resolve_init_config(request)
        resolved["reviewTasksBin"] = self._resolve_executable("review-tasks", "REVIEW_TASKS_CLI_BIN")
        resolved["gitBin"] = self._resolve_executable("git", "REVIEW_TASKS_GIT_BIN")
        self._preflight_command(job_id, [str(resolved["reviewTasksBin"]), "--help"], run_dir, "review-tasks")
        self._preflight_command(job_id, [str(resolved["gitBin"]), "--version"], run_dir, "git")
        repo_paths = [Path(repo) for repo in prefix_config.split_repository_list(resolved["repoPath"])]
        try:
            expanded_repo_paths = prefix_config.resolve_repository_entries(
                [str(path) for path in repo_paths],
            )
        except prefix_config.RepositoryDiscoveryError as exc:
            raise PreflightError("preflight_failed", str(exc)) from exc

        init = request.get("init") or {}
        has_selected_mr = bool(
            init.get("mrId") and init.get("mrUrl") and init.get("gitlabProjectPath")
        )
        if len(expanded_repo_paths) > 1 and init.get("mrFromTasks"):
            raise PreflightError(
                "preflight_failed",
                "MR-режим (--mr-from-tasks) поддерживает только один репозиторий после разрешения путей.",
            )
        if len(expanded_repo_paths) > 1 and init.get("mrId") and not has_selected_mr:
            raise PreflightError(
                "preflight_failed",
                "MR-режим (--mr) поддерживает только один репозиторий после разрешения путей.",
            )

        resolved["repoPath"] = prefix_config.repositories_to_cli_arg(
            [str(path) for path in expanded_repo_paths]
        )
        repo_paths = expanded_repo_paths
        reviews_root = Path(str(resolved["reviewsRoot"]))
        for index, repo_path in enumerate(repo_paths, start=1):
            if not repo_path.exists():
                raise PreflightError("preflight_failed", f"Repository path does not exist: {repo_path}")
            self._preflight_command(
                job_id,
                [str(resolved["gitBin"]), "-C", str(repo_path), "rev-parse", "--show-toplevel"],
                run_dir,
                f"git-repo-{index}",
            )
        selected_source = self.resolve_selected_mr_source(request, resolved, repo_paths, run_dir=run_dir)
        if selected_source is not None:
            resolved["repoPath"] = selected_source["repoPath"]
            resolved["reviewDirName"] = selected_source["reviewDirName"]
            resolved["source"] = selected_source
            self._persist_selected_mr_source(job_id, request, selected_source)
        try:
            reviews_root.mkdir(parents=True, exist_ok=True)
            probe = reviews_root / f".review-tasks-write-test-{job_id}"
            probe.write_text("ok\n", encoding="utf-8", newline="\n")
            probe.unlink(missing_ok=True)
        except OSError as exc:
            raise PreflightError("preflight_failed", f"Reviews root is not writable: {reviews_root}") from exc
        resolved.update(self._preflight_opencode(job_id, run_dir, resolved["opencodeModel"]))
        return resolved

    def _persist_selected_mr_source(
        self,
        job_id: str,
        request: dict[str, Any],
        selected_source: dict[str, Any],
    ) -> dict[str, Any]:
        request = dict(request)
        request["source"] = selected_source
        init = dict(request.get("init") or {})
        init["repoPath"] = selected_source["repoPath"]
        request["init"] = init
        self.store.write_request(job_id, request)
        self.store.update_status(job_id, source=selected_source)
        return request

    def resolve_selected_mr_source(
        self,
        request: dict[str, Any],
        resolved: dict[str, Any],
        repo_paths: list[Path],
        *,
        run_dir: Path | None = None,
    ) -> dict[str, Any] | None:
        init = request.get("init") or {}
        if not (init.get("mrId") and init.get("mrUrl") and init.get("gitlabProjectPath")):
            return None

        requested_project = str(init["gitlabProjectPath"])
        requested_instance = init.get("gitlabInstanceId")
        if self.gitlab_instances and (not isinstance(requested_instance, str) or not requested_instance.strip()):
            raise PreflightError(
                "preflight_failed",
                "Selected MR request is missing GitLab instance identity.",
                details={"gitlabProjectPath": requested_project},
            )
        requested_instance_id = requested_instance.strip() if isinstance(requested_instance, str) else None
        remote = str(resolved["remote"])
        git_bin = str(resolved["gitBin"])
        checked: list[dict[str, Any]] = []
        matches: list[dict[str, Any]] = []
        for index, repo_path in enumerate(repo_paths, start=1):
            def run_git_remote(argv: list[str], timeout_sec: int) -> GitRemoteCommandOutput:
                assert run_dir is not None
                stdout = run_dir / f"preflight.git-remote-{index}.stdout.log"
                stderr = run_dir / f"preflight.git-remote-{index}.stderr.log"
                result = self.backend.run(
                    argv,
                    cwd=run_dir,
                    env=controlled_env(),
                    stdout_path=stdout,
                    stderr_path=stderr,
                    timeout=timeout_sec,
                )
                return GitRemoteCommandOutput(
                    returncode=result.returncode,
                    stdout=read_text_safe(stdout),
                    stderr=safe_tail(stderr),
                )

            lookup = resolve_git_remote(
                repo_path,
                remote,
                self.gitlab_instances,
                git_bin=git_bin,
                runner=run_git_remote if run_dir is not None else None,
            )
            item: dict[str, Any] = {"repoPath": str(repo_path)}
            if lookup.error is None:
                remote_url = lookup.remote_url
                item["remoteUrl"] = remote_url
                if self.gitlab_instances and requested_instance_id:
                    resolved_remote = lookup.resolution
                    if resolved_remote is not None and resolved_remote.ref is not None:
                        item["gitlabInstanceId"] = resolved_remote.ref.instance_id
                        item["gitlabProjectPath"] = resolved_remote.ref.project_path
                        if (
                            resolved_remote.ref.instance_id == requested_instance_id
                            and resolved_remote.ref.project_path == requested_project
                        ):
                            matches.append(item)
                    else:
                        item["gitlabRemoteDiagnostic"] = {
                            "reason": resolved_remote.reason if resolved_remote is not None else "empty_remote",
                            "params": resolved_remote.params if resolved_remote is not None else {},
                        }
                else:
                    normalized = normalize_gitlab_project_path(remote_url) if remote_url else None
                    item["gitlabProjectPath"] = normalized
                    if normalized == requested_project:
                        matches.append(item)
            else:
                item["error"] = lookup.error
            checked.append(item)

        details = {
            "gitlabInstanceId": requested_instance_id,
            "gitlabProjectPath": requested_project,
            "remote": remote,
            "repositories": checked,
        }
        if not matches:
            raise PreflightError(
                "preflight_failed",
                f"No local repository matches selected MR project path: {requested_project}",
                details=details,
            )
        if len(matches) > 1:
            raise PreflightError(
                "preflight_failed",
                f"Multiple local repositories match selected MR project path: {requested_project}",
                details={**details, "matches": [match["repoPath"] for match in matches]},
            )

        selected = matches[0]
        repo_slug = requested_project.rsplit("/", 1)[-1]
        review_dir_name = f"{sanitize_task(request['issueKey'])}__{sanitize_task(repo_slug)}__mr-{init['mrId']}"
        validation_error = validate_review_dir_name(review_dir_name)
        if validation_error is not None:
            raise PreflightError("preflight_failed", validation_error, details={"reviewDirName": review_dir_name})
        return {
            "mode": "mr",
            **({"gitlabInstanceId": requested_instance_id} if requested_instance_id else {}),
            "mrId": init["mrId"],
            "mrUrl": init["mrUrl"],
            "gitlabProjectPath": requested_project,
            "repoPath": selected["repoPath"],
            "remote": remote,
            "reviewDirName": review_dir_name,
            **({"title": str(init["mrTitle"])} if init.get("mrTitle") else {}),
        }

    def _preflight_opencode(self, job_id: str, run_dir: Path, model: str = "") -> dict[str, Any]:
        opencode_bin = self._resolve_executable("opencode", "REVIEW_TASKS_OPENCODE_BIN")
        self.store.update_status(job_id, opencodeCliVersion=opencode.CLI_VERSION)
        version_output = self._preflight_command(job_id, [str(opencode_bin), "--version"], run_dir, "opencode")
        self.store.update_status(job_id, opencodeVersion=version_output.strip())
        try:
            version = opencode.validate_version(version_output)
        except ValueError as exc:
            raise PreflightError("preflight_failed", str(exc), details={
                "opencodeCliVersion": opencode.CLI_VERSION, "opencodeVersion": version_output.strip(),
            }) from exc
        self.store.update_status(job_id, opencodeVersion=version)
        help_text = self._preflight_command(job_id, [str(opencode_bin), "run", "--help"], run_dir, "opencode-run-help")
        missing = [flag for flag in opencode.required_run_flags(model) if flag not in help_text]
        if missing:
            raise PreflightError(
                "preflight_failed",
                f"OpenCode CLI capability preflight failed: opencode run --help is missing required flag(s): {', '.join(missing)}.",
                details={"missingFlags": missing},
            )
        auth_code, auth_text, stdout_path, stderr_path = self._preflight_probe(
            opencode.auth_argv(str(opencode_bin)),
            run_dir,
            "opencode-auth-list",
        )
        try:
            if auth_code != 0:
                raise ValueError("OpenCode auth list завершился ошибкой.")
            authenticated = opencode.has_auth(auth_text)
        except ValueError as exc:
            raise PreflightError("preflight_failed", str(exc), details={
                "stdoutPath": str(stdout_path), "stderrPath": str(stderr_path),
                "stderrTail": safe_tail(stderr_path),
            }) from exc
        if not authenticated and not has_opencode_provider_auth_env():
            raise PreflightError(
                "preflight_failed",
                "OpenCode: нет настроенных провайдеров. Выполните `opencode auth login` "
                "или задайте API key в окружении пользователя, под которым запущен local service.",
                details={
                    "stdoutPath": str(stdout_path),
                    "stderrPath": str(stderr_path),
                    "stdoutTail": safe_tail(stdout_path),
                    "stderrTail": safe_tail(stderr_path),
                    "authEnvVars": list(OPENCODE_AUTH_ENV_VARS),
                },
            )
        return {"opencodeBin": opencode_bin}

    def _post_init_mcp_preflight(
        self, job_id: str, task_dir: Path, run_dir: Path, *, mcp_mode: str = "required"
    ) -> bool:
        if mcp_mode == "off":
            return True
        registry_path = task_mcp_registry_path(task_dir)
        try:
            servers = load_mcp_registry(registry_path)
        except IdeAdapterError as exc:
            stderr = run_dir / "preflight.mcp-registry.stderr.log"
            stderr.parent.mkdir(parents=True, exist_ok=True)
            stderr.write_text(f"{exc}\n", encoding="utf-8", newline="\n")
            self._fail(
                job_id,
                "mcp_registry_invalid",
                str(exc),
                detail_status="preflight_failed",
                details={
                    "registryPath": str(registry_path),
                    "stderrPath": str(stderr),
                    "stderrTail": safe_tail(stderr),
                },
            )
            return False

        missing = [name for name in mcp_bearer_env_var_names(servers) if not os.environ.get(name, "").strip()]
        if missing:
            stderr = run_dir / "preflight.mcp-auth-env.stderr.log"
            stderr.parent.mkdir(parents=True, exist_ok=True)
            lines = [
                f"MCP auth env var '{name}' is missing or empty; runner will start but MCP bearer auth may fail."
                for name in missing
            ]
            stderr.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            status = self.store.read_status(job_id) or {}
            diagnostics = status.get("diagnostics") if isinstance(status.get("diagnostics"), list) else []
            self.store.update_status(
                job_id,
                diagnostics=unique_diagnostics([*diagnostics, *build_log_diagnostics(run_dir, ["mcp.auth.stderr"])]),
            )
            for name in missing:
                self._add_warning(
                    job_id,
                    "mcp_auth_env_missing",
                    f"MCP auth env var '{name}' is missing or empty; runner will start but MCP bearer auth may fail.",
                    source="mcp",
                )

        missing_url = [name for name in mcp_url_env_var_names(servers) if not os.environ.get(name, "").strip()]
        if missing_url:
            stderr = run_dir / "preflight.mcp-url-env.stderr.log"
            stderr.parent.mkdir(parents=True, exist_ok=True)
            lines = [
                f"MCP url env var '{name}' is not set or empty; runner cannot start with an invalid MCP server URL."
                for name in missing_url
            ]
            stderr.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            self._fail(
                job_id,
                "mcp_url_env_missing",
                f"MCP url env var(s) not set: {', '.join(missing_url)}",
                detail_status="preflight_failed",
                details={
                    "missingVars": missing_url,
                    "stderrPath": str(stderr),
                    "stderrTail": safe_tail(stderr),
                },
            )
            return False

        return True

    def _resolve_executable(self, command: str, env_var: str) -> str:
        resolved = resolve_executable(command, env_var)
        if resolved is None:
            raise PreflightError(
                "preflight_failed",
                f"Command not available: {command}",
                details={"envVar": env_var, "path": os.environ.get("PATH", "")},
            )
        return resolved

    def _preflight_command(self, job_id: str, argv: list[str], run_dir: Path, name: str) -> str:
        stdout = run_dir / f"preflight.{name}.stdout.log"
        stderr = run_dir / f"preflight.{name}.stderr.log"
        try:
            result = self.backend.run(
                argv,
                cwd=run_dir,
                env=controlled_env(),
                stdout_path=stdout,
                stderr_path=stderr,
                timeout=30,
            )
        except subprocess.TimeoutExpired as exc:
            raise PreflightError("preflight_failed", f"Preflight command timed out: {name}", details={
                "stdoutPath": str(stdout), "stderrPath": str(stderr),
            }) from exc
        except OSError as exc:
            raise PreflightError("preflight_failed", f"Command not available: {argv[0]}") from exc
        if result.returncode != 0:
            raise PreflightError(
                "preflight_failed",
                f"Preflight command failed: {' '.join(argv)}",
                details={"stderrPath": str(stderr), "stderrTail": safe_tail(stderr)},
            )
        return "\n".join(part for part in (read_text_safe(stdout), read_text_safe(stderr)) if part)

    def _preflight_probe(self, argv: list[str], run_dir: Path, name: str) -> tuple[int, str, Path, Path]:
        stdout = run_dir / f"preflight.{name}.stdout.log"
        stderr = run_dir / f"preflight.{name}.stderr.log"
        try:
            result = self.backend.run(
                argv,
                cwd=run_dir,
                env=controlled_env(),
                stdout_path=stdout,
                stderr_path=stderr,
                timeout=30,
            )
        except subprocess.TimeoutExpired as exc:
            raise PreflightError("preflight_failed", f"Preflight command timed out: {name}", details={
                "stdoutPath": str(stdout), "stderrPath": str(stderr),
            }) from exc
        except OSError:
            return 127, "", stdout, stderr
        return result.returncode, read_text_safe(stdout), stdout, stderr

    def _run_opencode(
        self,
        job_id: str,
        request: dict[str, Any],
        task_dir: Path,
        run_dir: Path,
        opencode_bin: str,
        model: str = "",
    ) -> None:
        self._check_cancel(job_id)
        stdout = run_dir / "opencode.stdout.log"
        stderr = run_dir / "opencode.stderr.log"
        argv = opencode.headless_argv(opencode_bin, model=model)
        _, applied = self._transition(job_id, "review_starting", opencodeArgv=argv)
        if not applied:
            return
        readable_log = OpenCodeReadableLog(stdout, stderr, run_dir / READABLE_LOG_FILENAME, executable=opencode_bin)
        readable_log.update()
        process = self.backend.start(argv, cwd=task_dir, env=controlled_env(), stdout_path=stdout, stderr_path=stderr)
        with self._processes_lock:
            self._processes[job_id] = process
        write_json(
            run_dir / "pid.json",
            {
                "jobId": job_id,
                "launcherPid": process.pid,
                "childPids": [],
                "commandMarker": f"opencode-review-task-{request['issueKey']}-{job_id}",
                "startedAt": now_iso(),
            },
        )
        self._transition(job_id, "review_running")
        started = time.monotonic()
        try:
            returncode = self._wait_process(job_id, process, run_dir, stdout, stderr, request["timeoutSec"], started,
                                            readable_log=readable_log)
        finally:
            with self._processes_lock:
                self._processes.pop(job_id, None)
        current_status = self.store.read_status(job_id) or {}
        if current_status.get("detailStatus") in _EXTERNALLY_FINALIZED_DETAIL_STATUSES:
            return
        if returncode != 0:
            self._fail(
                job_id,
                "review_failed",
                f"OpenCode exited with code {returncode}.",
                detail_status="review_failed",
                details={
                    "stderrPath": str(stderr),
                    "stderrTail": safe_tail(stderr),
                    "stdoutPath": str(stdout),
                    "stdoutTail": safe_tail(stdout),
                    "opencodeStderrTail": safe_tail(stderr),
                    "opencodeStdoutTail": safe_tail(stdout),
                },
            )
            return
        self._postprocess(job_id, request, task_dir, run_dir, readable_log)

    def _wait_process(
        self,
        job_id: str,
        process: ProcessLike,
        run_dir: Path,
        stdout: Path,
        stderr: Path,
        timeout_sec: int,
        started: float,
        *,
        readable_log: OpenCodeReadableLog | None = None,
    ) -> int:
        try:
            while True:
                self._check_cancel(job_id, process)
                returncode = process.poll()
                update_heartbeat(job_id, run_dir, process, stdout, stderr)
                if readable_log is not None:
                    readable_log.update()
                if returncode is not None:
                    return returncode
                if time.monotonic() - started > timeout_sec:
                    terminate_process_tree(process)
                    self._transition(
                        job_id, "timeout",
                        error={"code": "timeout", "message": "Review process exceeded timeoutSec."},
                    )
                    return 124
                time.sleep(self.poll_interval)
        finally:
            if readable_log is not None:
                readable_log.update(final=True)

    def _postprocess(
        self,
        job_id: str,
        request: dict[str, Any],
        task_dir: Path,
        run_dir: Path,
        readable_log: OpenCodeReadableLog | None = None,
    ) -> None:
        _, applied = self._transition(job_id, "postprocess_running")
        if not applied:
            return
        if not (run_dir / "opencode.stdout.log").exists():
            self._fail(job_id, "review_failed", "runner stdout log is missing.", detail_status="review_failed")
            return
        review_info = task_dir / "_review_info"
        yaml_paths = expand_review_result_inputs([review_info])
        if not yaml_paths:
            self._fail(job_id, "review_failed", "review_result.yaml is missing.", detail_status="review_failed")
            return
        report_path = find_report_path(task_dir, request["issueKey"])
        if report_path is None:
            self._fail(job_id, "review_failed", "Rendered Markdown report is missing.", detail_status="review_failed")
            return
        meta_path = review_info / "meta.txt"
        if not has_completed_result_status(read_text_safe(meta_path)):
            self._fail(job_id, "review_failed", "meta.txt is not marked as completed.", detail_status="review_failed")
            return
        status = self.store.read_status(job_id) or {}
        usage = collect_usage(
            run_dir / "opencode.stdout.log", run_dir / "opencode.stderr.log",
            readable_log.session_model if readable_log else None,
        )
        summary = build_summary(job_id, request["issueKey"], yaml_paths, report_path, status, usage["total"])
        with self._transition_lock:
            if not is_active_status(self.store.read_status(job_id)):
                return
            write_json(run_dir / "review_summary.json", summary)
            saved, completed = self._transition(
                job_id, "done",
                reportPath=str(report_path),
                reasoningPath=str(yaml_paths[0]),
                summary=summary,
                tokenUsage=summary.get("tokenUsage"),
                warnings=summary.get("warnings", []),
                error=None,
            )

            if not completed or not saved:
                return
            self.events.emit("review.usage", "WARN" if usage["partial"] else "INFO", **job_event_fields(saved), **usage)

        self.analytics.record(saved, usage, request.get("jira", {}).get("url"))

    def _check_cancel(self, job_id: str, process: ProcessLike | None = None) -> None:
        status = self.store.read_status(job_id)
        if status and (status.get("cancelRequested") or not is_active_status(status)):
            if process is not None:
                terminate_process_tree(process)
            raise PreflightError("cancelled", "Review job cancelled by user.")

    def _fail(
        self,
        job_id: str,
        code: str,
        message: str,
        *,
        detail_status: str,
        details: dict[str, Any] | None = None,
        diagnostic_entries: list[dict[str, Any] | None] | None = None,
    ) -> None:
        status = self.store.read_status(job_id)
        if status is None:
            return
        run_dir = Path(str(status.get("runDir") or self.store.jobs_dir / job_id))
        warnings = status.get("warnings") if isinstance(status.get("warnings"), list) else []
        error = {"code": code, "message": message}
        if details:
            error.update(
                {
                    key: value
                    for key, value in details.items()
                    if not key.casefold().endswith("tail")
                    and key not in {"stderrPath", "stdoutPath", "finalPath", "registryPath", "taskDir", "path"}
                }
            )
        feedback = build_feedback(code, detail_status=detail_status)
        supplied_entries = list(diagnostic_entries or ())
        reason_is_already_present = any(
            isinstance(entry, dict)
            and entry.get("kind") == "text"
            and entry.get("value") == message
            for entry in supplied_entries
        )
        normalized_reason = message.strip().casefold().rstrip(".!:;")
        reason_is_feedback = normalized_reason in {
            feedback["title"].strip().casefold().rstrip(".!:;"),
            feedback["message"].strip().casefold().rstrip(".!:;"),
        }
        if not reason_is_already_present and not reason_is_feedback:
            supplied_entries.append(
                diagnostic_entry(
                    "error.reason",
                    "Причина ошибки",
                    "text",
                    value=message,
                )
            )
        entries = build_detail_diagnostics(
            details,
            supplied_entries if diagnostic_entries is not None else [
                *self._diagnostics_for_status(run_dir, detail_status),
                *supplied_entries,
            ],
        )
        self._transition(
            job_id, detail_status,
            detail_text=DETAIL_TEXT.get(detail_status, message),
            error=error,
            feedback=feedback,
            warnings=warnings,
            diagnostics=entries,
        )

    @staticmethod
    def _diagnostics_for_status(run_dir: Path, detail_status: str) -> list[dict[str, Any]]:
        if detail_status == "init_failed":
            refs = ["init.stderr"]
        elif detail_status == "review_failed":
            refs = ["opencode.stderr", "opencode.stdout"]
        elif detail_status == "preflight_failed":
            refs = ["mcp.registry.stderr", "mcp.auth.stderr", "mcp.url.stderr"]
        else:
            refs = []
        return build_log_diagnostics(run_dir, refs)

    def _complete_already_done(
        self,
        job_id: str,
        request: dict[str, Any],
        task_dir: Path,
    ) -> None:
        report_path = find_report_path(task_dir, request["issueKey"])
        yaml_paths = expand_review_result_inputs([task_dir / "_review_info"])
        self._transition(
            job_id, "already_done",
            available_actions=actions_for(
                "already_done",
                report_available=report_path is not None,
                reasoning_available=bool(yaml_paths),
            ),
            taskDir=str(task_dir),
            reportPath=str(report_path) if report_path is not None else None,
            reasoningPath=str(yaml_paths[0]) if yaml_paths else None,
            feedback=build_feedback("already_done", detail_status="already_done"),
            diagnostics=[],
            error=None,
        )

    def _complete_expected_stop(self, job_id: str, code: str) -> None:
        self._transition(
            job_id, code,
            feedback=build_feedback(code, detail_status=code),
            diagnostics=[],
            error=None,
        )

    def _run_dir(self, job_id: str) -> Path:
        status = self.store.read_status(job_id)
        if status is None:
            return self.store.jobs_dir / job_id
        return Path(str(status["runDir"]))

    def _add_warning(self, job_id: str, code: str, message: str, *, source: str | None = None) -> None:
        status = self.store.read_status(job_id)
        if status is None:
            return
        warnings = status.get("warnings") if isinstance(status.get("warnings"), list) else []
        item: dict[str, str] = {"code": code, "message": message}
        if source:
            item["source"] = source
        if not any(existing.get("code") == code and existing.get("message") == message for existing in warnings if isinstance(existing, dict)):
            self.store.update_status(job_id, warnings=[*warnings, item])


def controlled_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("REVIEW_TASKS_SERVICE_TOKEN", None)
    env["PYTHONUTF8"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["NO_COLOR"] = "1"
    return env


def resolve_init_config(request: dict[str, Any], *, source_only: bool = False) -> dict[str, Any]:
    init = dict(request.get("init") or {})
    config = prefix_config.load_prefix_config(prefix_config.get_config_path())
    saved = config.get(request["projectKey"])
    if not isinstance(saved, dict):
        saved = {}
    try:
        validate_prefix_entry_ide(saved)
        issue_prefix = prefix_config.extract_prefix(request["issueKey"])
        if issue_prefix != request["projectKey"]:
            issue_entry = config.get(issue_prefix)
            if isinstance(issue_entry, dict):
                validate_prefix_entry_ide(issue_entry)
    except ApiError as exc:
        raise PreflightError("preflight_failed", f"OpenCode project config: {exc}") from exc
    opencode_model = ""
    if not source_only:
        try:
            opencode_model = normalize_opencode_model(saved.get("opencode_model", ""))
        except ApiError as exc:
            raise PreflightError("preflight_failed", f"OpenCode project config: {exc}") from exc
    saved_repositories = prefix_config.entry_repositories(saved)
    repo_path = init.get("repoPath") or prefix_config.repositories_to_api_value(saved_repositories)
    reviews_root = init.get("reviewsRoot") or saved.get("reviews_dir")
    branch = init.get("branch") or saved.get("branch") or "origin/master"
    remote = init.get("remote") or saved.get("remote") or "origin"
    missing = []
    if not prefix_config.split_repository_list(repo_path):
        missing.append("repoPath")
    if not source_only and not reviews_root:
        missing.append("reviewsRoot")
    if missing:
        raise PreflightError("config_missing", "Prefix config is missing required fields.", details={"missing": missing})
    return {
        "repoPath": str(repo_path),
        "reviewsRoot": str(reviews_root),
        "branch": str(branch),
        "remote": str(remote),
        "mcpMode": "required" if saved.get("mcp_enabled", True) else "off",
        "opencodeModel": opencode_model,
    }


def build_init_argv(
    request: dict[str, Any],
    *,
    resolved_init: dict[str, Any] | None = None,
    executable: str = "review-tasks",
    result_path: Path | None = None,
) -> list[str]:
    argv = [executable, "init", "-t", request["issueKey"], "--ide", "opencode"]
    argv.extend(["--mcp", (resolved_init or {}).get("mcpMode", "required")])
    init = dict(request.get("init") or {})
    if resolved_init is not None:
        for field in ("repoPath", "reviewsRoot", "branch", "remote", "reviewDirName", "configPath"):
            if field in resolved_init and resolved_init[field] is not None:
                init[field] = resolved_init[field]
    mapping = (
        ("repoPath", "-r"),
        ("reviewsRoot", "-d"),
        ("branch", "-b"),
        ("remote", "--remote"),
        ("mrId", "--mr"),
        ("reviewDirName", "--review-dir-name"),
        ("configPath", "--config"),
    )
    for field, flag in mapping:
        if field in init and init[field] is not None:
            value = str(init[field])
            if field == "repoPath":
                value = prefix_config.repositories_to_cli_arg(prefix_config.split_repository_list(value))
            argv.extend([flag, value])
    if init.get("mrFromTasks"):
        argv.append("--mr-from-tasks")
    source = request.get("source")
    if isinstance(source, dict) and source.get("mode") == "mr":
        identity = {key: source[key] for key in ("mode", "mrId", "gitlabInstanceId", "gitlabProjectPath")
                    if key in source}
        argv.extend(["--source-identity", json.dumps(identity, ensure_ascii=False, separators=(",", ":"))])
    for boundary in init.get("afterCommits", []):
        argv.extend(["--after-commit", boundary["repoPath"], boundary["sha"]])
    if request.get("force"):
        argv.append("--force")
    if request.get("userInstruction") is not None:
        argv.extend(["--user-instruction", str(request["userInstruction"])])
    if result_path is not None:
        argv.extend(["--result-path", str(result_path), "--result-schema-version", "3"])
    if os.name == "nt" and len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2 >= 32767:
        raise PreflightError("init_argv_too_long", "Init arguments exceed the Windows command-line limit.")
    return argv


REDACTED_ARGUMENT = "<redacted>"


def redact_init_argv(argv: list[str]) -> list[str]:
    """Return a diagnostic argv copy with user instruction values redacted."""
    result = list(argv)
    for index, item in enumerate(result[:-1]):
        if item == "--user-instruction":
            result[index + 1] = REDACTED_ARGUMENT
    return result


def task_mcp_registry_path(task_dir: Path) -> Path:
    return task_dir / ".review-tasks" / "mcp" / "registry.json"


def detect_task_dir(stdout_path: Path, issue_key: str, resolved_init: dict[str, Any]) -> Path:
    stdout_text = read_text_safe(stdout_path)
    matches = re.findall(r"(?m)^Каталог ревью:\s*(.+?)\s*$", stdout_text)
    if matches:
        return Path(matches[-1].strip()).resolve()
    return (Path(str(resolved_init["reviewsRoot"])) / str(resolved_init.get("reviewDirName") or sanitize_task(issue_key))).resolve()


def verify_init_artifacts(task_dir: Path, *, mcp_mode: str = "required") -> str | None:
    if not (task_dir / "AGENTS.md").is_file():
        return "Task AGENTS.md is missing."
    review_info = task_dir / "_review_info"
    if not (review_info / "meta.txt").is_file():
        return "_review_info/meta.txt is missing."
    staged_prompts = (
        "review_prompt_stage1.md",
        "review_prompt_stage2.md",
        "review_bsl.md",
    )
    for name in staged_prompts:
        if not (review_info / name).is_file():
            return f"Staged review artifact is missing: {name}."
    if (review_info / "review_prompt.md").is_file():
        return "Legacy review_prompt.md must not exist in staged catalogs."
    for path in review_info.glob("review_prompt_*.md"):
        if re.fullmatch(r"review_prompt_\d{3}\.md", path.name):
            return "Indexed review prompt files must not exist in staged catalogs."
    for path in review_info.glob("review_bsl*.md"):
        if path.name != "review_bsl.md" and re.fullmatch(r"review_bsl_\d{3}\.md", path.name):
            return "Indexed BSL artifacts must not exist in staged catalogs."
    if mcp_mode != "off" and not (task_dir / "opencode.json").is_file():
        return "Task opencode.json is missing."
    skill = Path(".agents/skills") / OPENCODE_REVIEW_COMMAND / "SKILL.md"
    for resource in (skill, *STAGE1_FILES, *OPENCODE_PLUGIN_FILES):
        if not (task_dir / resource).is_file():
            return f"Task {resource.as_posix()} is missing."
    return None


def find_report_path(task_dir: Path, issue_key: str) -> Path | None:
    preferred = task_dir / f"review-report-{task_to_kebab(issue_key)}.md"
    if preferred.is_file():
        return preferred
    reports = sorted(task_dir.glob("review-report-*.md"))
    return reports[0] if reports else None


def build_summary(
    job_id: str,
    issue_key: str,
    yaml_paths: list[Path],
    report_path: Path,
    status: dict[str, Any],
    token_usage: int | None,
) -> dict[str, Any]:
    documents = read_review_yaml_documents(yaml_paths)
    severity_counts = {"critical": 0, "important": 0, "desirable": 0}
    for doc in documents:
        for finding in doc.parsed.findings:
            if finding.self_check.decision != "keep" or finding.severity is None:
                continue
            severity = finding.severity
            severity_counts[severity] = severity_counts.get(severity, 0) + 1
    warnings = status.get("warnings") if isinstance(status.get("warnings"), list) else []
    return {
        "jobId": job_id,
        "issueKey": issue_key,
        "status": "done",
        "criticalCount": severity_counts["critical"],
        "majorCount": severity_counts["important"],
        "minorCount": severity_counts["desirable"],
        "hasBlockingIssues": severity_counts["critical"] > 0,
        "reportPath": str(report_path),
        "resultYamlPath": str(yaml_paths[0]) if yaml_paths else None,
        "startedAt": status.get("startedAt"),
        "finishedAt": now_iso(),
        "durationSec": status_to_popup(status).get("durationSec"),
        "tokenUsage": token_usage,
        "warnings": warnings,
    }


def has_opencode_provider_auth_env() -> bool:
    return any(os.environ.get(name, "").strip() for name in OPENCODE_AUTH_ENV_VARS)


def update_heartbeat(
    job_id: str,
    run_dir: Path,
    process: ProcessLike,
    stdout: Path,
    stderr: Path,
) -> None:
    observed = now_iso()
    last_write = None
    for path in (stdout, stderr):
        if path.exists():
            mtime = path.stat().st_mtime
            if last_write is None or mtime > last_write:
                last_write = mtime
    write_json(
        run_dir / "heartbeat.json",
        {
            "jobId": job_id,
            "observedAt": observed,
            "processAlive": process.poll() is None,
            "lastLogWriteAt": datetime_from_timestamp(last_write) if last_write else None,
            "stdoutBytes": stdout.stat().st_size if stdout.exists() else 0,
            "stderrBytes": stderr.stat().st_size if stderr.exists() else 0,
        },
    )


def datetime_from_timestamp(value: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(value))


def terminate_process_tree(process: ProcessLike) -> None:
    pid = getattr(process, "pid", None)
    if pid and sys.platform.startswith("win"):
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return
    group = getattr(process, "_review_tasks_process_group", None)
    if group is not None:
        try:
            os.killpg(group, signal.SIGTERM)
            time.sleep(0.2)
            os.killpg(group, signal.SIGKILL)
        except ProcessLookupError:
            pass
        return
    try:
        process.terminate()
    except Exception:
        pass
    time.sleep(0.2)
    try:
        if process.poll() is None:
            process.kill()
    except Exception:
        pass
