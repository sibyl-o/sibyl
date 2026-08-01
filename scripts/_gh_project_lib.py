"""Shared `gh` CLI wrapper for the GH Projects/Milestones dev dashboard.

Used by scripts/setup_gh_dashboard.py (one-time idempotent creation) and
scripts/sync_release_gate.py (recurring criteria sync). All GitHub-side
mutations in this dashboard go through the `gh` CLI, never a raw GraphQL/REST
client — this module is the single subprocess boundary so callers can be
unit-tested by monkeypatching subprocess.run instead of mocking network I/O.

Design spec: docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md
"""

from __future__ import annotations

import json
import subprocess
from typing import Any


class GhCommandError(RuntimeError):
    """A `gh` invocation exited non-zero."""

    def __init__(self, args_list: list[str], returncode: int, stderr: str) -> None:
        self.args_list = args_list
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(
            f"gh {' '.join(args_list)} exited {returncode}: {stderr.strip()}"
        )


def run_gh(args: list[str], input_text: str | None = None) -> str:
    """Run `gh <args>`, returning stdout. Raises GhCommandError on failure."""
    result = subprocess.run(
        ["gh", *args],
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise GhCommandError(args, result.returncode, result.stderr)
    return result.stdout


def run_gh_json(args: list[str]) -> Any:
    """Run `gh <args>` and parse stdout as JSON."""
    return json.loads(run_gh(args))


def find_project_by_title(owner: str, title: str) -> dict | None:
    """Look up a GH Project (v2) by exact title. None if no match."""
    data = run_gh_json(
        ["project", "list", "--owner", owner, "--format", "json", "-L", "100"]
    )
    for project in data.get("projects", []):
        if project.get("title") == title:
            return project
    return None


def find_field_by_name(owner: str, project_number: int, name: str) -> dict | None:
    """Look up a custom field on a Project by exact name. None if no match."""
    data = run_gh_json(
        [
            "project",
            "field-list",
            str(project_number),
            "--owner",
            owner,
            "--format",
            "json",
            "-L",
            "100",
        ]
    )
    for field in data.get("fields", []):
        if field.get("name") == name:
            return field
    return None


def find_item_by_content_title(
    owner: str, project_number: int, title: str
) -> dict | None:
    """Look up a Project item by its content's (issue/PR) exact title."""
    data = run_gh_json(
        [
            "project",
            "item-list",
            str(project_number),
            "--owner",
            owner,
            "--format",
            "json",
            "-L",
            "100",
        ]
    )
    for item in data.get("items", []):
        content_title = item.get("content", {}).get("title", item.get("title"))
        if content_title == title:
            return item
    return None
