from __future__ import annotations

import argparse
import json
import re
import signal
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .access import authenticate, change_user, list_users, load_users, require_manager
from .config_cli import ServiceArgumentParser
from .contracts import ApiError, api_error_response, is_loopback_address, require_object, structured_error
from .discussion_mcp import handle_mcp
from .extension_update import extension_archive
from .job_events import record_access_denied, record_review_rejected
from .service import LocalReviewService
from .service_config import (
    apply_effective_config_env,
    load_service_config,
    cli_overrides_from_args,
    resolve_effective_service_config,
)

_MCP_MAX_BODY = 64 * 1024


def _network_mode(host: str) -> bool:
    try:
        return host.lower() != "localhost" and not IPv4Address(host).is_loopback
    except ValueError as exc:
        raise ValueError("Задайте IPv4-адрес или localhost в host.") from exc


class LocalReviewHttpServer(ThreadingHTTPServer):
    service: LocalReviewService

    def __init__(
        self,
        server_address: tuple[str, int],
        service: LocalReviewService | None = None,
        *,
        users_file: Path | None = None,
    ) -> None:
        self.network_mode = _network_mode(server_address[0])
        if users_file is None and service is not None and service.effective_config is not None:
            users_file = service.effective_config.users_file
        if users_file is None:
            raise ValueError("Укажите usersFile в service.json.")
        load_users(users_file)
        self.users_file = users_file
        if service is not None:
            self.service = service
        super().__init__(server_address, LocalReviewHandler)


