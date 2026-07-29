#!/usr/bin/env python3
"""Guard: a workflow producing a REQUIRED status check must always run on PRs.

Branch protection on `main` requires a fixed list of status contexts. GitHub
only marks a required context satisfied if a check run with that exact name
reports on the PR head. If the producing workflow is filtered out of the
`pull_request` event (`paths` / `paths-ignore`), the context is never created
and GitHub parks it at "Expected — waiting for status to be reported" — the PR
is unmergeable forever, not red.

That is not hypothetical. `ci.yml` + `test.yml` carried
`paths-ignore: ['docs/**', '**/*.md', ...]` on `pull_request` (added 2026-05-16,
#139, when nothing was required yet). Branch protection went on 2026-07-24, and
from then every docs-only PR deadlocked: #1473 could only land by admin bypass,
#1535 sat stuck. Manually dispatching the workflow does NOT rescue it — those
check runs never enter the PR's statusCheckRollup (verified 2026-07-29: 8 green
checks on the head SHA, rollup still null, PR still BLOCKED).

Only the `pull_request` trigger is checked. The `push` filter is the one that
actually saves runs and is safe to keep — nothing gates on it.

Run: python scripts/check_required_check_triggers.py   (0 = ok, 1 = deadlock risk)
Wired into the ci.yml `workflow-lint` job.
"""

from __future__ import annotations

from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"

# Workflow file -> the branch-protection-required contexts it produces.
# Keep in sync with:
#   gh api repos/sibyl-o/sibyl/branches/main/protection/required_status_checks
# Adding a workflow to the required list means adding it here too.
REQUIRED_CHECK_WORKFLOWS: dict[str, tuple[str, ...]] = {
    "ci.yml": (
        "typecheck",
        "test (domains, tests/unit/domains)",
        "test (non-domains, tests/unit --ignore=tests/unit/domains)",
    ),
    "test.yml": ("lint", "ocaml", "config-validate"),
}

# `on:` is YAML 1.1's boolean true, so PyYAML gives us the key `True`.
_ON_KEYS = ("on", True)

FILTERS = ("paths", "paths-ignore")


def _on_block(data: dict) -> dict:
    """The `on:` mapping, normalized. `on: push` and `on: [push, pull_request]`
    are both legal and carry no filters, so they normalize to empty bodies."""
    for key in _ON_KEYS:
        if key not in data:
            continue
        block = data[key]
        if isinstance(block, dict):
            return block
        if isinstance(block, str):
            return {block: None}
        if isinstance(block, list):
            return dict.fromkeys(block)
    return {}


def check(path: Path, contexts: tuple[str, ...]) -> list[str]:
    """Problems found in one workflow file (empty list = clean)."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    on = _on_block(data)

    if "pull_request" not in on:
        return [
            f"{path.name}: produces required context(s) {', '.join(contexts)} "
            f"but has no `pull_request:` trigger — those checks can never report on a PR."
        ]

    # `pull_request:` with an empty body is an unfiltered trigger — the clean case.
    pull_request = on["pull_request"]
    if not isinstance(pull_request, dict):
        return []

    return [
        f"{path.name}: `pull_request:` has `{f}:` — a PR that matches the filter "
        f"never produces required context(s) {', '.join(contexts)} and is "
        f"PERMANENTLY unmergeable. Move the filter to the `push:` trigger."
        for f in FILTERS
        if f in pull_request
    ]


def main() -> int:
    problems: list[str] = []
    for name, contexts in REQUIRED_CHECK_WORKFLOWS.items():
        path = WORKFLOWS / name
        if not path.exists():
            problems.append(f"{name}: listed in REQUIRED_CHECK_WORKFLOWS but does not exist")
            continue
        problems.extend(check(path, contexts))

    if problems:
        print("check_required_check_triggers: FAIL")
        for p in problems:
            print(f"  - {p}")
        return 1

    print(
        "check_required_check_triggers: OK "
        f"({len(REQUIRED_CHECK_WORKFLOWS)} workflows always run on pull_request)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
