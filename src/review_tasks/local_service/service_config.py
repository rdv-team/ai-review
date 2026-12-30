from __future__ import annotations

import json
import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from review_tasks.integrations.opencode import CLI_VERSION

from .contracts import ApiError
from .gitlab import GitLabInstance, gitlab_instances_to_json, normalize_gitlab_instances
from .storage import default_service_root, write_json

SERVICE_CONFIG_FILENAME = "service.json"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_MAX_CONCURRENT_REVIEWS = 2
DEFAULT_DRAIN_TIMEOUT_SEC = 60
DEFAULT_AUTO_RELOAD = True
DEFAULT_CONFIG_WATCH_INTERVAL_SEC = 60

OPTIONAL_CONFIG_FIELDS = {
    "host", "port", "opencodeBin", "maxConcurrentReviews",
    "drainTimeoutSec", "autoReload", "configWatchIntervalSec", "gitlabInstances",
}


class ConfigSource(str, Enum):
    CLI = "cli"
    ENV = "env"
    FILE = "service.json"
    DEFAULT = "default"


@dataclass(frozen=True)
class ResolvedValue:
    value: Any
    source: ConfigSource


@dataclass(frozen=True)
class EffectiveServiceConfig:
    host: str
    port: int
    opencode_bin: str | None
    opencode_cli_version: str
    max_concurrent_reviews: int
    drain_timeout_sec: int
    auto_reload: bool
    config_watch_interval_sec: int
    gitlab_instances: tuple[GitLabInstance, ...]
    service_root: Path
    config_path: Path
    field_sources: dict[str, ConfigSource]

    users_file: Path | None = None

    def resolved_field(self, name: str) -> ResolvedValue:
        value = getattr(self, name)
        source = self.field_sources[name]
        return ResolvedValue(value=value, source=source)


@dataclass(frozen=True)
class CliServiceOverrides:
    host: str | None = None
    port: int | None = None
    service_root: Path | None = None
    config_path: Path | None = None
    max_concurrent_reviews: int | None = None
    drain_timeout_sec: int | None = None


def resolve_service_config_path(
    *,
    config_path: str | Path | None = None,
    service_root: Path | None = None,
) -> Path:
    if config_path is not None:
        return Path(config_path).expanduser().resolve()
    root = (service_root or default_service_root()).resolve()
    return root / SERVICE_CONFIG_FILENAME


def load_service_config(path: Path, *, upgrade_opencode: bool = False) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ApiError(
            "invalid_service_config",
            f"Неверный JSON в service.json, строка {exc.lineno}, столбец {exc.colno}.",
            details={"path": str(path), "error": str(exc)},
        ) from exc
    if not isinstance(payload, dict):
        raise ApiError(
            "invalid_service_config",
            "В корне service.json ожидается объект JSON.",
            details={"path": str(path)},
        )
    if upgrade_opencode and payload.get("opencodeCliVersion") == "v1":
        payload["opencodeCliVersion"] = CLI_VERSION
    return normalize_service_config(payload)


def save_service_config(path: Path, config: dict[str, Any]) -> None:
    write_json(path, normalize_service_config(config))


