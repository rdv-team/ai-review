from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from review_tasks.review_init import prefix_config
from review_tasks.infrastructure.locks import ResourceBusyError, task_lock
from review_tasks.review_result import MemoryOperationError, ReportStateError, ReviewReportFeature
from review_tasks.review_result.history import list_report_versions, read_report_version, report_job_id, report_launch
from review_tasks.infrastructure.executables import resolve_executable
from review_tasks.integrations.opencode import CLI_VERSION

from . import completed_review
from .access import Participant
from .analytics import ReviewAnalytics
from .changes import has_comparison, read_changes
from .contracts import (
    ApiError,
    DETAIL_TEXT,
    DONE_DETAIL_STATUSES,
    api_error_response,
    has_runnable_opencode_context,
    identifies_opencode,
    normalize_issue_key,
    normalize_prefix_payload,
    is_active_status,
    normalize_review_request,
    normalize_timeout,
    normalize_commit_candidates_request,
    now_iso,
    package_version,
    parse_iso,
    prefix_entry_from_api,
    prefix_entry_to_api,
    status_to_popup,
    structured_error,
)
from .config_reload import ConfigWatcher, reload_operational_config
from .extension_update import extension_version
from .freshness import REVIEWED_STATUSES, ReviewSource, review_coverage, review_source
from .gitlab import (
    GitLabApiClient,
    GitLabProjectKey,
    list_git_remotes,
    parse_gitlab_mr_url as parse_gitlab_mr_url_ref,
    repository_id,
    resolve_git_remote,
    sanitize_git_remote_url,
    title_contains_issue_key,
    token_lookup,
)
from .job_events import job_event_fields, record_review_rejected
from .job_logs import JOB_LOG_BY_REF, JOB_LOG_SOURCES, build_log_diagnostics, readable_agent_log
from .orchestrator import (
    CommandBackend, JobOrchestrator, PreflightError, build_init_argv,
    resolve_init_config,
)
from .service_config import (
    SERVICE_CONFIG_FILENAME,
    CliServiceOverrides,
    EffectiveServiceConfig,
    resolve_effective_service_config,
)
from .process_liveness import check_review_process_liveness
from .scheduler import ReviewWorkerPool
from .service_events import ServiceEvents
from .storage import JobStore, read_json, safe_tail

_AGENT_ACTIVE_DETAIL_STATUSES = frozenset({"review_starting", "review_running"})
_CANCELLED_REPEAT_DETAIL_TEXT = "Повторный запуск отменен, показан последний завершенный отчет"


def _supports_agent_log_view(status: dict[str, Any]) -> bool:
    return status.get("detailStatus") in ("review_running", "done") and status.get("opencodeCliVersion") == "v2"


