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
        "docs/runbooks/some-runbook.md",
        "./docs/x.md",  # leading ./ tolerated
    ],
)
def test_safe_paths(path: str) -> None:
    assert am.classify_diff([path]) == am.SAFE


@pytest.mark.parametrize(
    "path",
    [
        # Markdown in THIS repo is agent instruction surface, not prose.
        "CLAUDE.md",  # loaded into every agent session
        ".claude/rules/kalshi-betting.md",  # path-scoped auto-load
        "skills/greeks/SKILL.md",  # auto-discovered + executed
        "docs/adr/002-festina-operating-discipline.md",  # decision gate
        "docs/superpowers/plans/x.md",
        ".github/PULL_REQUEST_TEMPLATE.md",
        "AGENTS.md",
        "README.md",  # stats block is generated + CI-checked
        "src/sibyl/domains/crypto/README.md",
    ],
)
def test_machine_read_markdown_is_not_auto_mergeable(path: str) -> None:
    """The worker must never auto-merge a rewrite of its own instructions."""
    assert am.classify_diff([path]) == am.NEEDS_HUMAN


@pytest.mark.parametrize(
    "path",
    [
        # docs/ is NOT blanket-safe: it carries CI gate inputs.
        "docs/docs_coverage_baseline.json",
        "docs/api/portal_openapi.yaml",
        "docs/runbooks/anything.txt",
        "docs/conf.py",
    ],
)
def test_non_markdown_under_docs_is_not_auto_mergeable(path: str) -> None:
    assert am.classify_diff([path]) == am.NEEDS_HUMAN


@pytest.mark.parametrize(
    "path",
    [
        "src/sibyl/risk/README.md",
        "deploy/README.md",
        "configs/README.md",
        "ocaml/README.md",
    ],
)
def test_danger_prefix_markdown_is_denied(path: str) -> None:
    """Pre-2026-08-06 these classified SAFE through the blanket markdown
    rule. Note this passes via several independent rules now — the
    deny-wins invariant itself is pinned by the test below."""
    assert am.classify_diff([path]) == am.NEEDS_HUMAN


def test_adjudication_memos_are_never_safe():
    assert am.classify_diff(["docs/adjudications/RSI-A8/a8-void-20260830.md"]) == am.NEEDS_HUMAN


def test_lookalike_path_outside_the_prefix_stays_safe():
    assert am.classify_diff(["docs/adjudicationsX/y.md"]) == am.SAFE


def test_danger_prefixes_deny_even_a_widened_allowlist(monkeypatch) -> None:
    """DENY MUST WIN over ALLOW — the invariant `_DANGER_PREFIXES` exists to
    hold, and the one a future maintainer will actually lean on.

    With today's docs-only allowlist no path can be both allowed and
    dangerous, so a naive test of this invariant passes for the wrong
    reason (mutation-confirmed: deleting the deny check reddened nothing).
    So widen the allowlist the way a future PR might, and assert the deny
    still wins."""
    monkeypatch.setattr(am, "_SAFE_DIR_PREFIXES", ("docs/", "src/", "deploy/", "configs/"))
    assert am.classify_diff(["src/sibyl/domains/crypto/notes.md"]) == am.SAFE  # widening works
    for dangerous in (
        "src/sibyl/risk/notes.md",
        "src/sibyl/execution/notes.md",
        "deploy/notes.md",
        "configs/notes.md",
    ):
        assert am.classify_diff([dangerous]) == am.NEEDS_HUMAN, dangerous


def test_traversal_segments_rejected() -> None:
    assert am.classify_diff(["docs/../src/sibyl/risk/x.md"]) == am.NEEDS_HUMAN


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


@pytest.fixture
def unsuspended(monkeypatch):
    """Lift the code-level suspension so the merge machinery is testable.

    The machinery must keep working (it is re-enabled together with the
    in-loop review step); ``test_suspension_blocks_merge_of_safe_diff``
    pins the suspension itself.
    """
    monkeypatch.setattr(am, "AUTOMERGE_SUSPENDED", False)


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