def normalize_service_config(config: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, value in config.items():
        if value is None and key in OPTIONAL_CONFIG_FIELDS:
            continue
        normalized[key] = _normalize_config_field(key, value)
    return normalized


def _normalize_config_field(key: str, value: Any) -> Any:
    if key == "opencodeCliVersion":
        if value != CLI_VERSION:
            raise ApiError(
                "invalid_service_config",
                f"Поддерживается только OpenCode {CLI_VERSION}. "
                f"Удалите поле opencodeCliVersion из service.json или задайте ему значение «{CLI_VERSION}».",
            )
        return value
    if key == "host":
        if not isinstance(value, str) or not value.strip():
            raise ApiError("invalid_service_config", "host must be a non-empty string.")
        return value.strip()
    if key == "port":
        return _normalize_positive_int(value, field="port", minimum=1, maximum=65535)
    if key in {"usersFile", "opencodeBin"}:
        if not isinstance(value, str) or not value.strip():
            raise ApiError("invalid_service_config", f"{key} must be a non-empty string.")
        return value.strip()
    if key == "maxConcurrentReviews":
        return _normalize_positive_int(value, field="maxConcurrentReviews", minimum=1)
    if key == "drainTimeoutSec":
        return _normalize_positive_int(value, field="drainTimeoutSec", minimum=0)
    if key == "autoReload":
        if not isinstance(value, bool):
            raise ApiError("invalid_service_config", "autoReload must be boolean.")
        return value
    if key == "configWatchIntervalSec":
        return _normalize_positive_int(value, field="configWatchIntervalSec", minimum=1)
    if key == "gitlabInstances":
        return gitlab_instances_to_json(normalize_gitlab_instances(value))
    if key in {"token", "logFile"}:
        raise ApiError("invalid_service_config", f"Удалите устаревшее поле {key} из service.json.")
    # Field names are untrusted too. Only report known configuration keys.
    raise ApiError("invalid_service_config", "В service.json обнаружено неподдерживаемое поле.")


def _normalize_positive_int(
    value: Any,
    *,
    field: str,
    minimum: int,
    maximum: int | None = None,
) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ApiError("invalid_service_config", f"{field} must be an integer.")
    if value < minimum:
        raise ApiError("invalid_service_config", f"{field} must be >= {minimum}.")
    if maximum is not None and value > maximum:
        raise ApiError("invalid_service_config", f"{field} must be <= {maximum}.")
    return value


def _resolve_string_field(
    *,
    name: str,
    cli_value: str | None,
    env_name: str | None,
    file_value: str | None,
    default: str | None = None,
) -> tuple[str | None, ConfigSource]:
    if cli_value is not None:
        return cli_value, ConfigSource.CLI
    if env_name:
        env_value = os.environ.get(env_name, "").strip()
        if env_value:
            return env_value, ConfigSource.ENV
    if file_value is not None:
        return file_value, ConfigSource.FILE
    if default is not None:
        return default, ConfigSource.DEFAULT
    return None, ConfigSource.DEFAULT


def _resolve_int_field(
    *,
    cli_value: int | None,
    env_name: str | None,
    file_value: int | None,
    default: int,
) -> tuple[int, ConfigSource]:
    if cli_value is not None:
        return cli_value, ConfigSource.CLI
    if env_name:
        env_raw = os.environ.get(env_name, "").strip()
        if env_raw:
            try:
                return int(env_raw), ConfigSource.ENV
            except ValueError as exc:
                raise ApiError(
                    "invalid_service_config",
                    f"{env_name} must be an integer.",
                ) from exc
    if file_value is not None:
        return file_value, ConfigSource.FILE
    return default, ConfigSource.DEFAULT


def _resolve_bool_field(
    *,
    env_name: str | None,
    file_value: bool | None,
    default: bool,
) -> tuple[bool, ConfigSource]:
    if env_name:
        env_raw = os.environ.get(env_name, "").strip().lower()
        if env_raw:
            if env_raw in {"1", "true", "yes", "on"}:
                return True, ConfigSource.ENV
            if env_raw in {"0", "false", "no", "off"}:
                return False, ConfigSource.ENV
            raise ApiError("invalid_service_config", f"{env_name} must be a boolean.")
    if file_value is not None:
        return file_value, ConfigSource.FILE
    return default, ConfigSource.DEFAULT


def resolve_effective_service_config(
    *,
    cli: CliServiceOverrides | None = None,
) -> EffectiveServiceConfig:
    cli = cli or CliServiceOverrides()
    service_root = (cli.service_root or default_service_root()).resolve()
    config_path = resolve_service_config_path(
        config_path=cli.config_path,
        service_root=service_root,
    )
    file_config = load_service_config(config_path)

    host, host_source = _resolve_string_field(
        name="host",
        cli_value=cli.host,
        env_name=None,
        file_value=file_config.get("host"),
        default=DEFAULT_HOST,
    )
    port, port_source = _resolve_int_field(
        cli_value=cli.port,
        env_name=None,
        file_value=file_config.get("port"),
        default=DEFAULT_PORT,
    )
    opencode_bin, opencode_source = _resolve_string_field(
        name="opencodeBin",
        cli_value=None,
        env_name="REVIEW_TASKS_OPENCODE_BIN",
        file_value=file_config.get("opencodeBin"),
    )
    max_concurrent, max_concurrent_source = _resolve_int_field(
        cli_value=cli.max_concurrent_reviews,
        env_name="REVIEW_TASKS_MAX_CONCURRENT_REVIEWS",
        file_value=file_config.get("maxConcurrentReviews"),
        default=DEFAULT_MAX_CONCURRENT_REVIEWS,
    )
    drain_timeout, drain_timeout_source = _resolve_int_field(
        cli_value=cli.drain_timeout_sec,
        env_name="REVIEW_TASKS_DRAIN_TIMEOUT_SEC",
        file_value=file_config.get("drainTimeoutSec"),
        default=DEFAULT_DRAIN_TIMEOUT_SEC,
    )
    auto_reload, auto_reload_source = _resolve_bool_field(
        env_name="REVIEW_TASKS_AUTO_RELOAD",
        file_value=file_config.get("autoReload"),
        default=DEFAULT_AUTO_RELOAD,
    )
    watch_interval, watch_interval_source = _resolve_int_field(
        cli_value=None,
        env_name="REVIEW_TASKS_CONFIG_WATCH_INTERVAL_SEC",
        file_value=file_config.get("configWatchIntervalSec"),
        default=DEFAULT_CONFIG_WATCH_INTERVAL_SEC,
    )
    gitlab_instances = normalize_gitlab_instances(file_config.get("gitlabInstances"))
    gitlab_instances_source = ConfigSource.FILE if "gitlabInstances" in file_config else ConfigSource.DEFAULT
    opencode_cli_version = file_config.get("opencodeCliVersion", CLI_VERSION)
    opencode_cli_version_source = ConfigSource.FILE if "opencodeCliVersion" in file_config else ConfigSource.DEFAULT

    return EffectiveServiceConfig(
        host=str(host),
        port=int(port),
        users_file=(config_path.parent / file_config["usersFile"]).absolute() if "usersFile" in file_config else None,
        opencode_bin=opencode_bin,
        opencode_cli_version=opencode_cli_version,
        max_concurrent_reviews=int(max_concurrent),
        drain_timeout_sec=int(drain_timeout),
        auto_reload=bool(auto_reload),
        config_watch_interval_sec=int(watch_interval),
        gitlab_instances=gitlab_instances,
        service_root=service_root,
        config_path=config_path,
        field_sources={
            "host": host_source,
            "port": port_source,
            "users_file": ConfigSource.FILE if "usersFile" in file_config else ConfigSource.DEFAULT,
            "opencode_bin": opencode_source,
            "opencode_cli_version": opencode_cli_version_source,
            "max_concurrent_reviews": max_concurrent_source,
            "drain_timeout_sec": drain_timeout_source,
            "auto_reload": auto_reload_source,
            "config_watch_interval_sec": watch_interval_source,
            "gitlab_instances": gitlab_instances_source,
        },
    )


_SERVICE_MANAGED_ENV_VARS: tuple[tuple[str, str], ...] = (
    ("REVIEW_TASKS_OPENCODE_BIN", "opencode_bin"),
)

_service_managed_env: dict[str, str] = {}


def apply_effective_config_env(config: EffectiveServiceConfig) -> None:
    for env_name, attr in _SERVICE_MANAGED_ENV_VARS:
        value = getattr(config, attr)
        if not value:
            _service_managed_env.pop(env_name, None)
            continue
        text = str(value)
        os.environ[env_name] = text
        _service_managed_env[env_name] = text


def clear_service_managed_env_for_resolve() -> dict[str, str]:
    """Drop env values this process injected so ``service.json`` can win on reload."""
    removed = {}
    for env_name, injected_value in _service_managed_env.items():
        if os.environ.get(env_name) == injected_value:
            removed[env_name] = os.environ.pop(env_name)
    return removed


def cli_flag_provided(argv: list[str], flag: str) -> bool:
    return flag in argv or any(arg.startswith(f"{flag}=") for arg in argv)


def cli_overrides_from_args(argv: list[str], args: Any) -> CliServiceOverrides:
    return CliServiceOverrides(
        host=args.host if cli_flag_provided(argv, "--host") else None,
        port=args.port if cli_flag_provided(argv, "--port") else None,
        service_root=Path(args.service_root).expanduser().resolve() if args.service_root else None,
        config_path=Path(args.config).expanduser().resolve() if args.config else None,
        max_concurrent_reviews=args.max_concurrent_reviews
        if cli_flag_provided(argv, "--max-concurrent-reviews")
        else None,
        drain_timeout_sec=args.drain_timeout_sec
        if cli_flag_provided(argv, "--drain-timeout-sec")
        else None,
    )
