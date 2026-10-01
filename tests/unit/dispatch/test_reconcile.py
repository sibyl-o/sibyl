"""Tests for :mod:`sibyl.dispatch.reconcile` — idle-time PR reconciliation.

Reconcile reruns unrelated-shard CI flakes, merges PRs that went green, and
escalates genuine failures. Because it can issue an unattended ``gh pr merge``
on a box with ``SIBYL_AUTODEV_AUTOMERGE=1`` and NO GitHub branch protection,
the load-bearing tests are the merge-safety invariants: MERGE requires positive
green evidence (never an empty/indeterminate check set), the merge gate is
independent of the flake classifier, and an operator decision is never
pre-empted.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from sibyl.dispatch import reconcile as rc
from sibyl.dispatch.queue import DispatchTask

# ---------------------------------------------------------------------------
# Pure classifier: classify_failure
# ---------------------------------------------------------------------------

SCRIPTS_DIFF = ["scripts/check_systemd_scope_crossing.py"]  # the real #720 diff
DOMAINS_DIFF = ["src/sibyl/domains/nfl/model.py"]
TRADING_DIFF = ["src/sibyl/trading/festina/allocator.py"]


@pytest.mark.parametrize(
    "check",
    [
        "secret-scan",
        "GitGuardian Security Checks",
        "workflow-lint",
        "lint",
        "typecheck",
        "config-validate",
        "Bandit SAST (GAP-7)",
        "OpenAPI spec drift gate",
    ],
)
def test_deterministic_gates_are_genuine(check: str) -> None:
    assert rc.classify_failure(check, SCRIPTS_DIFF) == rc.GENUINE
    assert rc.classify_failure(check, DOMAINS_DIFF) == rc.GENUINE


def test_domains_shard_unrelated_is_flake_the_720_case() -> None:
    assert rc.classify_failure("test (domains, tests/unit/domains)", SCRIPTS_DIFF) == rc.FLAKE


def test_domains_shard_related_is_genuine() -> None:
    assert rc.classify_failure("test (domains, tests/unit/domains)", DOMAINS_DIFF) == rc.GENUINE


def test_non_domains_shard_related_via_src() -> None:
    name = "test (non-domains, tests/unit/trading tests/unit/learning)"
    assert rc.classify_failure(name, TRADING_DIFF) == rc.GENUINE


def test_non_domains_shard_unrelated_scripts_is_flake() -> None:
    name = "test (non-domains, tests/unit/trading)"
    assert rc.classify_failure(name, SCRIPTS_DIFF) == rc.FLAKE


def test_non_domains_shard_domains_only_diff_is_flake() -> None:
    # a domains-only change is unrelated to the non-domains shard (carved out).
    name = "test (non-domains, tests/unit/trading)"
    assert rc.classify_failure(name, DOMAINS_DIFF) == rc.FLAKE


def test_non_domains_truncated_name_still_scopes_via_static_map() -> None:
    # gh ellipsizes the path list; we scope off the (untruncatable) shard token,
    # so truncation can't under-scope a genuinely-touched path.
    name = "test (non-domains, tests/unit/trading tests/unit/learning tests/unit/monitoring…)"
    assert rc.classify_failure(name, ["src/sibyl/positions/ledger.py"]) == rc.GENUINE
    assert rc.classify_failure(name, SCRIPTS_DIFF) == rc.FLAKE


@pytest.mark.parametrize("part", [1, 2, 3])
def test_a_non_domains_part_is_scoped_like_non_domains(part: int) -> None:
    # ci.yml splits non-domains into parts (2026-10-01); their check is `test (non-domains-K, K)`.
    name = f"test (non-domains-{part}, {part})"
    assert rc.classify_failure(name, TRADING_DIFF) == rc.GENUINE
    assert rc.classify_failure(name, SCRIPTS_DIFF) == rc.FLAKE
    assert rc.classify_failure(name, DOMAINS_DIFF) == rc.FLAKE


@pytest.mark.parametrize(
    "shard", ["non-domains-", "non-domains-0", "non-domains-x", "non-domainsx"]
)
def test_control_a_near_miss_token_still_escalates(shard: str) -> None:
    # Only `non-domains-<N>` is a part; anything else stays an unknown shard -> GENUINE.
    assert rc.classify_failure(f"test ({shard}, x)", SCRIPTS_DIFF) == rc.GENUINE


@pytest.mark.parametrize("check", ["ocaml", "test-deep", "integration / integration"])
def test_infra_flaky_shards_are_flake(check: str) -> None:
    assert rc.classify_failure(check, SCRIPTS_DIFF) == rc.FLAKE


def test_unknown_shard_token_escalates() -> None:
    # a future shard we don't model → can't prove unrelated → GENUINE.
    assert rc.classify_failure("test (brand-new-shard, tests/unit/x)", SCRIPTS_DIFF) == rc.GENUINE


def test_unknown_check_escalates() -> None:
    assert rc.classify_failure("some-new-mystery-check", SCRIPTS_DIFF) == rc.GENUINE


def test_run_id_extraction() -> None:
    c = rc.Check(
        name="x",
        bucket="fail",
        link="https://github.com/sibyl-o/sibyl/actions/runs/26971917677/job/79589093526",
    )
    assert c.run_id == "26971917677"
    assert rc.Check(name="x", bucket="fail", link="").run_id is None


# ---------------------------------------------------------------------------
# Check bucket semantics
# ---------------------------------------------------------------------------


def test_check_bucket_semantics() -> None:
    assert rc.Check("x", "pass").is_ok and rc.Check("x", "pass").is_pass
    assert rc.Check("x", "skipping").is_ok and not rc.Check("x", "skipping").is_pass
    assert rc.Check("x", "fail").is_fail
    assert rc.Check("x", "cancel").is_fail  # cancelled ≠ green
    assert rc.Check("x", "pending").is_pending
    assert rc.Check("x", "").is_pending
    # an unknown bucket is neither ok, fail, nor pending → blocks merge
    u = rc.Check("x", "neutral")
    assert not u.is_ok and not u.is_fail and not u.is_pending


# ---------------------------------------------------------------------------
# Pure decision: decide()
# ---------------------------------------------------------------------------


def _chk(name: str, bucket: str, run_id: str | None = "100") -> rc.Check:
    link = f"https://github.com/sibyl-o/sibyl/actions/runs/{run_id}/job/1" if run_id else ""
    return rc.Check(name=name, bucket=bucket, link=link)


def _decide(checks, diff=SCRIPTS_DIFF, *, safe=True, automerge=True, run_attempts=None):
    return rc.decide(
        checks, diff, safe=safe, automerge_enabled=automerge, run_attempts=run_attempts or {}
    )


def test_decide_all_green_safe_automerge_merges() -> None:
    assert (
        _decide([_chk("lint", "pass"), _chk("test (domains, tests/unit/domains)", "pass")]).action
        == rc.MERGE
    )


def test_decide_skipping_plus_pass_merges() -> None:
    assert (
        _decide(
            [_chk("test-deep", "skipping", None), _chk("lint", "pass")], diff=["docs/x.md"]
        ).action
        == rc.MERGE
    )


def test_decide_automerge_off_is_noop() -> None:
    assert _decide([_chk("lint", "pass")], automerge=False).action == rc.NOOP


def test_decide_unsafe_is_noop() -> None:
    assert _decide([_chk("lint", "pass")], diff=DOMAINS_DIFF, safe=False).action == rc.NOOP


def test_decide_empty_checks_never_merges() -> None:
    # Fail-closed: no CI evidence ⇒ never auto-merge (the one hole review found).
    assert _decide([]).action == rc.NOOP


def test_decide_all_skipping_no_pass_never_merges() -> None:
    # zero real pass ⇒ no positive green evidence ⇒ no merge.
    assert _decide([_chk("a", "skipping", None), _chk("b", "skipping", None)]).action == rc.NOOP


def test_decide_unknown_bucket_blocks_merge() -> None:
    # a pass alongside an unrecognized bucket is indeterminate ⇒ no merge.
    assert _decide([_chk("a", "pass"), _chk("b", "neutral")]).action == rc.NOOP


def test_decide_pending_only_waits() -> None:
    assert _decide([_chk("lint", "pending")]).action == rc.WAIT


def test_decide_failing_with_pending_waits() -> None:
    # don't rerun while CI is still settling (also avoids gh rejecting an
    # incomplete run).
    checks = [
        _chk("test (domains, tests/unit/domains)", "fail", "5"),
        _chk("test-deep", "pending", "6"),
    ]
    assert _decide(checks).action == rc.WAIT


def test_decide_unrelated_flake_reruns_attempt1() -> None:
    checks = [_chk("test (domains, tests/unit/domains)", "fail", "555"), _chk("lint", "pass")]
    d = _decide(checks, run_attempts={"555": 1})
    assert d.action == rc.RERUN and d.rerun_run_ids == ["555"]


def test_decide_flake_attempt2_escalates() -> None:
    checks = [_chk("test (domains, tests/unit/domains)", "fail", "555")]
    assert _decide(checks, run_attempts={"555": 2}).action == rc.ESCALATE


def test_decide_per_run_bound_reruns_only_fresh_run() -> None:
    # two flakes on distinct runs: one already reran (attempt 2), one fresh.
    checks = [
        _chk("test (domains, tests/unit/domains)", "fail", "111"),  # fresh
        _chk("ocaml", "fail", "222"),  # already reran
    ]
    d = _decide(checks, run_attempts={"111": 1, "222": 2})
    assert d.action == rc.RERUN and d.rerun_run_ids == ["111"]  # NOT 222


def test_decide_genuine_failure_escalates_never_reruns() -> None:
    d = _decide([_chk("typecheck", "fail", "555")])
    assert d.action == rc.ESCALATE and d.rerun_run_ids == []


def test_decide_mixed_flake_and_genuine_escalates() -> None:
    checks = [
        _chk("test (domains, tests/unit/domains)", "fail", "1"),  # flake
        _chk("typecheck", "fail", "2"),  # genuine
    ]
    assert _decide(checks).action == rc.ESCALATE


def test_decide_flake_no_run_id_escalates() -> None:
    assert _decide([_chk("test (domains, tests/unit/domains)", "fail", None)]).action == rc.ESCALATE


def test_decide_mixed_flake_partial_run_id_escalates() -> None:
    # one flake has a run id, another doesn't → escalate (don't half-rerun).
    checks = [
        _chk("test (domains, tests/unit/domains)", "fail", "555"),
        _chk("ocaml", "fail", None),
    ]
    assert _decide(checks).action == rc.ESCALATE


def test_decide_cancelled_check_never_merges() -> None:
    checks = [_chk("test (domains, tests/unit/domains)", "cancel", "9"), _chk("lint", "pass")]
    d = _decide(checks, run_attempts={"9": 1})
    assert d.action != rc.MERGE
    assert d.action == rc.RERUN  # unrelated cancel → flake → rerun


def test_safety_invariant_never_merge_while_any_check_fails() -> None:
    # Exhaustive: across fail kinds / attempts / safety, MERGE requires zero fails.
    for kind in ["test (domains, tests/unit/domains)", "typecheck", "ocaml", "x"]:
        for bucket in ["fail", "cancel"]:
            for attempt in (1, 2):
                for safe in (False, True):
                    checks = [_chk(kind, bucket, "9"), _chk("lint", "pass")]
                    d = _decide(checks, safe=safe, run_attempts={"9": attempt})
                    assert d.action != rc.MERGE, f"MERGE leaked: {kind}/{bucket}"


# ---------------------------------------------------------------------------
# Orchestration: reconcile_open_prs with injected gh + queue
# ---------------------------------------------------------------------------


def _task(dispatch_id: int, pr_num: int, *, merge_action: str = "ci_failed") -> DispatchTask:
    return DispatchTask(
        dispatch_id=dispatch_id,
        parent_session="test",
        subtask_brief="AD task",
        payload={},
        status="completed",
        priority=5,
        retry_count=0,
        created_at=datetime.now(UTC),
        pr_url=f"https://github.com/sibyl-o/sibyl/pull/{pr_num}",
        outcome={"merge_action": merge_action, "branch": f"claude/dispatch-{dispatch_id}"},
    )


class FakeQueue:
    def __init__(self, tasks: list[DispatchTask]) -> None:
        self._tasks = tasks
        self.journaled: list[tuple[int, dict]] = []

    def list_tasks(self, *, limit: int = 50) -> list[DispatchTask]:
        return self._tasks[:limit]

    def merge_outcome(self, dispatch_id: int, patch: dict) -> None:
        self.journaled.append((dispatch_id, patch))


class FakeGh:
    """Configurable gh runner keyed by PR number string. ``_attempts`` maps run
    id → attempt; a PR spec with ``checks_error: True`` makes pr checks fail."""

    def __init__(self, prs: dict[str, dict]) -> None:
        self.prs = prs
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str]) -> tuple[int, str, str]:
        self.calls.append(args)
        if args[:2] == ["pr", "view"]:
            pr, field = args[2], args[4]
            spec = self.prs.get(pr, {})
            if field == "state":
                return 0, json.dumps({"state": spec.get("state", "OPEN")}), ""
            if field == "files":
                return 0, json.dumps({"files": [{"path": p} for p in spec.get("files", [])]}), ""
        if args[:2] == ["pr", "checks"]:
            spec = self.prs.get(args[2], {})
            if spec.get("checks_error"):
                return 1, "", "could not fetch checks"  # gh error → empty stdout
            return 0, json.dumps(spec.get("checks", [])), ""
        if args[:2] == ["run", "view"]:
            return 0, json.dumps({"attempt": self.prs.get("_attempts", {}).get(args[2], 1)}), ""
        if args[:2] == ["run", "rerun"]:
            return 0, "", ""
        if args[:2] == ["pr", "merge"]:
            return 0, "merged", ""
        return 1, "", f"unhandled: {args}"

    def did(self, *prefix: str) -> bool:
        return any(c[: len(prefix)] == list(prefix) for c in self.calls)


def _check(name: str, bucket: str, run_id: str | None = "100") -> dict:
    link = f"https://github.com/sibyl-o/sibyl/actions/runs/{run_id}/job/1" if run_id else ""
    return {"name": name, "bucket": bucket, "state": bucket.upper(), "link": link, "workflow": "CI"}


def _run(queue, gh, *, operator_decided=frozenset()):
    return rc.reconcile_open_prs(
        queue=queue, gh_runner=gh, automerge_enabled=True, operator_decided=set(operator_decided)
    )


def test_reconcile_720_flake_triggers_rerun() -> None:
    gh = FakeGh(
        {
            "720": {
                "state": "OPEN",
                "files": ["scripts/check_systemd_scope_crossing.py"],
                "checks": [
                    _check("test (domains, tests/unit/domains)", "fail", "555"),
                    _check("lint", "pass"),
                ],
            },
            "_attempts": {"555": 1},
        }
    )
    q = FakeQueue([_task(19, 720)])
    counts = _run(q, gh)
    assert counts[rc.RERUN] == 1
    assert gh.did("run", "rerun", "555", "--failed")
    assert not gh.did("pr", "merge", "720", "--squash")
    assert q.journaled[0][1]["reconcile"]["last_action"] == rc.RERUN


def test_reconcile_green_safe_pr_merges_and_marks_merged() -> None:
    gh = FakeGh(
        {
            "721": {
                "state": "OPEN",
                "files": ["docs/runbooks/foo.md"],
                "checks": [_check("lint", "pass")],
            }
        }
    )
    q = FakeQueue([_task(20, 721)])
    counts = _run(q, gh)
    assert counts[rc.MERGE] == 1
    assert gh.did("pr", "merge", "721", "--squash")
    # fix 7: drops out of the candidate set next pass
    assert q.journaled[0][1]["merge_action"] == "merged"


def test_reconcile_merge_deferred_when_operator_decided() -> None:
    # operator confirmed/denied this PR → reconcile must not pre-empt it.
    gh = FakeGh(
        {"721": {"state": "OPEN", "files": ["docs/x.md"], "checks": [_check("lint", "pass")]}}
    )
    q = FakeQueue([_task(20, 721)])
    counts = _run(q, gh, operator_decided={"20"})
    assert counts["skipped"] == 1
    assert not gh.did("pr", "merge", "721", "--squash")


def test_reconcile_merge_deferred_when_operator_lookup_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # When the operator-decision lookup itself fails it returns None → reconcile
    # must fail CLOSED (defer every merge), never override a possible veto.
    monkeypatch.setattr(rc, "_operator_decided_dispatch_ids", lambda: None)
    gh = FakeGh(
        {"721": {"state": "OPEN", "files": ["docs/x.md"], "checks": [_check("lint", "pass")]}}
    )
    q = FakeQueue([_task(20, 721)])
    counts = rc.reconcile_open_prs(queue=q, gh_runner=gh, automerge_enabled=True)  # triggers lookup
    assert counts["skipped"] == 1
    assert not gh.did("pr", "merge", "721", "--squash")


def test_reconcile_gh_check_error_skips_never_merges() -> None:
    # the one hole review found: a checks fetch error must NOT read as green.
    gh = FakeGh({"730": {"state": "OPEN", "files": ["docs/x.md"], "checks_error": True}})
    q = FakeQueue([_task(30, 730)])
    counts = _run(q, gh)
    assert counts["skipped"] == 1
    assert not gh.did("pr", "merge", "730", "--squash")


def test_reconcile_already_reran_flake_escalates() -> None:
    gh = FakeGh(
        {
            "720": {
                "state": "OPEN",
                "files": ["scripts/check_x.py"],
                "checks": [_check("test (domains, tests/unit/domains)", "fail", "555")],
            },
            "_attempts": {"555": 2},
        }
    )
    q = FakeQueue([_task(19, 720)])
    counts = _run(q, gh)
    assert counts[rc.ESCALATE] == 1
    assert not gh.did("run", "rerun", "555", "--failed")


def test_reconcile_genuine_escalates_no_rerun_no_merge() -> None:
    gh = FakeGh(
        {
            "730": {
                "state": "OPEN",
                "files": ["scripts/check_x.py"],
                "checks": [_check("typecheck", "fail", "777")],
            }
        }
    )
    q = FakeQueue([_task(30, 730)])
    counts = _run(q, gh)
    assert counts[rc.ESCALATE] == 1
    assert not gh.did("run", "rerun", "777", "--failed")
    assert not gh.did("pr", "merge", "730", "--squash")


def test_reconcile_closed_pr_marked_terminal_and_skipped() -> None:
    # A PR merged out-of-band (inline path / operator ✅) → skipped AND flagged
    # terminal so it drops out of the candidate set next pass.
    gh = FakeGh({"700": {"state": "MERGED", "files": [], "checks": []}})
    q = FakeQueue([_task(5, 700)])
    counts = _run(q, gh)
    assert counts["skipped"] == 1
    assert not gh.did("pr", "checks", "700")
    assert q.journaled[0][1]["reconcile"]["terminal"] is True
    assert q.journaled[0][1]["reconcile"]["last_state"] == "MERGED"


def test_reconcile_terminal_flagged_task_not_a_candidate() -> None:
    # Once flagged terminal, the task is no longer scanned at all (no gh calls).
    t = _task(6, 701)
    t.outcome = {**(t.outcome or {}), "reconcile": {"terminal": True, "last_state": "MERGED"}}
    gh = FakeGh({"701": {"state": "MERGED"}})
    _run(FakeQueue([t]), gh)
    assert gh.calls == []  # never even fetched its state


def test_reconcile_skips_already_merged_tasks() -> None:
    q = FakeQueue([_task(1, 100, merge_action="merged")])
    gh = FakeGh({})
    _run(q, gh)
    assert gh.calls == []


def test_reconcile_disabled_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rc, "RECONCILE_ENABLED", False)
    assert _run(FakeQueue([]), FakeGh({})) == {"disabled": 1}


def test_reconcile_per_pr_error_does_not_stall_others() -> None:
    class BoomGh(FakeGh):
        def __call__(self, args: list[str]) -> tuple[int, str, str]:
            if args[:2] == ["pr", "view"] and args[2] == "801":
                raise RuntimeError("gh blew up")
            return super().__call__(args)

    gh = BoomGh(
        {"802": {"state": "OPEN", "files": ["docs/x.md"], "checks": [_check("lint", "pass")]}}
    )
    q = FakeQueue([_task(11, 801), _task(12, 802)])
    counts = _run(q, gh)
    assert counts["errors"] == 1  # 801
    assert counts[rc.MERGE] == 1  # 802 still processed
