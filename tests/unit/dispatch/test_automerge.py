"""Tests for :mod:`sibyl.dispatch.automerge` — the auto-merge gate.

Since the repo has no GitHub-side branch protection (TODOS.md §C8),
this classifier is the merge gate, so the allowlist boundary is tested
exhaustively per representative path.
"""

from __future__ import annotations

import pytest

from sibyl.dispatch import automerge as am


@pytest.mark.parametrize(
    "path",
    [
        "docs/SESSION_LOG.md",
        "docs/runbooks/anything.txt",  # under docs/
        "README.md",
        "src/sibyl/domains/crypto/README.md",  # any markdown
        "./docs/x.md",  # leading ./ tolerated
    ],
)
def test_safe_paths(path: str) -> None:
    assert am.classify_diff([path]) == am.SAFE


@pytest.mark.parametrize(
    "path",
    [
        "src/sibyl/trading/festina/allocator.py",
        "src/sibyl/risk/tail_risk.py",
        "src/sibyl/execution/live_trader.py",
        "src/sibyl/exchanges/kalshi/client.py",
        "configs/paper_crypto.toml",
        "deploy/systemd-user/foo.service",
        "alembic/versions/034_x.py",
        "ocaml/lib/pricing/heston.ml",
        "scripts/deploy_something.py",
        "src/sibyl/domains/equities/model.py",
    ],
)
def test_needs_human_paths(path: str) -> None:
    assert am.classify_diff([path]) == am.NEEDS_HUMAN


@pytest.mark.parametrize(
    "path",
    [
        # The 2026-08-06 calibration. Assurance code — tests and lint guards —
        # is NOT auto-merge eligible: a defective guard is indistinguishable
        # from a working one until the day it was supposed to fire.
        "tests/unit/dispatch/test_foo.py",
        "tests/unit/deploy/test_retrain_dl_experts_unit.py",  # the #1718 file
        "./tests/unit/foo.py",
        "scripts/check_innerhtml_escapes.py",
    ],
)
def test_assurance_code_is_not_auto_mergeable(path: str) -> None:
    assert am.classify_diff([path]) == am.NEEDS_HUMAN


def test_pr_1718_diff_would_not_auto_merge() -> None:
    """Regression pin on the calibration's own evidence: #1718's complete
    changed-file set (one test file) must classify needs_human. With the
    pre-calibration allowlist this returned SAFE, and the PR carried a wrong
    parser, unpinned value guards, and inverted OOM-mechanics prose."""
    assert am.classify_diff(["tests/unit/deploy/test_retrain_dl_experts_unit.py"]) == am.NEEDS_HUMAN


def test_mixed_diff_is_needs_human() -> None:
    # One unsafe path taints the whole PR.
    assert am.classify_diff(["docs/x.md", "src/sibyl/risk/y.py"]) == am.NEEDS_HUMAN


def test_empty_diff_is_needs_human() -> None:
    assert am.classify_diff([]) == am.NEEDS_HUMAN
    assert am.classify_diff(["", "  "]) == am.NEEDS_HUMAN


# ── maybe_automerge orchestration ─────────────────────────────────────


def _runner(script):
    """script: dict mapping the gh subcommand (first arg after 'pr') →
    (rc, stdout, stderr)."""
    calls: list[list[str]] = []

    def run(args):
        calls.append(args)
        key = args[1]  # 'checks' or 'merge'
        return script.get(key, (0, "", ""))

    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_needs_human_leaves_draft_no_gh_calls() -> None:
    run = _runner({})
    dec = am.maybe_automerge("123", ["src/sibyl/risk/x.py"], gh_runner=run)
    assert dec.action == "left_as_draft"
    assert run.calls == []  # never touched gh


def test_safe_ci_green_merges() -> None:
    run = _runner({"checks": (0, "all good", ""), "merge": (0, "merged", "")})
    dec = am.maybe_automerge("123", ["docs/x.md"], gh_runner=run)
    assert dec.action == "merged"
    assert [c[1] for c in run.calls] == ["checks", "merge"]


def test_safe_ci_red_does_not_merge() -> None:
    run = _runner({"checks": (8, "", "some checks failed")})
    dec = am.maybe_automerge("123", ["docs/x.md"], gh_runner=run)
    assert dec.action == "ci_failed"
    assert [c[1] for c in run.calls] == ["checks"]  # never reached merge


def test_dry_run_stops_at_would_merge() -> None:
    run = _runner({"checks": (0, "", "")})
    dec = am.maybe_automerge("123", ["docs/x.md"], gh_runner=run, do_merge=False)
    assert dec.action == "would_merge"
    assert [c[1] for c in run.calls] == ["checks"]


def test_waits_through_check_registration_race() -> None:
    """REGRESSION: a just-opened PR often has no checks registered yet, so
    `gh pr checks --watch` returns 'no checks' immediately. We must wait +
    retry until checks appear, not falsely mark it ci_failed."""
    state = {"checks": 0}

    def run(args):
        if args[1] == "checks":
            state["checks"] += 1
            if state["checks"] == 1:
                return (1, "", "no checks reported on the 'claude/x' branch")
            return (0, "all checks passed", "")
        return (0, "merged", "")  # merge

    slept: list[float] = []
    dec = am.maybe_automerge("123", ["docs/x.md"], gh_runner=run, sleep_fn=slept.append)
    assert dec.action == "merged"
    assert state["checks"] == 2  # retried once after the no-checks race
    assert slept == [20.0]


def test_gives_up_if_checks_never_register() -> None:
    def run(args):
        if args[1] == "checks":
            return (1, "", "no checks reported")
        return (0, "", "")

    dec = am.maybe_automerge("123", ["docs/x.md"], gh_runner=run, sleep_fn=lambda s: None)
    assert dec.action == "ci_failed"
