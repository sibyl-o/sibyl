"""One-time idempotent setup for the GH Projects + Milestones dev dashboard.

Creates (skipping anything that already exists):
  - 7 Milestones: v1.1, v1.2, v1.3, v1.4, v1.5, v2.0, v3.0
  - 1 label: release-gate
  - 6 GH Projects (v2): Measurement, Data, Models, Execution-Trading,
    Ops-Infra, Release Ladder — each with its custom fields
  - 7 tracking issues ("Release Gate: v1.1" .. "Release Gate: v3.0"),
    labeled release-gate, milestoned, added to the Release Ladder project,
    initial Gate Status = PENDING + Criteria Detail = "no scorecard
    implemented yet" (spec §6 — only --v11 has a scorecard today)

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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _gh_project_lib as gh_lib  # noqa: E402

RUNGS = ["v1.1", "v1.2", "v1.3", "v1.4", "v1.5", "v2.0", "v3.0"]

# Seeded into every new tracking issue's `Criteria Detail`. Only --v11 has a
# scorecard today (spec §6); without this the other six rungs read as a blank
# field, which is indistinguishable from "the sync ran and found nothing".
# Overwritten by sync_release_gate.py the first time a rung gains a scorecard.
NO_SCORECARD_DETAIL = "no scorecard implemented yet"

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
    gh_lib.run_gh(["project", "link", str(project["number"]), "--owner", owner, "--repo", repo])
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


def ensure_release_gate_issue(
    owner: str,
    repo: str,
    rung: str,
    project: dict,
    gate_field: dict,
    detail_field: dict,
) -> dict:
    """Return the existing `Release Gate: <rung>` project item, creating the
    issue + adding it to the Release Ladder project + setting its initial
    Gate Status = PENDING / Criteria Detail = NO_SCORECARD_DETAIL if absent."""
    title = f"Release Gate: {rung}"
    existing = gh_lib.find_item_by_content_title(owner, project["number"], title)
    if existing is not None:
        return existing

    body = (
        f"Tracks the {rung} release-gate scorecard, synced from "
        f"`scripts/verify_release_criteria.sh` by "
        f".github/workflows/release-gate-sync.yml. Do not edit this issue's "
        f"body or fields by hand — the nightly sync overwrites them. "
        f"See docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md."
    )
    issue_url = gh_lib.run_gh(
        [
            "issue",
            "create",
            "--repo",
            f"{owner}/{repo}",
            "--title",
            title,
            "--body",
            body,
            "--label",
            "release-gate",
            "--milestone",
            rung,
        ]
    ).strip()

    item = gh_lib.run_gh_json(
        [
            "project",
            "item-add",
            str(project["number"]),
            "--owner",
            owner,
            "--url",
            issue_url,
            "--format",
            "json",
        ]
    )

    pending_option_id = gh_lib.option_id_for(gate_field, "PENDING")
    gh_lib.run_gh(
        [
            "project",
            "item-edit",
            "--id",
            item["id"],
            "--project-id",
            project["id"],
            "--field-id",
            gate_field["id"],
            "--single-select-option-id",
            pending_option_id,
        ]
    )
    gh_lib.run_gh(
        [
            "project",
            "item-edit",
            "--id",
            item["id"],
            "--project-id",
            project["id"],
            "--field-id",
            detail_field["id"],
            "--text",
            NO_SCORECARD_DETAIL,
        ]
    )
    return item


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", default="sibyl-o")
    parser.add_argument("--repo", default="sibyl")
    args = parser.parse_args(argv)

    try:
        for rung in RUNGS:
            ensure_milestone(args.owner, args.repo, rung)
        ensure_label(args.owner, args.repo)

        for title in BUCKET_PROJECTS:
            project = ensure_project(args.owner, args.repo, title)
            ensure_field(
                args.owner,
                project["number"],
                "Work Type",
                "SINGLE_SELECT",
                ["feature", "bug", "research", "hardening"],
            )

        ladder_project = ensure_project(args.owner, args.repo, LADDER_PROJECT)
        gate_field = ensure_field(
            args.owner,
            ladder_project["number"],
            "Gate Status",
            "SINGLE_SELECT",
            ["PASS", "FAIL", "WARN", "SKIP", "PENDING"],
        )
        detail_field = ensure_field(args.owner, ladder_project["number"], "Criteria Detail", "TEXT")
        ensure_field(args.owner, ladder_project["number"], "Last Synced", "DATE")

        for rung in RUNGS:
            ensure_release_gate_issue(
                args.owner, args.repo, rung, ladder_project, gate_field, detail_field
            )
    except (gh_lib.GhCommandError, gh_lib.GhLookupError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print("Setup complete (idempotent — re-run any time).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