def test_suspension_blocks_merge_of_safe_diff() -> None:
    """Even a SAFE diff with green CI must not merge while suspended, and
    gh must never be invoked."""
    run = _runner({"checks": (0, "all good", ""), "merge": (0, "merged", "")})
    dec = am.maybe_automerge("123", ["docs/x.md"], gh_runner=run)
    assert am.AUTOMERGE_SUSPENDED is True
    assert dec.action == "left_as_draft"
    assert dec.classification == am.SAFE  # shadow signal still accrues
    assert "suspended" in dec.detail
    assert run.calls == []


def test_needs_human_leaves_draft_no_gh_calls() -> None:
    run = _runner({})
    dec = am.maybe_automerge("123", ["src/sibyl/risk/x.py"], gh_runner=run)
    assert dec.action == "left_as_draft"
    assert run.calls == []  # never touched gh


def test_safe_ci_green_merges(unsuspended) -> None:
    run = _runner({"checks": (0, "all good", ""), "merge": (0, "merged", "")})
    dec = am.maybe_automerge("123", ["docs/x.md"], gh_runner=run)
    assert dec.action == "merged"
    assert [c[1] for c in run.calls] == ["checks", "merge"]


def test_safe_ci_red_does_not_merge(unsuspended) -> None:
    run = _runner({"checks": (8, "", "some checks failed")})
    dec = am.maybe_automerge("123", ["docs/x.md"], gh_runner=run)
    assert dec.action == "ci_failed"
    assert [c[1] for c in run.calls] == ["checks"]  # never reached merge


def test_dry_run_stops_at_would_merge(unsuspended) -> None:
    run = _runner({"checks": (0, "", "")})
    dec = am.maybe_automerge("123", ["docs/x.md"], gh_runner=run, do_merge=False)
    assert dec.action == "would_merge"
    assert [c[1] for c in run.calls] == ["checks"]


def test_waits_through_check_registration_race(unsuspended) -> None:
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


def test_gives_up_if_checks_never_register(unsuspended) -> None:
    def run(args):
        if args[1] == "checks":
            return (1, "", "no checks reported")
        return (0, "", "")

    dec = am.maybe_automerge("123", ["docs/x.md"], gh_runner=run, sleep_fn=lambda s: None)
    assert dec.action == "ci_failed"


class TestBranchProtectionRationaleNotStale:
    """B-5: the module docstring must not resurrect the struck §C8 waiver.

    `automerge.py`'s safety rationale cited "no GitHub-side branch protection
    on the free tier (TODOS.md §C8 waiver)". That waiver was STRUCK on
    2026-07-24 when the repo moved to `sibyl-o` on GitHub Enterprise and
    protection was enabled — `TODOS.md` recorded the disposition correctly,
    but this docstring kept citing it for a month.

    A comment that justifies a security posture is load-bearing on review:
    anyone reasoning about widening the allowlist would have reasoned from a
    premise that stopped being true. These are cheap, offline pins so the
    false premise cannot come back silently.
    """

    def test_docstring_does_not_claim_absent_branch_protection(self) -> None:
        from sibyl.dispatch import automerge

        doc = (automerge.__doc__ or "").lower()
        # The phrase may appear ONLY inside the correction that quotes it.
        assert "corrected 2026-08-23" in doc, (
            "the B-5 correction block is missing — if this docstring was "
            "rewritten, re-state the branch-protection status or delete this test"
        )
        stale_claim = "the repo has **no github-side branch protection**"
        before_correction = doc.split("corrected 2026-08-23")[0]
        assert stale_claim not in before_correction, (
            "docstring asserts branch protection is absent OUTSIDE the "
            "correction block. It has been enabled since 2026-07-24; verify "
            "with: gh api repos/sibyl-o/sibyl/branches/main/protection"
        )

    def test_todos_records_the_waiver_as_struck(self) -> None:
        from pathlib import Path

        root = Path(__file__).resolve().parents[3]
        todos = root / "TODOS.md"
        if not todos.exists():  # pragma: no cover - layout guard
            import pytest

            pytest.skip("TODOS.md not present in this checkout")
        text = todos.read_text()
        assert "WAIVER STRUCK" in text, (
            "TODOS.md no longer records the §C8 branch-protection waiver as "
            "struck — automerge.py's docstring cites that disposition, so the "
            "two must not drift apart again"
        )
