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
