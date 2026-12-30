"""Compare successful reviews of one source with its current commit sets."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

from review_tasks.review_init.commit_source import normalize_repository_path
from review_tasks.review_init.result import CommitSelection

from .contracts import DONE_DETAIL_STATUSES

REVIEWED_STATUSES = DONE_DETAIL_STATUSES - {"already_done"}


@dataclass(frozen=True)
class ReviewSource:
    branch: str
    remote: str
    repositories: frozenset[str]
    mr_id: int | None


def review_source(job: dict[str, Any]) -> ReviewSource | None:
    selection = job.get("commitSelection")
    source = selection.get("source") if isinstance(selection, dict) else None
    ids = job.get("repositoryIds")
    branch, remote = job.get("branch"), job.get("remote")
    if not isinstance(source, dict) or not isinstance(ids, dict) or not ids:
        return None
    if not all(isinstance(value, str) and value.strip() for value in (branch, remote, *ids.values())):
        return None
    repositories = frozenset(ids.values())
    if len(repositories) != len(ids):
        return None
    mr_id = source.get("mrId")
    if source.get("mode") == "mr":
        if type(mr_id) is not int or mr_id <= 0 or len(repositories) != 1:
            return None
        instance, project = source.get("gitlabInstanceId"), source.get("gitlabProjectPath")
        if instance and f"{instance}/{project}" not in repositories:
            return None
        if project and not instance and not next(iter(repositories)).lower().endswith(f"/{project}".lower()):
            return None
        if source.get("projectUrl") and source["projectUrl"] not in repositories:
            return None
    elif source.get("mode") != "task" or mr_id is not None:
        return None
    return ReviewSource(branch, remote, repositories, mr_id)


@dataclass
class ReviewCoverage:
    commits: dict[str, set[str]]
    targets: dict[str, str]
    complete: bool

    def repositories(self) -> list[dict[str, str]]:
        return [{"name": unquote(repo.rsplit("/", 1)[-1]), "sha": sha} for repo, sha in self.targets.items()]

    def new_commit_count(self, current: dict[str, set[str]]) -> int | None:
        if not self.complete or current.keys() != self.commits.keys():
            return None
        count = 0
        for repo, checked in self.commits.items():
            if not checked <= current[repo]:
                return None
            count += len(current[repo] - checked)
        return count


def review_coverage(history: list[dict[str, Any]]) -> ReviewCoverage:
    """Only the last full review and subsequent successful runs count."""
    checked: dict[str, set[str]] = {}
    targets: dict[str, str] = {}
    boundaries: list[tuple[str, str]] = []
    full = False
    for job in reversed(history):
        selection = CommitSelection.model_validate(job["commitSelection"])
        ids = {normalize_repository_path(path): value for path, value in job["repositoryIds"].items()}
        if selection.task != job["issueKey"] or len(ids) != len(selection.repositories):
            raise ValueError("Incomplete review scope")
        for repo in selection.repositories:
            key = ids[normalize_repository_path(repo.repo_path)]
            checked.setdefault(key, set()).update(repo.commits)
            if selection.mode == "all" and repo.target and not repo.commits:
                raise ValueError("Missing commits for full review target")
            if repo.commits:
                if repo.target not in repo.commits:
                    raise ValueError("Unconfirmed review target")
                targets.setdefault(key, repo.target)
        boundaries.extend((ids[item["repoPath"]], item["sha"]) for item in selection.boundaries)
        if selection.mode == "all":
            full = True
            break

    # A later review can cover an earlier skipped boundary.
    complete = full and bool(targets) and all(sha in checked[key] for key, sha in boundaries)
    return ReviewCoverage(checked, targets, complete)
