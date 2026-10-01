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

Two classes of deadlock are checked, because the trigger firing is necessary
but not sufficient:
  * TRIGGER — the `pull_request:` body must not be able to filter out a PR to
    `main`. Enforced as an allowlist (`branches`, `types`), not a blocklist:
    `branches-ignore: [main]` and a `types:` list missing `synchronize` deadlock
    exactly like `paths-ignore` does, and a blocklist stays green on both.
  * EMISSION — each required context must correspond to a job that could emit
    it. Renaming a job changes the check-run name; the trigger stays perfect and
    the context still never appears.

KNOWN LIMITATION: `REQUIRED_CHECK_WORKFLOWS` is hand-maintained — this script
cannot read branch-protection state (that API needs admin scope a CI token
doesn't have). If a NEW required context is added from a workflow not listed
below, this guard stays green while that workflow is free to deadlock. The
frozen context set in tests/unit/scripts/test_check_required_check_triggers.py
is the tripwire: changing branch protection without updating both reds CI.

Run: python scripts/check_required_check_triggers.py   (0 = ok, 1 = deadlock risk)
Wired into BOTH test.yml's `lint` job and ci.yml's `typecheck` job — deliberately
duplicated, because those are *required* contexts (the ci.yml `workflow-lint` job
is advisory: a red there does not block a merge) and because running it from both
files means breaking either one still leaves the other guarding it.
"""

from __future__ import annotations

from fnmatch import fnmatch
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
        # The non-domains parts (scripts/ci_test_shard.py, 2026-10-01). They replace
        # "test (non-domains, tests/unit --ignore=tests/unit/domains)".
        "test (non-domains-1, 1)",
        "test (non-domains-2, 2)",
        "test (non-domains-3, 3)",
    ),
    "test.yml": ("lint", "ocaml", "config-validate"),
}

PROTECTED_BRANCH = "main"

# `on:` is YAML 1.1's boolean true, so PyYAML gives us the key `True`.
_ON_KEYS = ("on", True)

# ALLOWLIST, not a blocklist. `paths`/`paths-ignore` are the filters that bit us,
# but `branches-ignore: [main]`, `branches: [develop]`, and a `types:` list that
# drops `synchronize` all silence the trigger for a PR to main in exactly the
# same way — and a blocklist of known-bad keys stays green on every one of them.
# So: name the keys that are SAFE and reject the rest. A new legitimate key
# becomes a deliberate edit here rather than a silent deadlock.
_ALLOWED_PR_KEYS = frozenset({"branches", "types"})

# `types:` REPLACES the defaults. Drop `synchronize` and pushing a new commit
# to the PR stops producing checks — the deadlock, reached via a plausible edit.
_REQUIRED_PR_TYPES = frozenset({"opened", "synchronize", "reopened"})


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


def _trigger_problems(name: str, pull_request: object, contexts: str) -> list[str]:
    """Ways the `pull_request:` body can silence the trigger for a PR to main."""
    # An empty body (`pull_request:` with nothing under it) is unfiltered — clean.
    if not isinstance(pull_request, dict):
        return []

    problems = []
    for key in pull_request:
        if key not in _ALLOWED_PR_KEYS:
            problems.append(
                f"{name}: `pull_request:` has `{key}:` — it can filter out a PR to "
                f"{PROTECTED_BRANCH}, whose required context(s) {contexts} would then "
                f"never report, leaving the PR PERMANENTLY unmergeable (not red). "
                f"Only {sorted(_ALLOWED_PR_KEYS)} are safe here; put filters on `push:`."
            )

    branches = pull_request.get("branches")
    if isinstance(branches, list) and not any(fnmatch(PROTECTED_BRANCH, str(b)) for b in branches):
        problems.append(
            f"{name}: `pull_request.branches` is {branches} — no pattern matches "
            f"`{PROTECTED_BRANCH}`, so PRs to {PROTECTED_BRANCH} never produce "
            f"required context(s) {contexts}."
        )

    types = pull_request.get("types")
    if isinstance(types, list):
        missing = sorted(_REQUIRED_PR_TYPES - {str(t) for t in types})
        if missing:
            problems.append(
                f"{name}: `pull_request.types` omits {missing} — `types:` REPLACES the "
                f"defaults, so required context(s) {contexts} stop reporting on those "
                f"events (dropping `synchronize` means new commits never re-check)."
            )

    return problems


def _emission_problems(name: str, data: dict, contexts: tuple[str, ...]) -> list[str]:
    """Required contexts with no job that could plausibly emit them.

    A check-run name comes from the job's `name:` (falling back to the job id),
    with matrix expansions suffixed as `job (values)`. Renaming a job silently
    changes the emitted context and deadlocks every PR — the trigger can be
    perfect and the context still never appears. Base-name matching is
    deliberately loose: it catches renames without re-implementing matrix
    expansion.
    """
    jobs = data.get("jobs")
    if not isinstance(jobs, dict):
        return [
            f"{name}: no `jobs:` block — cannot emit required context(s) {', '.join(contexts)}."
        ]

    emitters = set()
    for job_id, job in jobs.items():
        emitters.add(str(job_id))
        if isinstance(job, dict) and isinstance(job.get("name"), str):
            emitters.add(job["name"])

    return [
        f"{name}: required context `{ctx}` has no job named `{ctx.split(' (')[0]}` — "
        f"if the job was renamed, every PR deadlocks waiting for a context nothing emits."
        for ctx in contexts
        if ctx.split(" (")[0] not in emitters
    ]


def check(path: Path, contexts: tuple[str, ...]) -> list[str]:
    """Problems found in one workflow file (empty list = clean)."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    on = _on_block(data)
    joined = ", ".join(contexts)

    if "pull_request" not in on:
        return [
            f"{path.name}: produces required context(s) {joined} "
            f"but has no `pull_request:` trigger — those checks can never report on a PR."
        ]

    return _trigger_problems(path.name, on["pull_request"], joined) + _emission_problems(
        path.name, data, contexts
    )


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
