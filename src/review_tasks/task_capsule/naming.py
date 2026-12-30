"""Canonical paths derived from a prepared task key."""

import re


def sanitize_task(task: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", task)


def task_to_kebab(task: str) -> str:
    """Convert a task key to the suffix used in review artifacts."""
    suffix = re.sub(r'[^a-z0-9]+', '-', sanitize_task(task).lower())
    return suffix.strip('-') or suffix


def report_filename(task: str) -> str:
    return f"review-report-{task_to_kebab(task)}.md"