class LocalReviewHandler(BaseHTTPRequestHandler):
    server: LocalReviewHttpServer
    _body_read = False

    def do_OPTIONS(self) -> None:
        self._send(204, {})

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def log_message(self, format: str, *args: object) -> None:
        return

    def _dispatch(self, method: str) -> None:
        parts = [unquote(part) for part in urlparse(self.path).path.strip("/").split("/") if part]
        self.user = None
        self.cancel_target = None
        try:
            if not self._trusted_request(method, parts):
                raise ApiError("forbidden", "Доступ к маршруту сервиса запрещён.", status=403)
            status, body = self._route(method, parts)
        except ApiError as exc:
            status, body = exc.status, api_error_response(exc)
            self._record_refusal(method, parts, status, exc.code)
        except (json.JSONDecodeError, UnicodeDecodeError):
            status, body = 400, structured_error("invalid_json", "Некорректный JSON.")
            self._record_refusal(method, parts, status, "invalid_json")
        else:
            # The service records its own rejected submissions. Access denials belong to HTTP.
            if status == 403 and isinstance(body, dict):
                self._record_refusal(method, parts, status, body["error"]["code"])
        self._send(status, body)

    def _record_refusal(self, method: str, parts: list[str], status: int, code: str) -> None:
        match method, parts:
            case "POST", ["reviews"]:
                operation = "review.start"
            case "POST", ["reviews", _, "cancel"]:
                operation = "review.cancel"
            case "GET", ["admin", "events"]:
                operation = "events.read"
            case _:
                return
        events = self.server.service.events
        if status == 403 or code == "users_unavailable":
            record_access_denied(
                events, self.user, operation=operation, code=code,
                http_status=status, job=self.cancel_target,
            )
        elif operation == "review.start":
            record_review_rejected(events, self.user, code=code, http_status=status)

    def _route(self, method: str, parts: list[str]) -> tuple[int, dict[str, Any] | bytes]:
        service = self.server.service
        if method == "GET" and parts == ["health"]:
            status, health = service.health()
            mode = "remote" if self.server.network_mode else "local"
            return status, {**health, "deploymentMode": mode, "discussionMcp": True}
        if method == "GET" and parts == ["ready"]:
            return service.ready()
        tokens = self.headers.get_all("X-Review-Tasks-Token", [])
        if parts[:2] == ["admin", "users"]:
            path = self.server.users_file
            if method == "GET" and len(parts) == 2 and not urlparse(self.path).query:
                return 200, {"ok": True, **list_users(path, tokens)}
            require_manager(authenticate(path, tokens))
            if urlparse(self.path).query:
                raise ApiError("invalid_request", "Параметры адреса не поддерживаются.")
            if method == "POST" and parts == ["admin", "users", "token"]:
                return 200, {"ok": True, **change_user(path, tokens, "rotate", self._json_body())}
            if len(parts) == 2 and method in ("POST", "PUT"):
                action = "create" if method == "POST" else "update"
                return 200, {"ok": True, **change_user(path, tokens, action, self._json_body())}
            raise ApiError("not_found", "Операция не найдена.", status=404)
        user = self.user = authenticate(self.server.users_file, tokens)
        if method == "GET" and parts == ["me"]:
            return 200, {
                "ok": True,
                "name": user.name,
                "projects": sorted(set(user.projects)),
                **user.permissions.model_dump(by_alias=True),
            }
        if method == "GET" and parts == ["admin", "analytics"]:
            if not user.permissions.can_view_analytics:
                raise ApiError("forbidden", "Аналитика доступна только суперпользователю.", status=403)
            address = urlparse(self.path)
            if address.query or address.params:
                raise ApiError("invalid_request", "Параметры адреса не поддерживаются.")
            return service.get_analytics()
        if method == "GET" and parts == ["admin", "events"]:
            if not user.permissions.can_view_service_events:
                raise ApiError("forbidden", "Журнал доступен только суперпользователю.", status=403)
            query = urlparse(self.path).query
            if query and not re.fullmatch(r"archive=[0-5]", query):
                raise ApiError("invalid_request", "Выберите текущий журнал или архив от 1 до 5.")
            archive = int(query[-1]) if query else 0
            snapshot = service.events.snapshot(archive)
            if snapshot.content is None:
                details = {"availableArchives": snapshot.available_archives}
                if snapshot.missing:
                    raise ApiError("event_log_not_found", "Архив не найден.", status=404, details=details)
                raise ApiError("event_log_unavailable", "Не удалось прочитать журнал.", status=503, details=details)
            return 200, {
                "ok": True, "archive": archive,
                "availableArchives": snapshot.available_archives, "content": snapshot.content,
            }
        if parts == ["mcp"]:
            if method != "POST":
                return 405, structured_error("method_not_allowed", "Для MCP используйте POST.")
            lengths = self.headers.get_all("Content-Length", [])
            if "Transfer-Encoding" in self.headers or len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
                return 400, structured_error("invalid_request", "Требуется один корректный Content-Length.")
            length = lengths[0].lstrip("0") or "0"
            if len(length) > len(str(_MCP_MAX_BODY)) or int(length) > _MCP_MAX_BODY:
                return 413, structured_error("payload_too_large", "Размер запроса MCP превышает 64 КиБ.")
            return handle_mcp(service, user, self._json_body(int(length)))
        if method == "GET" and parts == ["extension", "download"]:
            return 200, extension_archive()
        if method == "POST" and parts == ["admin", "reload"]:
            if not user.permissions.can_reload_service:
                return 403, structured_error("forbidden", "Требуются права администратора.")
            return service.admin_reload()
        if len(parts) == 2 and parts[0] == "prefix-config":
            if method == "GET":
                user.require_project(parts[1])
                return service.get_prefix_config(parts[1])
            if method == "PUT":
                if not user.permissions.can_edit_project_config:
                    return 403, structured_error("project_config_read_only", "Проект настраивает администратор сервиса.")
                return service.put_prefix_config(parts[1], self._json_body())
        if method == "POST" and parts in (["reviews"], ["reviews", "commit-candidates"]):
            payload = self._json_body()
            user.require_issue(require_object(payload).get("issueKey"))
            if len(parts) == 1:
                return service.create_review(payload, project_only=True, user=user)
            return service.commit_candidates(payload, project_only=True)
        if method == "GET" and len(parts) == 3 and parts[:2] == ["reviews", "by-issue"]:
            user.require_issue(parts[2])
            return service.get_review_by_issue(parts[2], user=user)
        if method == "GET" and len(parts) == 4 and parts[:3] == ["gitlab", "merge-requests", "by-issue"]:
            user.require_issue(parts[3])
            return service.discover_merge_requests_by_issue(parts[3])
        # All remaining routes address a stored job. Reject unclassified resources.
        if len(parts) not in (3, 4) or parts[0] != "reviews":
            return 404, structured_error("not_found", "Endpoint not found.")
        job_id, action = parts[1], parts[2]
        viewing_changes = method == "GET" and action == "changes"
        viewing_agent_log = method == "GET" and action == "agent-log" and len(parts) == 3
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", job_id):
            return 404, structured_error("not_found", "Задание не найдено.")
        status = service.store.read_status(job_id)
        if status is None or status.get("jobId") != job_id:
            return 404, structured_error("not_found", "Задание не найдено.")
        if method == "POST" and action == "cancel":
            self.cancel_target = status
        user.require_job(status)
        if viewing_changes:
            return service.get_changes(status, parts[3] if len(parts) == 4 else None)
        if viewing_agent_log:
            return service.get_agent_log(status)
        if method == "GET" and len(parts) == 4 and action == "report-versions":
            return service.get_report_version(job_id, parts[3])
        if len(parts) == 3:
            if method == "POST" and action == "freshness":
                return service.get_freshness(status, user)
            if method == "GET" and action == "status":
                return service.get_status(job_id, user=user)
            if method == "GET" and action == "summary":
                return service.get_summary(job_id)
            if method == "GET" and action == "report":
                return service.get_report(job_id)
            if method == "GET" and action == "report-versions":
                return service.get_report_versions(job_id)
            if method == "PUT" and action == "report-suggestion":
                return service.put_report_suggestion(job_id, self._json_body())
            if action == "report-state":
                if method == "GET":
                    return service.get_report_state(job_id)
                if method == "PUT":
                    return service.put_report_state(job_id, self._json_body())
            if method == "GET" and action == "reasoning":
                if not user.permissions.can_view_reasoning:
                    raise ApiError("forbidden", "Рассуждения доступны только суперпользователю.", status=403)
                return service.get_reasoning(job_id)
            if method == "GET" and action == "diagnostics":
                return service.diagnostics(job_id)
            if method == "POST" and action == "cancel":
                return service.cancel(job_id, user=user)
        return 404, structured_error("not_found", "Endpoint not found.")

    def _json_body(self, length: int | None = None) -> Any:
        self._body_read = True
        if length is None:
            length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        return self.server.service.decode_json_body(raw)

    def _trusted_request(self, method: str, parts: list[str]) -> bool:
        if not self.server.network_mode:
            host = self.headers.get("Host", "")
            peer = self.client_address[0] if self.client_address else ""
            if not is_loopback_address(peer) or (host and not is_loopback_address(host)):
                return False
        if method == "GET" and parts in (["health"], ["ready"]):
            return True
        origin = self.headers.get("Origin")
        if not origin or origin.startswith("chrome-extension://"):
            return True
        try:
            parsed_origin = urlparse(origin)
            return parsed_origin.scheme == "http" and parsed_origin.hostname in {"127.0.0.1", "localhost"}
        except ValueError:
            return False

    def _send(self, status: int, body: dict[str, Any] | bytes) -> None:
        origin = self.headers.get("Origin")
        self.send_response(status)
        if isinstance(body, bytes):
            payload = body
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename="rdv-air-extension.zip"')
        else:
            empty = status == 204 or (status == 202 and not body)
            payload = b"" if empty else json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Type", "application/json; charset=utf-8")
        path = urlparse(self.path).path
        if status == 405:
            self.send_header("Allow", "POST")
        if (unquote(path).lstrip("/").startswith("admin/") or path.rstrip("/") in {"/health", "/me", "/extension/download", "/mcp"}
                or re.fullmatch(r"/reviews/[^/]+/(?:changes(?:/[^/]+)?|agent-log)/?", unquote(path))):
            self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        if origin and origin.startswith("chrome-extension://"):
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Review-Tasks-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, PUT, POST, OPTIONS")
        self.end_headers()
        if payload:
            self.wfile.write(payload)
        rejected_mcp = self.command == "POST" and status >= 400 and unquote(path).strip("/") == "mcp"
        if not self._body_read and (rejected_mcp or (status in (403, 503) and self.headers.get("Content-Length"))):
            # Windows can reset the connection before the client receives an error
            # if we close with unread data. Bound the work on unauthenticated input.
            try:
                length = _MCP_MAX_BODY if rejected_mcp else int(self.headers["Content-Length"])
                if length > 0:
                    self.connection.settimeout(0.25)
                    self.rfile.read1(min(length, 65536))
            except (OSError, ValueError):
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = ServiceArgumentParser(
        prog="review-tasks local-service",
        description="Запустить HTTP-сервис ревью для расширения Chrome.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--host", default="127.0.0.1",
        help="IPv4-адрес привязки или localhost. По умолчанию 127.0.0.1. "
        "Для любого адреса требуется usersFile в service.json.",
    )
    parser.add_argument("--port", type=int, default=8765, help="Port; default: 8765.")
    parser.add_argument("--service-root", default=None, help="Directory for service job index and logs.")
    parser.add_argument("--config", default=None, help="Path to service.json operational config.")
    parser.add_argument("--max-concurrent-reviews", type=int, default=None, help="Max concurrent review jobs.")
    parser.add_argument("--drain-timeout-sec", type=int, default=None, help="Graceful shutdown drain timeout in seconds.")
    return parser


