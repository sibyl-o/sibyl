"""One-time idempotent setup for the GH Projects + Milestones dev dashboard.

Creates (skipping anything that already exists):
  - 7 Milestones: v1.1, v1.2, v1.3, v1.4, v1.5, v2.0, v3.0
  - 1 label: release-gate
  - 6 GH Projects (v2): Measurement, Data, Models, Execution-Trading,
    Ops-Infra, Release Ladder — each with its custom fields
  - 7 tracking issues ("Release Gate: v1.1" .. "Release Gate: v3.0"),
    labeled release-gate, milestoned, added to the Release Ladder project,
    initial Gate Status = PENDING

Usage::

    gh auth refresh -s project   # ONE-TIME, run by a human — see spec §5
    uv run python scripts/setup_gh_dashboard.py

Safe to re-run — every step checks for an existing object by name/title
before creating one.

Design spec: docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md

Exit codes:
  0 — setup complete (idempotently)
  1 — a gh command failed
"""

from __future__ import annotations

import sys

sys.path.insert(0, str(__file__.rsplit("/", 1)[0]))
import _gh_project_lib as gh_lib  # noqa: E402

RUNGS = ["v1.1", "v1.2", "v1.3", "v1.4", "v1.5", "v2.0", "v3.0"]

BUCKET_PROJECTS = ["Measurement", "Data", "Models", "Execution-Trading", "Ops-Infra"]
LADDER_PROJECT = "Release Ladder"


def ensure_milestone(owner: str, repo: str, title: str) -> dict:
    """Return the existing Milestone matching `title`, creating it if absent."""
    existing = gh_lib.run_gh_json(
        ["api", f"repos/{owner}/{repo}/milestones", "-X", "GET", "-f", "state=all"]
    )
    for milestone in existing:
        if milestone.get("title") == title:
            return milestone
    return gh_lib.run_gh_json(
        [
            "api",
            f"repos/{owner}/{repo}/milestones",
            "-X",
            "POST",
            "-f",
            f"title={title}",
        ]
    )


def ensure_label(owner: str, repo: str) -> None:
    """Create (or update, via --force) the release-gate label."""
    gh_lib.run_gh(
        [
            "label",
            "create",
            "release-gate",
            "--repo",
            f"{owner}/{repo}",
            "--color",
            "5319e7",
            "--description",
            "Release-ladder gate-status tracking issue (scripts/setup_gh_dashboard.py)",
            "--force",
        ]
    )


def ensure_project(owner: str, repo: str, title: str) -> dict:
    """Return the existing Project (v2) matching `title`, creating + linking
    it to `repo` if absent."""
    existing = gh_lib.find_project_by_title(owner, title)
    if existing is not None:
        return existing
    project = gh_lib.run_gh_json(
        ["project", "create", "--owner", owner, "--title", title, "--format", "json"]
    )
    gh_lib.run_gh(
        ["project", "link", str(project["number"]), "--owner", owner, "--repo", repo]
    )
    return project


def ensure_field(
    owner: str,
    project_number: int,
    name: str,
    data_type: str,
    options: list[str] | None = None,
) -> dict:
    """Return the existing field matching `name` on the project, creating it
    if absent. `options` is required (and only meaningful) for SINGLE_SELECT."""
    existing = gh_lib.find_field_by_name(owner, project_number, name)
    if existing is not None:
        return existing
    args = [
        "project",
        "field-create",
        str(project_number),
        "--owner",
        owner,
        "--name",
        name,
        "--data-type",
        data_type,
    ]
    if options:
        args += ["--single-select-options", ",".join(options)]
    args += ["--format", "json"]
    return gh_lib.run_gh_json(args)