class LocalReviewService:
    def __init__(
        self,
        *,
        service_root: Path | None = None,
        backend: CommandBackend | None = None,
        start_worker: bool = True,
        poll_interval: float = 2.0,
        max_concurrent_reviews: int = 2,
        drain_timeout_sec: int = 60,
        cli_overrides: CliServiceOverrides | None = None,
        effective_config: EffectiveServiceConfig | None = None,
        gitlab_client: GitLabApiClient | None = None,
        memory_root: Path | None = None,
    ) -> None:
        if effective_config is None and service_root is not None:
            candidate_config = Path(service_root).expanduser().resolve() / SERVICE_CONFIG_FILENAME
            if candidate_config.exists():
                config_overrides = CliServiceOverrides(
                    service_root=Path(service_root).expanduser().resolve(),
                    config_path=candidate_config,
                )
                effective_config = resolve_effective_service_config(cli=config_overrides)
                cli_overrides = cli_overrides or config_overrides
        self.store = JobStore(service_root)
        self.events = ServiceEvents(self.store.root)
        self.analytics = ReviewAnalytics(self.store.root)
        self.report_feature = ReviewReportFeature(memory_root)
        self.cli_overrides = cli_overrides or CliServiceOverrides()
        self.effective_config = effective_config
        self.start_worker = start_worker
        self.max_concurrent_reviews = max(1, max_concurrent_reviews)
        self.drain_timeout_sec = max(0, drain_timeout_sec)
        self.gitlab_client = gitlab_client or GitLabApiClient()
        gitlab_instances = effective_config.gitlab_instances if effective_config is not None else ()
        self.orchestrator = JobOrchestrator(
            self.store,
            events=self.events,
            analytics=self.analytics,
            backend=backend,
            poll_interval=poll_interval,
            gitlab_instances=gitlab_instances,
        )
        self._state_lock = threading.RLock()
        self._prefix_config_lock = threading.Lock()
        self._reconcile_done = False
        self._shutting_down = False
        self._worker_pool: ReviewWorkerPool | None = None
        self._config_watcher: ConfigWatcher | None = None
        self._last_file_config: dict[str, Any] | None = None
        if start_worker:
            self._worker_pool = ReviewWorkerPool(
                self.orchestrator,
                self.max_concurrent_reviews,
                on_job_skipped=self._on_job_skipped,
                should_run=self._should_run_job,
            )
            self._worker_pool.start()

    def is_reconcile_done(self) -> bool:
        with self._state_lock:
            return self._reconcile_done

    def is_shutting_down(self) -> bool:
        with self._state_lock:
            return self._shutting_down

    def startup_reconcile(self, *, network_mode: bool = False) -> None:
        self.events.emit("service.started", version=package_version(), mode="remote" if network_mode else "local",
                         maxConcurrentReviews=self.max_concurrent_reviews)
        try:
            self._startup_reconcile()
        finally:
            with self._state_lock:
                self._reconcile_done = True

    def initiate_shutdown(self) -> None:
        with self._state_lock:
            self._shutting_down = True
        if self._worker_pool is not None:
            self._worker_pool.stop_accepting()

    def drain_and_stop_workers(self) -> None:
        if self._config_watcher is not None:
            self._config_watcher.stop()
        self._drain_in_flight_jobs(self.drain_timeout_sec)
        if self._worker_pool is not None:
            self._worker_pool.stop(wait_timeout_sec=min(5.0, float(self.drain_timeout_sec) + 1.0))

        self.events.emit("service.stopped", interrupted=self.orchestrator.shutdown_interruptions)

    def start_config_watcher(self) -> None:
        if self.effective_config is None:
            return
        self._config_watcher = ConfigWatcher(
            self,
            config_path=self.effective_config.config_path,
            interval_sec=self.effective_config.config_watch_interval_sec,
            enabled=self.effective_config.auto_reload,
        )
        self._config_watcher.start()

    def reload_config(self, trigger: str) -> dict[str, Any]:
        with self._state_lock:
            return reload_operational_config(self, trigger=trigger)

    def admin_reload(self) -> tuple[int, dict[str, Any]]:
        try:
            payload = self.reload_config("admin-reload")
        except ApiError as exc:
            return exc.status, api_error_response(exc)
        return 200, payload

    def health(self) -> tuple[int, dict[str, Any]]:
        return 200, {
            "ok": True,
            "service": "review-tasks-local-review",
            "version": package_version(),
            "extensionVersion": extension_version(),
            "available": True,
            "tokenRequired": True,
            "personalAccess": True,
            "shuttingDown": self.is_shutting_down(),
        }

    def ready(self) -> tuple[int, dict[str, Any]]:
        if not self.is_reconcile_done() or self.is_shutting_down():
            return 503, {
                "ready": False,
                "reconcileDone": self.is_reconcile_done(),
                "shuttingDown": self.is_shutting_down(),
            }
        return 200, {"ready": True}

    def get_analytics(self) -> tuple[int, dict[str, Any]]:
        runs = self.analytics.snapshot()
        if runs is None:
            return 503, structured_error("analytics_unavailable", "Не удалось прочитать аналитику.")
        memory_counts: dict[str, int | None] = {}
        for run in runs:
            issue_key = run["issueKey"]
            if issue_key in memory_counts:
                continue
            try:
                memory_counts[issue_key] = self.report_feature.count_task_memory(issue_key)
            except (MemoryOperationError, ResourceBusyError):
                memory_counts[issue_key] = None
        return 200, {"ok": True, "runs": runs, "memoryCountByIssue": memory_counts}

    def get_prefix_config(self, prefix: str) -> tuple[int, dict[str, Any]]:
        try:
            return 200, {"ok": True, "config": self._project_config(prefix)}
        except ApiError as exc:
            return exc.status, api_error_response(exc)

    def _project_config(self, prefix: str, *, required: bool = True) -> dict[str, Any]:
        normalized = prefix_config.extract_prefix(prefix)
        config = prefix_config.load_prefix_config(prefix_config.get_config_path())
        entry = config.get(normalized)
        if not isinstance(entry, dict):
            if not required:
                return {}
            raise ApiError(
                "config_missing", f"Prefix config is missing for {normalized}.",
                status=404, details={"prefix": normalized},
            )
        return prefix_entry_to_api(normalized, entry)

    def put_prefix_config(self, prefix: str, payload: Any) -> tuple[int, dict[str, Any]]:
        try:
            normalized = prefix_config.extract_prefix(prefix)
            api_config = normalize_prefix_payload(payload)
        except ApiError as exc:
            return exc.status, api_error_response(exc)
        new_entry = prefix_entry_from_api(api_config)
        config_path = prefix_config.get_config_path()
        with self._prefix_config_lock:
            try:
                try:
                    config = read_json(config_path)
                except FileNotFoundError:
                    config = {}
                if not isinstance(config, dict):
                    raise ValueError("Корневой JSON конфигурации префиксов должен быть объектом.")
                existing = config.get(normalized)
                if isinstance(existing, dict):
                    new_entry = {**existing, **new_entry}
                projected = prefix_entry_to_api(normalized, new_entry)
                config[normalized] = new_entry
                prefix_config.save_prefix_config(config_path, config)
            except ApiError as exc:
                return exc.status, api_error_response(exc)
            except (OSError, ValueError) as exc:
                return 500, structured_error("config_save_failed", str(exc))
        return 200, {"ok": True, "config": projected}

    def create_review(
        self, payload: Any, *, project_only: bool = False, user: Participant | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if user and not user.permissions.can_start_review:
            return 403, structured_error(
                "review_start_forbidden", "У вас нет права запускать ревью.",
            )
        try:
            if self.is_shutting_down():
                raise ApiError(
                    "service_shutting_down", "Service is shutting down and does not accept new reviews.",
                    status=503,
                )
            request = normalize_review_request(payload, project_only=project_only)
            self._validate_selected_mr_request(request)
            config = self._project_config(request["projectKey"], required=project_only)
            if project_only:
                request["timeoutSec"] = normalize_timeout(config.get("timeoutSec"))
            else:
                issue_prefix = prefix_config.extract_prefix(request["issueKey"])
                if issue_prefix != request["projectKey"]:
                    self._project_config(issue_prefix, required=False)
            build_init_argv(request)
        except ApiError as exc:
            if exc.status != 403:
                record_review_rejected(self.events, user, code=exc.code, http_status=exc.status)
            return exc.status, api_error_response(exc)
        except PreflightError as exc:
            record_review_rejected(self.events, user, code=exc.code, http_status=400)
            return 400, structured_error(exc.code, str(exc), details=exc.details)
        status, created = self.orchestrator.accept_job(request, actor=user)
        if not created:
            popup_status = status_to_popup(status)
            popup_status["detailStatus"] = "already_running"
            popup_status["detailText"] = "Ревью уже выполняется"
            popup_status["availableActions"] = ["cancel", "refresh"]
            if user:
                user.filter_actions(popup_status, status)
            popup_status["error"] = {
                "code": "already_running",
                "message": "An active review job already exists for this issue.",
                "jobId": status["jobId"],
            }
            return 409, {"ok": False, "jobId": status["jobId"], "status": popup_status}
        if self.start_worker and self._worker_pool is not None:
            self._worker_pool.enqueue(str(status["jobId"]))
        return 202, {"ok": True, "jobId": status["jobId"], "status": self._popup(status, user)}

    def _popup(self, status: dict[str, Any] | None, user: Participant | None, issue_key: str | None = None) -> dict[str, Any]:
        popup = status_to_popup(status, issue_key=issue_key)
        # Old jobs can still advertise actions that opened applications on the service host.
        popup["availableActions"] = [
            action for action in popup["availableActions"]
            if action not in {"open_agent_log", "open_review_bsl", "open_log", "view_agent_log"}
        ]
        if (popup["jobId"] and _supports_agent_log_view(status or {})
                and identifies_opencode(self.store.read_optional_request(popup["jobId"]))
                and readable_agent_log(popup["runDir"], check_only=True) is not None):
            popup["availableActions"].append("view_agent_log")
        popup["diagnostics"] = [
            entry for entry in popup["diagnostics"] if "logRef" not in entry or entry["logRef"] in JOB_LOG_BY_REF
        ]
        if user:
            user.filter_actions(popup, status)
        return popup

    def commit_candidates(
        self, payload: Any, *, project_only: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        from review_tasks.review_init.commit_source import project_commit_candidates, resolve_commit_sources

        try:
            request = normalize_commit_candidates_request(payload, project_only=project_only)
            self._validate_selected_mr_request(request)
            resolved = resolve_init_config(request, source_only=True)
            repositories = prefix_config.resolve_repository_entries(
                prefix_config.split_repository_list(resolved["repoPath"])
            )
            resolved["gitBin"] = resolve_executable("git", env_var="REVIEW_TASKS_GIT_BIN") or "git"
            selected = self.orchestrator.resolve_selected_mr_source(request, resolved, repositories)
            if selected is not None:
                repositories = [Path(selected["repoPath"])]
            init = request["init"]
            if init.get("mrId") and len(repositories) != 1:
                raise ApiError("invalid_request", "MR source requires one matched repository.")
            records = resolve_commit_sources(
                request["issueKey"], repositories, resolved["branch"], resolved["remote"],
                # Service init always passes the resolved branch through -b.
                True, mr_id=init.get("mrId"), refresh=request["refresh"],
            )
            groups = project_commit_candidates(records)
            source = selected or {
                "mode": "mr" if init.get("mrId") else "task",
                **({"mrId": init["mrId"]} if init.get("mrId") else {}),
                "repoPath": prefix_config.repositories_to_api_value([str(repo) for repo in repositories]),
                "branch": resolved["branch"], "remote": resolved["remote"],
            }
            return 200, {"ok": True, "issueKey": request["issueKey"], "source": source, "repositories": groups}
        except ApiError as exc:
            return exc.status, api_error_response(exc)
        except PreflightError as exc:
            return 400, structured_error(exc.code, str(exc), details=exc.details)
        except (OSError, ValueError, RuntimeError) as exc:
            return 400, structured_error("commit_candidates_failed", str(exc))

    def discover_merge_requests_by_issue(self, issue_key: str) -> tuple[int, dict[str, Any]]:
        try:
            normalized = normalize_issue_key(issue_key)
        except ApiError as exc:
            return exc.status, api_error_response(exc)
        instances = self._gitlab_instances()
        if not instances:
            return 200, self._discovery_error(normalized, "gitlab_instances_not_configured")

        prefix = prefix_config.extract_prefix(normalized)
        config = prefix_config.load_prefix_config(prefix_config.get_config_path())
        entry = config.get(prefix)
        if not isinstance(entry, dict):
            return 200, self._discovery_error(normalized, "prefix_config_missing", {"prefix": prefix})

        project_scope, diagnostics = self._discover_gitlab_project_scope(entry, instances)
        if not project_scope:
            return 200, self._discovery_error(
                normalized,
                "no_gitlab_remotes",
                {},
                diagnostics=diagnostics,
            )

        used_ids = {project.instance_id for project in project_scope}
        tokens, missing = token_lookup(instances, used_ids)
        if missing:
            return 200, self._discovery_error(
                normalized,
                "gitlab_token_missing",
                {"instances": missing},
                diagnostics=diagnostics,
            )

        candidates_by_key: dict[tuple[str, str, int], dict[str, Any]] = {}
        warnings: list[dict[str, Any]] = []
        successful_projects = 0
        instance_by_id = {instance.id: instance for instance in instances}
        for project in project_scope:
            instance = instance_by_id.get(project.instance_id)
            token = tokens.get(project.instance_id)
            if instance is None or not token:
                continue
            result = self.gitlab_client.fetch_project_merge_requests(
                instance=instance,
                token=token,
                project_path=project.project_path,
                issue_key=normalized,
            )
            if result.ok:
                successful_projects += 1
                for item in result.items:
                    candidate = self._candidate_from_gitlab_item(instance.id, project.project_path, normalized, item)
                    if candidate is not None:
                        key = (candidate["gitlabInstanceId"], candidate["gitlabProjectPath"], candidate["mrId"])
                        candidates_by_key[key] = candidate
            elif result.warning:
                warnings.append(result.warning)

        if successful_projects == 0 and warnings:
            return 200, self._discovery_error(
                normalized,
                "all_projects_failed",
                {},
                warnings=self._sorted_warnings(warnings),
                diagnostics=diagnostics,
            )

        candidates = sorted(
            candidates_by_key.values(),
            key=lambda item: (item["gitlabInstanceId"], item["gitlabProjectPath"], item["mrId"]),
        )
        return 200, {
            "ok": True,
            "issueKey": normalized,
            "state": "ok" if candidates else "empty",
            "candidates": candidates,
            "warnings": self._sorted_warnings(warnings),
        }

    def get_review_by_issue(
        self, issue_key: str, *, user: Participant | None = None,
    ) -> tuple[int, dict[str, Any]]:
        try:
            normalized = normalize_issue_key(issue_key)
        except ApiError as exc:
            return exc.status, api_error_response(exc)
        status = self.store.find_latest_by_issue(normalized)
        if user and status:
            user.require_job(status, normalized)
        status = self._project_issue_status(status, user=user)
        status = self._with_changes_action(status)
        popup = self._popup(status, user, normalized)
        if status and status.get("detailStatus") in DONE_DETAIL_STATUSES:
            severity, decisions = self._current_report_counts(status, user)
            if status["detailStatus"] == "already_done":
                popup["summary"] = {**popup["summary"], **severity}
            popup["decisionCounts"] = decisions
        return 200, {"ok": True, "status": popup}

    def _current_report_counts(
        self, status: dict[str, Any], user: Participant | None,
    ) -> tuple[dict[str, int], dict[str, int] | None]:
        try:
            task_dir, task = self._report_state_context(status)
            creator = self._current_report_creator(status, task_dir, user)
            if creator is None:
                return {}, None
        except (ReportStateError, OSError, ValueError, RuntimeError, TypeError):
            return {}, None
        summary = completed_review.read_summary(creator) if status["detailStatus"] == "already_done" else status["summary"]
        severity = completed_review.severity_counts(summary)
        if not severity:
            return {}, None
        decisions = self.report_feature.get_decision_counts(task_dir, task)
        # A repeated review may have replaced the report while we were reading it.
        if report_job_id(task_dir) != creator["jobId"]:
            return {}, None
        return severity, decisions

    def get_status(
        self, job_id: str, *, user: Participant | None = None,
    ) -> tuple[int, dict[str, Any]]:
        status = self.store.read_status(job_id)
        if status is None:
            return 404, structured_error("not_found", f"Unknown jobId: {job_id}")
        status = completed_review.project_status(self.store, status)
        return 200, {"ok": True, "status": self._popup(self._with_changes_action(status), user)}

    def get_freshness(self, status: dict[str, Any], user: Participant) -> tuple[int, dict[str, Any]]:
        result = {"ok": True, "jobId": status["jobId"], "newCommitCount": None,
                  "reviewedAt": None, "checkedAt": None, "repositories": []}
        try:
            creator = self._report_creator(status, user)
            if not creator:
                return 200, result
            finished = parse_iso(creator.get("finishedAt"))
            if finished and finished.tzinfo:
                result["reviewedAt"] = creator["finishedAt"]
            source = review_source(creator)
            if source is None:
                return 200, result
            coverage = review_coverage(self.store.review_history(creator, source))
            result["repositories"] = coverage.repositories()
            current = self._current_commits(creator, source)
            result["checkedAt"] = now_iso()
            result["newCommitCount"] = coverage.new_commit_count(current)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            # Missing history, changed configuration or a failed fetch cannot confirm freshness.
            pass
        return 200, result

    def _report_creator(self, status: dict[str, Any], user: Participant) -> dict[str, Any] | None:
        if status.get("detailStatus") == "cancelled":
            status = self._find_completed_fallback(status, user) or {}
        if status.get("detailStatus") not in DONE_DETAIL_STATUSES or not status.get("taskDir"):
            return None
        task_dir = Path(status["taskDir"])
        with task_lock(task_dir):
            return self._current_report_creator(status, task_dir, user)

    def _current_report_creator(
        self, status: dict[str, Any], task_dir: Path, user: Participant | None,
    ) -> dict[str, Any] | None:
        if not self._has_readable_path(status.get("reportPath")):
            return None
        job_id = report_job_id(task_dir)
        if not job_id or (status["detailStatus"] != "already_done" and job_id != status.get("jobId")):
            return None
        creator = status if job_id == status.get("jobId") else self.store.read_status(job_id)
        if (not creator or creator.get("jobId") != job_id or creator.get("detailStatus") not in REVIEWED_STATUSES
                or creator.get("issueKey") != status.get("issueKey")):
            return None
        if user:
            user.require_job(creator, status["issueKey"])
        if creator.get("taskDir") != status["taskDir"] or creator.get("reportPath") != status["reportPath"]:
            return None
        if status["detailStatus"] == "already_done":
            # A later forced review may have replaced the report in the same directory.
            created = parse_iso(creator.get("finishedAt"))
            reused = parse_iso(status.get("finishedAt"))
            if not created or not reused or created > reused:
                return None
        return creator

    def _current_commits(self, job: dict[str, Any], source: ReviewSource) -> dict[str, set[str]]:
        from review_tasks.review_init.commit_source import fresh_commit_shas

        config = resolve_init_config({"issueKey": job["issueKey"], "projectKey": job["projectKey"]}, source_only=True)
        if (config["branch"], config["remote"]) != (source.branch, source.remote):
            raise ValueError("Review branch or remote changed")
        paths = prefix_config.resolve_repository_entries(prefix_config.split_repository_list(config["repoPath"]))
        repositories = {}
        for path in paths:
            key = repository_id(path, source.remote, self._gitlab_instances())
            if source.mr_id and key not in source.repositories:
                continue
            if not key or key in repositories:
                raise ValueError("Ambiguous review repository")
            repositories[key] = path
        if repositories.keys() != source.repositories:
            raise ValueError("Review repositories changed")
        return {key: fresh_commit_shas(job["issueKey"], source.branch, source.remote, source.mr_id, cwd=path)
                for key, path in repositories.items()}

    def get_summary(self, job_id: str) -> tuple[int, dict[str, Any]]:
        status = self.store.read_status(job_id)
        if status is None:
            return 404, structured_error("not_found", f"Unknown jobId: {job_id}")
        if status.get("detailStatus") in REVIEWED_STATUSES:
            summary = completed_review.project_status(self.store, status)["summary"]
        else:
            summary = completed_review.read_summary(status)
        if summary is None:
            return 404, structured_error("summary_unavailable", "Machine-readable summary is unavailable.")
        return 200, {"ok": True, "summary": summary}

    def get_report(self, job_id: str) -> tuple[int, dict[str, Any]]:
        status = self.store.read_status(job_id)
        if status is None:
            return 404, structured_error("not_found", f"Unknown jobId: {job_id}")
        report_path = status.get("reportPath")
        if not isinstance(report_path, str) or not Path(report_path).exists():
            return 404, structured_error("report_unavailable", "Report is unavailable.")
        payload: dict[str, Any] = {"ok": True, "reportPath": report_path}
        issue_key = status.get("issueKey")
        if isinstance(issue_key, str) and issue_key.strip():
            payload["issueKey"] = issue_key.strip()
        task_dir = Path(report_path).parent
        try:
            task_dir, task = self._report_state_context(status)
            with task_lock(task_dir):
                payload["content"] = Path(report_path).read_text(encoding="utf-8")
                payload.update(report_launch(task_dir))
                payload["view"] = self.report_feature.get_report(task_dir, task)
                if self.report_feature.can_edit_suggestions(task_dir):
                    payload["canEditSuggestions"] = True
        except ReportStateError as exc:
            payload["view"] = None
            payload["viewError"] = {"code": exc.code, "message": str(exc)}
        except OSError as exc:
            payload["view"] = None
            payload["viewError"] = {"code": "report_state_unavailable", "message": str(exc)}
        if "content" not in payload:
            with task_lock(task_dir):
                payload["content"] = Path(report_path).read_text(encoding="utf-8")
                payload.update(report_launch(task_dir))
        return 200, payload

    def get_report_versions(self, job_id: str) -> tuple[int, dict[str, Any]]:
        status = self.store.read_status(job_id)
        if status is None:
            return 404, structured_error("not_found", f"Unknown jobId: {job_id}")
        try:
            task_dir, _task = self._report_state_context(status)
            versions = list_report_versions(task_dir)
            report_path = status.get("reportPath")
            current_available = isinstance(report_path, str) and Path(report_path).is_file()
            return 200, {"ok": True, "currentAvailable": current_available, "versions": versions}
        except ReportStateError as exc:
            return exc.status, exc.response()
        except (OSError, ValueError, RuntimeError) as exc:
            return 500, structured_error("report_archive_read_failed", str(exc))

    def get_report_version(self, job_id: str, version_id: str) -> tuple[int, dict[str, Any]]:
        status = self.store.read_status(job_id)
        if status is None:
            return 404, structured_error("not_found", f"Unknown jobId: {job_id}")
        try:
            task_dir, task = self._report_state_context(status)
            return 200, read_report_version(task_dir, task, version_id)
        except ReportStateError as exc:
            return exc.status, exc.response()
        except (OSError, ValueError, RuntimeError) as exc:
            return 500, structured_error("report_archive_read_failed", str(exc))

    @staticmethod
    def _report_state_context(status: dict[str, Any]) -> tuple[Path, str]:
        task_dir = status.get("taskDir")
        task = status.get("issueKey")
        if not isinstance(task_dir, str) or not task_dir.strip() or not isinstance(task, str) or not task.strip():
            raise ReportStateError(409, "report_state_unavailable", "Каталог или номер задачи недоступен.")
        return Path(task_dir).resolve(), task.strip()

    def get_report_state(self, job_id: str) -> tuple[int, dict[str, Any]]:
        status = self.store.read_status(job_id)
        if status is None:
            return 404, structured_error("not_found", f"Unknown jobId: {job_id}")
        try:
            task_dir, task = self._report_state_context(status)
            with task_lock(task_dir):
                return 200, self.report_feature.get_report_state(task_dir, task)
        except ReportStateError as exc:
            return exc.status, exc.response()
        except OSError as exc:
            return 409, structured_error("report_state_unavailable", str(exc))

    def put_report_state(self, job_id: str, payload: Any) -> tuple[int, dict[str, Any]]:
        status = self.store.read_status(job_id)
        if status is None:
            return 404, structured_error("not_found", f"Unknown jobId: {job_id}")
        try:
            task_dir, task = self._report_state_context(status)
            with task_lock(task_dir):
                return 200, self.report_feature.put_report_state(task_dir, task, payload)
        except ReportStateError as exc:
            return exc.status, exc.response()
        except OSError as exc:
            return 409, structured_error("report_state_unavailable", str(exc))

    def put_report_suggestion(self, job_id: str, payload: Any) -> tuple[int, dict[str, Any]]:
        status = self.store.read_status(job_id)
        if status is None:
            return 404, structured_error("not_found", f"Unknown jobId: {job_id}")
        try:
            task_dir, task = self._report_state_context(status)
            report_path = status.get("reportPath")
            if not isinstance(report_path, str) or not Path(report_path).is_file():
                raise ReportStateError(409, "report_state_unavailable", "Готовый отчёт недоступен.")
            with task_lock(task_dir):
                return 200, self.report_feature.put_report_suggestion(task_dir, task, Path(report_path), payload)
        except ReportStateError as exc:
            return exc.status, exc.response()
        except OSError as exc:
            return 500, structured_error("report_suggestion_write_failed", str(exc))

    def get_reasoning(self, job_id: str) -> tuple[int, dict[str, Any]]:
        status = self.store.read_status(job_id)
        if status is None:
            return 404, structured_error("not_found", f"Unknown jobId: {job_id}")
        reasoning_path = completed_review.resolve_reasoning_path(status)
        try:
            content = Path(reasoning_path).read_text(encoding="utf-8") if reasoning_path else None
        except (OSError, UnicodeError):
            content = None
        if content is None:
            return 404, structured_error("reasoning_unavailable", "Reasoning YAML is unavailable.")
        payload: dict[str, Any] = {"ok": True, "reasoningPath": reasoning_path, "content": content}
        issue_key = status.get("issueKey")
        if isinstance(issue_key, str) and issue_key.strip():
            payload["issueKey"] = issue_key.strip()
        return 200, payload

    def get_agent_log(self, status: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        job_id = status["jobId"]
        if not _supports_agent_log_view(status) or not identifies_opencode(self.store.read_optional_request(job_id)):
            return 409, structured_error("agent_log_inactive", "Для этого задания просмотр журнала недоступен.")
        content = readable_agent_log(status.get("runDir"))
        if content is None:
            return 404, structured_error("agent_log_unavailable", "Не удалось прочитать журнал агента.")
        return 200, {"ok": True, "jobId": job_id, "issueKey": status.get("issueKey"), "content": content}

    def _with_changes_action(self, status: dict[str, Any] | None) -> dict[str, Any] | None:
        if status is None:
            return None
        projected = dict(status)
        raw_actions = projected.get("availableActions")
        actions = [
            a for a in raw_actions if a not in ("open_changes", "view_changes")
        ] if isinstance(raw_actions, list) else []
        projected["availableActions"] = actions
        task_dir = projected.get("taskDir")
        if not isinstance(task_dir, str) or not task_dir.strip():
            return projected
        if has_comparison(Path(task_dir)):
            actions.append("view_changes")
        return projected

    def get_changes(self, status: dict[str, Any], file_id: str | None) -> tuple[int, dict[str, Any]]:
        task_dir = status.get("taskDir")
        if not isinstance(task_dir, str) or not task_dir.strip():
            return 404, structured_error("changes_unavailable", "Сравнение недоступно.")
        data = read_changes(Path(task_dir), file_id)
        return 200, {"ok": True, "issueKey": status.get("issueKey"), **data}

    def cancel(self, job_id: str, *, user: Participant | None = None) -> tuple[int, dict[str, Any]]:
        try:
            status = self.orchestrator.cancel(job_id, actor=user)
        except ApiError as exc:
            return exc.status, api_error_response(exc)
        if status is None:
            return 404, structured_error("not_found", f"Unknown jobId: {job_id}")
        return 200, {"ok": True, "status": self._popup(status, user)}

    def diagnostics(self, job_id: str) -> tuple[int, dict[str, Any]]:
        status = self.store.read_status(job_id)
        if status is None:
            return 404, structured_error("not_found", f"Unknown jobId: {job_id}")
        run_dir = Path(str(status.get("runDir") or ""))
        return 200, {
            "ok": True,
            "jobId": job_id,
            "runDir": str(run_dir),
            "initStderrTail": safe_tail(run_dir / "init.stderr.log"),
            "opencodeStderrTail": safe_tail(run_dir / "opencode.stderr.log"),
            "opencodeStdoutTail": safe_tail(run_dir / "opencode.stdout.log"),
            "opencodeArgv": status.get("opencodeArgv"),
            "opencodeCliVersion": CLI_VERSION,
            "opencodeVersion": status.get("opencodeVersion"),
            "entries": build_log_diagnostics(run_dir, [source.ref for source in JOB_LOG_SOURCES]),
        }

    @staticmethod
    def decode_json_body(raw: bytes) -> Any:
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _project_issue_status(self, latest: dict[str, Any] | None, *, user: Participant | None = None) -> dict[str, Any] | None:
        if latest is None:
            return None
        if latest.get("detailStatus") != "cancelled":
            return completed_review.project_status(self.store, latest)
        fallback = self._find_completed_fallback(latest, user)
        if fallback is None:
            return latest
        projected = completed_review.project_status(self.store, fallback)
        if not self._has_readable_path(projected.get("reportPath")):
            return latest
        projected["detailText"] = _CANCELLED_REPEAT_DETAIL_TEXT
        projected["latestAttempt"] = self._latest_attempt_payload(latest)
        return projected

    def _find_completed_fallback(self, latest: dict[str, Any], user: Participant | None) -> dict[str, Any] | None:
        issue_key = latest.get("issueKey")
        if not isinstance(issue_key, str) or not issue_key:
            return None
        prefix = prefix_config.extract_prefix(issue_key)
        candidates = [
            status for status in self.store.iter_statuses()
            if (not user or status.get("projectKey", prefix) == prefix)
            and self._is_completed_fallback_candidate(status, latest)
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda item: str(item.get("finishedAt") or item.get("updatedAt") or item.get("startedAt") or ""))

    def _is_completed_fallback_candidate(self, candidate: dict[str, Any], latest: dict[str, Any]) -> bool:
        if candidate.get("jobId") == latest.get("jobId"):
            return False
        if candidate.get("issueKey") != latest.get("issueKey"):
            return False
        if candidate.get("detailStatus") not in DONE_DETAIL_STATUSES:
            return False
        if not self._same_review_target(candidate, latest):
            return False
        return self._has_readable_path(candidate.get("reportPath"))

    def _same_review_target(self, candidate: dict[str, Any], latest: dict[str, Any]) -> bool:
        if self._selected_mr_identity(candidate) != self._selected_mr_identity(latest):
            return False
        candidate_scope = self._commit_scope_identity(candidate)
        latest_scope = self._commit_scope_identity(latest)
        return candidate_scope is not None and candidate_scope == latest_scope

    def _commit_scope_identity(self, status: dict[str, Any]) -> tuple[Any, ...] | None:
        request: dict[str, Any] = {}
        job_id = status.get("jobId")
        if isinstance(job_id, str) and job_id:
            try:
                request = self.store.read_request(job_id)
            except (OSError, ValueError):
                pass
        selection = status.get("commitSelection") or request.get("commitSelection")
        boundaries = status.get("afterCommits") or (request.get("init") or {}).get("afterCommits")
        # A new already_done job points at an unchanged report, whose scope
        # cannot be inferred from this job's requested boundaries. Legacy jobs
        # lack the scope field and retain the historical full-review behavior.
        if status.get("detailStatus") == "already_done" and "commitSelection" in status and selection is None:
            return None
        if not boundaries and not (isinstance(selection, dict) and selection.get("mode") == "after"):
            return ("all",)
        if not isinstance(selection, dict) or selection.get("mode") != "after":
            return None
        try:
            from review_tasks.review_init.commit_source import normalize_after_commits, normalize_repository_path, validate_commit_sha

            requested = boundaries or selection["boundaries"]
            boundary_map = normalize_after_commits([(item["repoPath"], item["sha"]) for item in requested], Path.cwd())
            actual_boundaries = normalize_after_commits(
                [(item["repoPath"], item["sha"]) for item in selection["boundaries"]], Path.cwd()
            )
            if not boundary_map or boundary_map != actual_boundaries:
                return None
            repos = []
            for repo in selection["repositories"]:
                path = normalize_repository_path(repo["repoPath"])
                target = validate_commit_sha(repo["target"]) if repo["target"] else ""
                commits = tuple(sorted(validate_commit_sha(sha) for sha in repo["commits"]))
                if (commits and not target) or len(set(commits)) != len(commits):
                    return None
                repos.append((path, target, commits))
            if not repos or len({repo[0] for repo in repos}) != len(repos):
                return None
            return ("after", tuple(sorted(boundary_map.items())), tuple(sorted(repos)))
        except (ValueError, TypeError, KeyError, AttributeError):
            return None

    def _selected_mr_identity(self, status: dict[str, Any]) -> tuple[str | None, int, str] | None:
        identity = self._selected_mr_identity_from_mapping(status.get("source"))
        if identity is None and isinstance(status.get("commitSelection"), dict):
            identity = self._selected_mr_identity_from_mapping(status["commitSelection"].get("source"))
        if identity is not None:
            return identity
        job_id = status.get("jobId")
        if not isinstance(job_id, str) or not job_id:
            return None
        try:
            request = self.store.read_request(job_id)
        except (OSError, json.JSONDecodeError):
            return None
        return self._selected_mr_identity_from_mapping(request.get("source")) or self._selected_mr_identity_from_mapping(request.get("init"))

    @staticmethod
    def _selected_mr_identity_from_mapping(value: Any) -> tuple[str | None, int, str] | None:
        if not isinstance(value, dict):
            return None
        mr_id = value.get("mrId")
        gitlab_project_path = value.get("gitlabProjectPath")
        gitlab_instance_id = value.get("gitlabInstanceId")
        if not isinstance(mr_id, int) or isinstance(mr_id, bool) or mr_id <= 0:
            return None
        if not isinstance(gitlab_project_path, str) or not gitlab_project_path.strip():
            return None
        instance_id = gitlab_instance_id.strip() if isinstance(gitlab_instance_id, str) and gitlab_instance_id.strip() else None
        return instance_id, mr_id, gitlab_project_path.strip().lower()

    def _validate_selected_mr_request(self, request: dict[str, Any]) -> None:
        init = request.get("init") if isinstance(request.get("init"), dict) else {}
        if not init.get("mrId") or init.get("mrFromTasks"):
            return
        instances = self._gitlab_instances()
        if not instances:
            return
        instance_id = init.get("gitlabInstanceId")
        if not isinstance(instance_id, str) or not instance_id.strip():
            raise ApiError(
                "invalid_request",
                "init.gitlabInstanceId is required when GitLab instances are configured.",
                details={"field": "init.gitlabInstanceId"},
            )
        if instance_id not in {instance.id for instance in instances}:
            raise ApiError(
                "invalid_request",
                "init.gitlabInstanceId must match a configured GitLab instance.",
                details={"gitlabInstanceId": instance_id},
            )
        mr_url = init.get("mrUrl")
        project_path = init.get("gitlabProjectPath")
        if not isinstance(mr_url, str) or not isinstance(project_path, str):
            raise ApiError(
                "invalid_request",
                "init.mrUrl and init.gitlabProjectPath are required for selected MR review.",
            )
        parsed = parse_gitlab_mr_url_ref(mr_url, instances)
        if parsed is None:
            raise ApiError(
                "invalid_request",
                "init.mrUrl must match a configured GitLab instance.",
                details={"mrUrl": mr_url},
            )
        if parsed.instance_id != instance_id or parsed.project_path != project_path or parsed.mr_id != init["mrId"]:
            raise ApiError(
                "invalid_request",
                "Selected MR identity must match init.gitlabInstanceId, init.gitlabProjectPath and init.mrId.",
                details={
                    "gitlabInstanceId": instance_id,
                    "mrUrlInstanceId": parsed.instance_id,
                    "gitlabProjectPath": project_path,
                    "mrUrlProjectPath": parsed.project_path,
                    "mrId": init["mrId"],
                    "mrUrlMrId": parsed.mr_id,
                },
            )

    def _gitlab_instances(self):
        if self.effective_config is None:
            return ()
        return self.effective_config.gitlab_instances

    def _discover_gitlab_project_scope(self, entry: dict[str, Any], instances: tuple[Any, ...]) -> tuple[list[GitLabProjectKey], dict[str, Any]]:
        repositories = prefix_config.entry_repositories(entry)
        remote = str(entry.get("remote") or "origin")
        diagnostics: dict[str, Any] = {
            "selectedRemote": remote,
            "configuredInstances": [
                {"id": instance.id, "host": instance.host, "port": instance.port}
                for instance in instances
            ],
            "repositories": [],
        }
        try:
            expanded = prefix_config.resolve_repository_entries(repositories)
        except prefix_config.RepositoryDiscoveryError as exc:
            diagnostics["repositories"].append({"inspectionError": {"message": str(exc)}})
            return [], diagnostics

        by_key: dict[tuple[str, str], GitLabProjectKey] = {}
        for repo_path in expanded:
            lookup = resolve_git_remote(repo_path, remote, instances)
            if lookup.error is not None:
                diagnostics["repositories"].append(
                    self._remote_discovery_diagnostic(repo_path, remote, lookup, instances)
                )
                continue
            resolved = lookup.resolution
            if resolved is None or resolved.ref is None:
                diagnostics["repositories"].append(
                    self._remote_discovery_diagnostic(repo_path, remote, lookup, instances)
                )
                continue
            key = (resolved.ref.instance_id, resolved.ref.project_path)
            by_key[key] = GitLabProjectKey(instance_id=resolved.ref.instance_id, project_path=resolved.ref.project_path)
        return sorted(by_key.values(), key=lambda item: (item.instance_id, item.project_path)), diagnostics

    def _remote_discovery_diagnostic(
        self,
        repo_path: Path,
        selected_remote: str,
        lookup: Any,
        instances: tuple[Any, ...],
    ) -> dict[str, Any]:
        resolution = lookup.resolution
        if lookup.error is not None:
            return {
                "repoPath": str(repo_path),
                "selectedRemote": {
                    "name": selected_remote,
                    "reason": "missing_remote",
                },
                "alternativeRemotes": self._gitlab_remote_alternatives(repo_path, selected_remote, instances)[0],
            }
        params = resolution.params if resolution is not None and isinstance(resolution.params, dict) else {}
        selected: dict[str, Any] = {
            "name": selected_remote,
            "remoteUrl": sanitize_git_remote_url(lookup.remote_url),
            "reason": resolution.reason if resolution is not None else "empty_remote",
        }
        host = params.get("host")
        if isinstance(host, str) and host:
            selected["host"] = host
        alternatives, alternatives_error = self._gitlab_remote_alternatives(repo_path, selected_remote, instances)
        result: dict[str, Any] = {
            "repoPath": str(repo_path),
            "selectedRemote": selected,
        }
        if alternatives:
            result["alternativeRemotes"] = alternatives
        if alternatives_error is not None:
            result["alternativesInspectionError"] = {"message": alternatives_error}
        return result

    @staticmethod
    def _gitlab_remote_alternatives(
        repo_path: Path,
        selected_remote: str,
        instances: tuple[Any, ...],
    ) -> tuple[list[dict[str, str]], str | None]:
        remote_names, error = list_git_remotes(repo_path)
        if error is not None:
            return [], error
        alternatives: list[dict[str, str]] = []
        for remote_name in remote_names:
            if remote_name == selected_remote:
                continue
            lookup = resolve_git_remote(repo_path, remote_name, instances)
            if lookup.error is not None or lookup.resolution is None or lookup.resolution.ref is None:
                continue
            ref = lookup.resolution.ref
            alternatives.append(
                {
                    "name": remote_name,
                    "remoteUrl": sanitize_git_remote_url(lookup.remote_url),
                    "gitlabInstanceId": ref.instance_id,
                    "gitlabProjectPath": ref.project_path,
                }
            )
        return alternatives, None

    @staticmethod
    def _candidate_from_gitlab_item(
        instance_id: str,
        project_path: str,
        issue_key: str,
        item: dict[str, Any],
    ) -> dict[str, Any] | None:
        mr_id = item.get("iid")
        if not isinstance(mr_id, int) or isinstance(mr_id, bool) or mr_id <= 0:
            return None
        state = item.get("state")
        if isinstance(state, str) and state and state.lower() != "opened":
            return None
        title = str(item.get("title") or "")
        if not title_contains_issue_key(title, issue_key):
            return None
        mr_url = item.get("web_url")
        if not isinstance(mr_url, str) or not mr_url.strip():
            return None
        slug = project_path.rsplit("/", 1)[-1]
        return {
            "gitlabInstanceId": instance_id,
            "mrId": mr_id,
            "mrUrl": mr_url.strip(),
            "gitlabProjectPath": project_path,
            "title": title,
            "label": f"{slug} !{mr_id}",
        }

    @staticmethod
    def _sorted_warnings(warnings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            warnings,
            key=lambda item: (
                str((item.get("params") or {}).get("instanceId") or ""),
                str((item.get("params") or {}).get("projectPath") or ""),
                str(item.get("code") or ""),
            ),
        )

    @staticmethod
    def _discovery_error(
        issue_key: str,
        code: str,
        params: dict[str, Any] | None = None,
        *,
        warnings: list[dict[str, Any]] | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        error: dict[str, Any] = {"code": code, "params": params or {}}
        if diagnostics:
            error["diagnostics"] = diagnostics
        return {
            "ok": False,
            "issueKey": issue_key,
            "state": "error",
            "candidates": [],
            "error": error,
            "warnings": warnings or [],
        }

    @staticmethod
    def _latest_attempt_payload(status: dict[str, Any]) -> dict[str, Any]:
        detail_status = str(status.get("detailStatus") or status.get("status") or "")
        return {
            "jobId": status.get("jobId"),
            "detailStatus": detail_status,
            "detailText": str(status.get("detailText") or DETAIL_TEXT.get(detail_status, detail_status)),
            "updatedAt": status.get("updatedAt"),
        }

    @staticmethod
    def _has_readable_path(value: Any) -> bool:
        return isinstance(value, str) and bool(value) and Path(value).is_file()

    def _startup_reconcile(self) -> None:
        if not self.start_worker:
            return
        for status in self.store.iter_active_statuses():
            job_id = str(status.get("jobId") or "")
            if not job_id:
                continue
            if not has_runnable_opencode_context(self.store.read_optional_request(job_id)):
                self._mark_interrupted(job_id, "Persisted request does not identify a supported OpenCode run.")
                continue
            detail_status = str(status.get("detailStatus") or status.get("status") or "")
            if detail_status == "queued":
                self.events.emit("service.recovery", decision="requeued", **job_event_fields(status))
                if self._worker_pool is not None:
                    self._worker_pool.enqueue(job_id)
                continue
            run_dir = Path(str(status.get("runDir") or ""))
            pid_path = run_dir / "pid.json"
            if detail_status in _AGENT_ACTIVE_DETAIL_STATUSES and pid_path.exists():
                try:
                    pid_data = read_json(pid_path)
                except (OSError, json.JSONDecodeError):
                    self._mark_interrupted(job_id, "pid.json unreadable during startup reconcile")
                    continue
                alive, reason = check_review_process_liveness(pid_data)
                if alive:
                    self.events.emit("service.recovery", decision="reattached", **job_event_fields(status))
                    self.orchestrator.mark_for_reattach(job_id)
                    if self._worker_pool is not None:
                        self._worker_pool.enqueue(job_id)
                    continue
                self._mark_interrupted(job_id, reason)
                continue
            self._mark_interrupted(
                job_id,
                "review process did not survive service restart",
            )

    def _mark_interrupted(self, job_id: str, reason: str) -> None:
        status = self.store.read_status(job_id)
        if status is None:
            return
        self.events.emit("service.recovery", "WARN", decision="interrupted", **job_event_fields(status))
        self.orchestrator.interrupt_job(job_id, reason, reason="service_restart")

    def _on_job_skipped(self, job_id: str) -> None:
        self._interrupt_on_shutdown(job_id, "service shutting down before job start")

    def _interrupt_on_shutdown(self, job_id: str, message: str) -> None:
        try:
            self.orchestrator.interrupt_job(job_id, message, reason="service_shutdown")
        except (OSError, ValueError):
            # Continue stopping the other jobs even if this status cannot be saved.
            pass

    def _should_run_job(self, job_id: str) -> bool:
        status = self.store.read_status(job_id)
        if not is_active_status(status):
            return False
        return not bool(status.get("cancelRequested"))

    def _drain_in_flight_jobs(self, timeout_sec: int) -> None:
        if self._worker_pool is None:
            return
        drained = self._worker_pool.wait_for_idle(float(timeout_sec))
        if drained:
            return
        running_ids = self._worker_pool.running_job_ids()
        tracked_ids = self.orchestrator.tracked_job_ids()
        for job_id in sorted(running_ids | tracked_ids):
            self._interrupt_on_shutdown(job_id, f"service shutdown drain exceeded {timeout_sec}s")
