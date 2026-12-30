"""Personal access for HTTP requests. Credentials never enter the job store."""
from __future__ import annotations

import secrets
import threading
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator
from pydantic.alias_generators import to_camel

from review_tasks.infrastructure.text_files import replace_text_lf
from review_tasks.review_init import prefix_config

from .contracts import ApiError, is_active_status, normalize_issue_key

Text = Annotated[str, StringConstraints(pattern=r"\S")]
Prefix = Annotated[str, StringConstraints(pattern=r"^[A-Z][A-Z0-9]+$")]
Role = Literal["superuser", "admin", "reviewer", "viewer"]


class _Permissions(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", alias_generator=to_camel, populate_by_name=True)

    all_projects: bool = False
    can_start_review: bool = False
    can_edit_project_config: bool = False
    can_reload_service: bool = False
    can_manage_users: bool = False
    can_view_service_events: bool = False
    can_view_analytics: bool = False
    can_view_reasoning: bool = False


_ROLE_PERMISSIONS: dict[Role, _Permissions] = {
    "superuser": _Permissions(
        all_projects=True, can_start_review=True, can_edit_project_config=True, can_reload_service=True,
        can_manage_users=True, can_view_service_events=True, can_view_analytics=True, can_view_reasoning=True,
    ),
    "admin": _Permissions(
        all_projects=True, can_start_review=True, can_edit_project_config=True, can_reload_service=True,
    ),
    "reviewer": _Permissions(can_start_review=True),
    "viewer": _Permissions(),
}


class _Profile(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    name: Text
    role: Role
    projects: list[Prefix] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_projects(self) -> Self:
        if not self.permissions.all_projects and "projects" not in self.model_fields_set:
            raise ValueError("Missing projects")
        return self

    @property
    def permissions(self) -> _Permissions:
        return _ROLE_PERMISSIONS[self.role]


class Participant(_Profile):
    id: Text

    def require_project(self, prefix: str) -> None:
        if not self.permissions.all_projects and prefix_config.extract_prefix(prefix) not in self.projects:
            raise project_denied()

    def require_issue(self, issue_key: Any) -> None:
        self.require_project(normalize_issue_key(issue_key))

    def require_job(self, status: dict[str, Any], issue: str | None = None) -> None:
        try:
            key = normalize_issue_key(status.get("issueKey"))
        except ApiError:
            raise project_denied() from None
        prefix = prefix_config.extract_prefix(key)
        if (issue and issue != key) or status.get("projectKey", prefix) != prefix:
            raise project_denied()
        self.require_project(prefix)

    def filter_actions(self, popup: dict[str, Any], status: dict[str, Any] | None) -> None:
        excluded = {"cancel"}
        if not self.permissions.can_start_review:
            excluded.update(("submit", "retry"))
        if not self.permissions.can_view_reasoning or not popup.get("reasoningPath"):
            excluded.add("open_reasoning")
        actions = [item for item in popup["availableActions"] if item not in excluded]
        if status and is_active_status(status):
            if status.get("ownerId") == self.id:
                actions.insert(0, "cancel")
            elif status.get("ownerId") and status.get("ownerName"):
                popup["ownerName"] = status["ownerName"]
        popup["availableActions"] = actions


def project_denied() -> ApiError:
    return ApiError("project_access_denied", "Нет доступа к проекту.", status=403)


class _Account(Participant):
    active: bool
    token: Text | None = Field(default=None, repr=False)
    tokenHash: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")] | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def check_secret(self) -> Self:
        if len({"token", "tokenHash"} & self.model_fields_set) != 1 or (self.token is None and self.tokenHash is None):
            raise ValueError("Expected one credential")
        return self

    @property
    def digest(self) -> str:
        if self.tokenHash is not None:
            return self.tokenHash
        assert self.token is not None
        return sha256(self.token.encode()).hexdigest()


class _Directory(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    users: list[_Account]

    @model_validator(mode="after")
    def check_unique(self) -> Self:
        for values in ({u.id for u in self.users}, {u.digest for u in self.users}):
            if len(values) != len(self.users):
                raise ValueError("Duplicate account")
        return self


_users_lock = threading.RLock()


def load_users(path: Path) -> list[_Account]:
    try:
        with _users_lock:
            return _Directory.model_validate_json(path.read_text(encoding="utf-8")).users
    except (OSError, ValueError):
        raise ApiError("users_unavailable", "Не удалось прочитать файл пользователей.", status=503) from None


def authenticate(path: Path, tokens: list[str]) -> Participant:
    return _identify(load_users(path), tokens)


def _identify(users: list[_Account], tokens: list[str]) -> Participant:
    if len(tokens) == 1:
        digest = sha256(tokens[0].encode()).hexdigest()
        for user in users:
            if user.active and compare_digest(user.digest, digest):
                return Participant(id=user.id, name=user.name, role=user.role, projects=user.projects)
    raise ApiError("invalid_token", "Проверьте персональный токен.", status=403)


class _Create(_Profile):
    active: bool

    @model_validator(mode="after")
    def check_all_projects(self) -> Self:
        if self.permissions.all_projects and "projects" in self.model_fields_set:
            raise ValueError("Unexpected projects")
        return self


class _Update(_Create):
    id: Text


class _Rotate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: Text


def require_manager(user: Participant | None) -> None:
    if user is None or not user.permissions.can_manage_users:
        raise ApiError("forbidden", "Требуются права суперпользователя.", status=403)


def list_users(path: Path, tokens: list[str]) -> dict[str, Any]:
    users = load_users(path)
    manager = _identify(users, tokens)
    require_manager(manager)
    return {
        "currentUserId": manager.id,
        "rolePermissions": {
            role: permissions.model_dump(by_alias=True, include={"all_projects", "can_manage_users"})
            for role, permissions in _ROLE_PERMISSIONS.items()
        },
        "projectPrefixes": sorted(prefix_config.load_prefix_config(prefix_config.get_config_path())),
        "users": [u.model_dump(include={"id", "name", "role", "projects", "active"}) for u in users],
    }


def change_user(path: Path, tokens: list[str], action: Literal["create", "update", "rotate"],
                body: Any) -> dict[str, str]:
    with _users_lock:
        users = load_users(path)
        require_manager(_identify(users, tokens))
        try:
            model = {"create": _Create, "update": _Update, "rotate": _Rotate}[action]
            request = model.model_validate(body)
            records = [u.model_dump(exclude_unset=True) for u in users]
            if isinstance(request, (_Update, _Rotate)):
                record = next((r for r in records if r["id"] == request.id), None)
                if record is None:
                    raise ApiError("user_not_found", "Пользователь не найден.", status=404)
            else:
                record = {"id": str(uuid4())}
                records.append(record)

            if isinstance(request, _Create):
                if request.role == "superuser" and record.get("role") != "superuser":
                    raise ApiError("invalid_role", "Назначить суперпользователя можно только на сервере.")
                record.pop("projects", None)
                record.update(request.model_dump(exclude_unset=True))

            result = {}
            if not isinstance(request, _Update):
                token = secrets.token_urlsafe(32)
                record.pop("token", None)
                record["tokenHash"] = sha256(token.encode()).hexdigest()
                result["token"] = token
                if action == "create":
                    result["id"] = record["id"]

            directory = _Directory.model_validate({"users": records})
            if not any(u.active and u.role == "superuser" for u in directory.users):
                raise ApiError("last_active_superuser", "Оставьте хотя бы одного активного суперпользователя.",
                               status=409)
            content = directory.model_dump_json(exclude_unset=True, indent=2) + "\n"
            replace_text_lf(path, content, preserve_permissions=True)
        except ValidationError:
            raise ApiError("invalid_user", "Проверьте поля пользователя и префиксы проектов.") from None
        except OSError:
            raise ApiError("users_write_failed", "Не удалось сохранить файл пользователей. Изменения не внесены.",
                           status=503) from None
        return result