def _register_reload_signal(service: LocalReviewService) -> None:
    sighup = getattr(signal, "SIGHUP", None)
    if sighup is None:
        return

    def _handle_reload_signal(_signum: int, _frame: object) -> None:
        try:
            service.reload_config("SIGHUP")
        except (ApiError, OSError):
            pass

    try:
        signal.signal(sighup, _handle_reload_signal)
    except (OSError, ValueError):
        pass


def _register_shutdown_signals(service: LocalReviewService, server: LocalReviewHttpServer) -> None:
    shutdown_lock = threading.Lock()
    shutdown_started = False

    def _handle_shutdown_signal(signum: int, _frame: object) -> None:
        nonlocal shutdown_started
        with shutdown_lock:
            if shutdown_started:
                return
            shutdown_started = True
        service.initiate_shutdown()

        def _shutdown_sequence() -> None:
            try:
                service.drain_and_stop_workers()
            finally:
                server.shutdown()

        threading.Thread(target=_shutdown_sequence, name="service-shutdown", daemon=True).start()

    for signum in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None), getattr(signal, "SIGBREAK", None)):
        if signum is None:
            continue
        try:
            signal.signal(signum, _handle_shutdown_signal)
        except (OSError, ValueError):
            continue


def run_local_service(argv: list[str]) -> int:
    if argv and argv[0] == "config":
        from .config_cli import run_local_service_config

        return run_local_service_config(argv[1:])
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code)
    try:
        cli_overrides = cli_overrides_from_args(argv, args)
        effective = resolve_effective_service_config(cli=cli_overrides)
    except ApiError as exc:
        print(f"local-service: {exc.code}: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("local-service: invalid_service_config: не удалось прочитать настройки сервиса.", file=sys.stderr)
        return 1
    address = (effective.host, effective.port)
    try:
        server = LocalReviewHttpServer(address, users_file=effective.users_file)
    except ValueError as exc:
        print(f"local-service: {exc}", file=sys.stderr)
        return 1
    except OSError:
        print(f"local-service: не удалось открыть порт {effective.port}.", file=sys.stderr)
        return 1
    with server:
        apply_effective_config_env(effective)
        service = LocalReviewService(
            service_root=effective.service_root,
            max_concurrent_reviews=effective.max_concurrent_reviews,
            drain_timeout_sec=effective.drain_timeout_sec,
            cli_overrides=cli_overrides,
            effective_config=effective,
        )
        server.service = service
        service._last_file_config = load_service_config(effective.config_path)
        service.startup_reconcile(network_mode=server.network_mode)
        service.start_config_watcher()
        _register_reload_signal(service)
        _register_shutdown_signals(service, server)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            service.initiate_shutdown()
            service.drain_and_stop_workers()
            server.shutdown()
            return 130
    return 0
