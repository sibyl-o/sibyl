"""Tests for :mod:`sibyl.monitoring.incident_reconcile`.

Covers the two runtime functions the P1b close-sweep timer drives:

* ``run_close_sweep`` / ``run_ttl_close_sweep`` / ``run_supersede_sweep`` —
  store.close FIRST, then gh.close: PG is the system of record, so a GitHub
  failure is logged and counted and never keeps the incident open; reconcile's
  re-close pass (c) closes the issue later.
* ``run_reconcile`` — phase-ordered PG<->GitHub healing (create/adopt capped,
  view-verified operator-close, closed-PG/open-GH re-close), each phase
  isolating a single bad incident from aborting the rest of the pass.

Also covers the ``scripts/incident_sweep.py`` CLI's disabled-gate short
circuit (loaded via ``importlib.util`` per the ``test_backtest_sweep_cli.py``
pattern — the repo does not otherwise import ``scripts.*`` as a package).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

from sibyl.monitoring.incident_github import GitHubError
from sibyl.monitoring.incident_reconcile import (
    ProjectionTally,
    run_close_sweep,
    run_reconcile,
    run_supersede_sweep,
    run_ttl_close_sweep,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "incident_sweep.py"


@pytest.fixture(scope="module")
def sweep_cli():
    spec = importlib.util.spec_from_file_location("sibyl_incident_sweep_cli", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["sibyl_incident_sweep_cli"] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# run_close_sweep
# ---------------------------------------------------------------------------


def test_close_sweep_closes_pg_before_gh_for_due_incident_with_issue() -> None:
    manager = Mock()
    store = manager.store
    client = manager.client

    store.due_closes.return_value = [1]
    store.get.return_value = {"id": 1, "gh_issue_number": 42}
    store.close.return_value = True

    closed = run_close_sweep(store, client, stability_seconds=900)

    assert closed == 1
    call_names = [c[0] for c in manager.mock_calls]
    gh_close_idx = call_names.index("client.close")
    pg_close_idx = call_names.index("store.close")
    assert pg_close_idx < gh_close_idx
    client.close.assert_called_once_with(42, "Auto-resolved (recovered).")
    store.close.assert_called_once_with(1, close_reason="auto_resolved")


def test_close_sweep_gh_error_still_closes_pg_and_counts_it(caplog) -> None:
    """A GitHub failure must not hold the system of record open: the PG close
    lands, counts, and the failed projection is logged for reconcile (c)."""
    store = MagicMock()
    client = MagicMock()
    store.due_closes.return_value = [1]
    store.get.return_value = {"id": 1, "gh_issue_number": 42}
    store.close.return_value = True
    client.close.side_effect = GitHubError("HTTP 401: Bad credentials")

    with caplog.at_level("WARNING", logger="sibyl.monitoring.incident_reconcile"):
        closed = run_close_sweep(store, client, stability_seconds=900)

    assert closed == 1
    store.close.assert_called_once_with(1, close_reason="auto_resolved")
    assert "GitHub close failed for 1 of 1" in caplog.text


def test_close_sweep_refused_pg_close_never_touches_github() -> None:
    """A row the store will not close (no longer active) keeps its issue. The
    old GitHub-first order closed the issue anyway, leaving an active row with
    a closed issue that reconcile (b) then marked operator_resolved."""
    store = MagicMock()
    client = MagicMock()
    store.due_closes.return_value = [1]
    store.get.return_value = {"id": 1, "gh_issue_number": 42}
    store.close.return_value = False

    closed = run_close_sweep(store, client, stability_seconds=900)

    assert closed == 0
    client.close.assert_not_called()


def test_close_sweep_non_github_projection_error_still_counts_the_pg_close() -> None:
    """Any exception from the projection (a missing gh binary, a timeout) comes
    after the PG commit, so it is a projection failure, not a failed close."""
    store = MagicMock()
    client = MagicMock()
    store.due_closes.return_value = [1, 2]
    store.get.side_effect = lambda i: {"id": i, "gh_issue_number": 40 + i}
    store.close.return_value = True
    client.close.side_effect = FileNotFoundError("gh")

    closed = run_close_sweep(store, client, stability_seconds=900)

    assert closed == 2
    assert client.close.call_count == 2


def test_close_sweep_no_issue_number_skips_gh_close_but_closes_pg() -> None:
    store = MagicMock()
    client = MagicMock()
    store.due_closes.return_value = [1]
    store.get.return_value = {"id": 1, "gh_issue_number": None}
    store.close.return_value = True

    closed = run_close_sweep(store, client, stability_seconds=900)

    assert closed == 1
    client.close.assert_not_called()
    store.close.assert_called_once_with(1, close_reason="auto_resolved")


def test_close_sweep_one_bad_incident_does_not_abort_the_rest() -> None:
    store = MagicMock()
    client = MagicMock()
    store.due_closes.return_value = [1, 2]

    def _get(inc_id):
        if inc_id == 1:
            raise RuntimeError("db hiccup")
        return {"id": 2, "gh_issue_number": None}

    store.get.side_effect = _get
    store.close.return_value = True

    closed = run_close_sweep(store, client, stability_seconds=900)

    assert closed == 1
    store.close.assert_called_once_with(2, close_reason="auto_resolved")


def test_close_sweep_store_close_returning_false_not_counted() -> None:
    store = MagicMock()
    client = MagicMock()
    store.due_closes.return_value = [1]
    store.get.return_value = {"id": 1, "gh_issue_number": None}
    store.close.return_value = False

    closed = run_close_sweep(store, client, stability_seconds=900)

    assert closed == 0


# ---------------------------------------------------------------------------
# run_ttl_close_sweep — TTL/manual-close fallback (spec §7.6, OPS 2026-07)
# ---------------------------------------------------------------------------


def test_ttl_close_sweep_closes_stale_incident_pg_before_gh() -> None:
    manager = Mock()
    store = manager.store
    client = manager.client
    store.ttl_due_closes.return_value = [7]
    store.get.return_value = {"id": 7, "gh_issue_number": 88}
    store.close.return_value = True

    closed = run_ttl_close_sweep(store, client, ttl_seconds=259200)

    assert closed == 1
    store.ttl_due_closes.assert_called_once_with(259200)
    call_names = [c[0] for c in manager.mock_calls]
    assert call_names.index("store.close") < call_names.index("client.close")
    # ttl_expired, NOT auto_resolved: a stale close is not an observed recovery
    # (migration 059).
    store.close.assert_called_once_with(7, close_reason="ttl_expired")
    # The gh close comment must mark this as a TTL/stale close, not a recovery.
    comment = client.close.call_args[0][1].lower()
    assert "stale" in comment or "ttl" in comment


def test_ttl_close_sweep_gh_error_still_closes_in_pg(caplog) -> None:
    """The 2026-11 failure: GitHub answered 401 to every close, so the old
    GitHub-first order `continue`d and no TTL close could ever land. PG now
    closes first; the projection failure is logged and counted."""
    store = MagicMock()
    client = MagicMock()
    store.ttl_due_closes.return_value = [7, 8]
    store.get.side_effect = lambda i: {"id": i, "gh_issue_number": 80 + i}
    store.close.return_value = True
    client.close.side_effect = GitHubError("gh issue close failed rc=1: HTTP 401")

    with caplog.at_level("WARNING", logger="sibyl.monitoring.incident_reconcile"):
        closed = run_ttl_close_sweep(store, client, ttl_seconds=259200)

    assert closed == 2
    assert [c.args for c in store.close.call_args_list] == [(7,), (8,)]
    for c in store.close.call_args_list:
        assert c.kwargs == {"close_reason": "ttl_expired"}
    assert "GitHub close failed for 2 of 2" in caplog.text
    assert "#87" in caplog.text and "#88" in caplog.text


def test_ttl_close_then_reconcile_recloses_the_orphan_issue() -> None:
    """End to end over one sweep's two steps: the TTL close leaves the issue
    open when GitHub fails, and the next reconcile pass (c) closes it."""
    store = MagicMock()
    client = MagicMock()
    store.ttl_due_closes.return_value = [7]
    store.get.return_value = {"id": 7, "gh_issue_number": 88}
    store.close.return_value = True
    client.close.side_effect = GitHubError("401")
    assert run_ttl_close_sweep(store, client, ttl_seconds=259200) == 1

    client.close.side_effect = None
    client.close.reset_mock()
    client.list_open_incident_issues.return_value = [{"number": 88}]
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = [{"id": 7, "gh_issue_number": 88}]
    stats = run_reconcile(store, client)

    assert stats["reclosed"] == 1
    client.close.assert_called_once_with(88, "Closing (PG resolved).")


def test_ttl_close_sweep_no_issue_number_still_closes_pg() -> None:
    store = MagicMock()
    client = MagicMock()
    store.ttl_due_closes.return_value = [7]
    store.get.return_value = {"id": 7, "gh_issue_number": None}
    store.close.return_value = True

    closed = run_ttl_close_sweep(store, client, ttl_seconds=259200)

    assert closed == 1
    client.close.assert_not_called()
    store.close.assert_called_once_with(7, close_reason="ttl_expired")


# ---------------------------------------------------------------------------
# run_reconcile — phase (a) create/adopt, capped
# ---------------------------------------------------------------------------


def test_reconcile_create_pass_capped_at_max_creates() -> None:
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = []
    store.incidents_needing_issue.return_value = [
        {"id": i, "signature_hash": f"sig{i}"} for i in range(8)
    ]
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = []

    fresh_numbers = iter(range(100, 200))

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "sibyl.monitoring.incident_reconcile.ensure_issue",
            lambda client, store, inc_id, open_issues=None, allow_create=False: next(fresh_numbers),
        )
        stats = run_reconcile(store, client, max_creates=5)

    assert stats["creates"] == 5


def test_reconcile_create_pass_uses_ensure_issue_chokepoint() -> None:
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = []
    store.incidents_needing_issue.return_value = [{"id": 1, "signature_hash": "sigA"}]
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = []

    calls = []

    def _fake_ensure_issue(client_arg, store_arg, inc_id, open_issues=None, allow_create=False):
        calls.append((client_arg, store_arg, inc_id))
        return 55

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sibyl.monitoring.incident_reconcile.ensure_issue", _fake_ensure_issue)
        stats = run_reconcile(store, client, max_creates=5)

    assert calls == [(client, store, 1)]
    assert stats["creates"] == 1


def test_reconcile_create_pass_passes_allow_create_true_explicitly() -> None:
    """run_reconcile is the ONLY caller in the system authorized to create a
    new GitHub issue — it must pass allow_create=True explicitly (never rely
    on ensure_issue's fail-closed default). Regression guard against a future
    edit accidentally dropping the system's only opt-in.
    docs/superpowers/specs/2026-07-26-incident-sweep-only-create-design.md
    §5.3."""
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = []
    store.incidents_needing_issue.return_value = [{"id": 1, "signature_hash": "sigA"}]
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = []

    calls = []

    def _fake_ensure_issue(client_arg, store_arg, inc_id, open_issues=None, allow_create=False):
        calls.append(allow_create)
        return 55

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sibyl.monitoring.incident_reconcile.ensure_issue", _fake_ensure_issue)
        run_reconcile(store, client, max_creates=5)

    assert calls == [True]


def test_reconcile_create_not_counted_when_ensure_issue_returns_already_open_number() -> None:
    """An adopt-by-marker hit that resolves to a number already in the open
    set is not a NEW creation — don't double-count it."""
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = [{"number": 7, "title": "t", "body": "b"}]
    store.incidents_needing_issue.return_value = [{"id": 1, "signature_hash": "sigA"}]
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = []

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "sibyl.monitoring.incident_reconcile.ensure_issue",
            lambda client, store, inc_id, open_issues=None, allow_create=False: 7,
        )
        stats = run_reconcile(store, client, max_creates=5)

    assert stats["creates"] == 0


def test_reconcile_create_pass_stops_after_consecutive_failures() -> None:
    """A sustained GitHub outage/rate-limit (ensure_issue always returns None)
    must trip the circuit breaker after 3 consecutive failures instead of
    hammering the endpoint once per needing-issue incident."""
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = []
    store.incidents_needing_issue.return_value = [
        {"id": i, "signature_hash": f"sig{i}"} for i in range(10)
    ]
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = []

    calls: list[int] = []

    def _fake_ensure_issue(client_arg, store_arg, inc_id, open_issues=None, allow_create=False):
        calls.append(inc_id)
        return None

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sibyl.monitoring.incident_reconcile.ensure_issue", _fake_ensure_issue)
        stats = run_reconcile(store, client, max_creates=5)

    assert len(calls) == 3
    assert stats["creates"] == 0


def test_reconcile_isolated_failure_does_not_trip_breaker() -> None:
    """One None among otherwise-successful ensure_issue calls must not trip
    the breaker — only a RUN of consecutive failures should."""
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = []
    store.incidents_needing_issue.return_value = [
        {"id": i, "signature_hash": f"sig{i}"} for i in range(5)
    ]
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = []

    results = iter([None, 11, 12, 13, 14])
    calls: list[int] = []

    def _fake_ensure_issue(client_arg, store_arg, inc_id, open_issues=None, allow_create=False):
        calls.append(inc_id)
        return next(results)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sibyl.monitoring.incident_reconcile.ensure_issue", _fake_ensure_issue)
        stats = run_reconcile(store, client, max_creates=5)

    assert len(calls) == 5
    assert stats["creates"] == 4


def test_reconcile_create_pass_one_bad_incident_does_not_abort_rest() -> None:
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = []
    store.incidents_needing_issue.return_value = [
        {"id": 1, "signature_hash": "sigA"},
        {"id": 2, "signature_hash": "sigB"},
    ]
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = []

    def _fake_ensure_issue(client_arg, store_arg, inc_id, open_issues=None, allow_create=False):
        if inc_id == 1:
            raise RuntimeError("boom")
        return 99

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sibyl.monitoring.incident_reconcile.ensure_issue", _fake_ensure_issue)
        stats = run_reconcile(store, client, max_creates=5)

    assert stats["creates"] == 1


# ---------------------------------------------------------------------------
# run_reconcile — phase (b) operator-close, view-verified
# ---------------------------------------------------------------------------


def test_reconcile_marks_operator_resolved_when_missing_from_list_and_view_confirms_closed() -> (
    None
):
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = []
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = [{"id": 3, "gh_issue_number": 42}]
    store.closed_with_issue.return_value = []
    client.issue_state.return_value = "CLOSED"

    stats = run_reconcile(store, client)

    client.issue_state.assert_called_once_with(42)
    store.mark_operator_resolved.assert_called_once_with(3)
    assert stats["operator_resolved"] == 1


@pytest.mark.parametrize("view_state", [None, "OPEN"])
def test_reconcile_does_not_mark_operator_resolved_without_view_confirmation(view_state) -> None:
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = []
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = [{"id": 3, "gh_issue_number": 42}]
    store.closed_with_issue.return_value = []
    client.issue_state.return_value = view_state

    stats = run_reconcile(store, client)

    store.mark_operator_resolved.assert_not_called()
    assert stats["operator_resolved"] == 0


def test_reconcile_skips_issue_state_check_when_number_in_open_set() -> None:
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = [{"number": 42, "title": "t", "body": "b"}]
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = [{"id": 3, "gh_issue_number": 42}]
    store.closed_with_issue.return_value = []

    stats = run_reconcile(store, client)

    client.issue_state.assert_not_called()
    store.mark_operator_resolved.assert_not_called()
    assert stats["operator_resolved"] == 0


def test_reconcile_operator_close_pass_one_bad_incident_does_not_abort_rest() -> None:
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = []
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = [
        {"id": 3, "gh_issue_number": 42},
        {"id": 4, "gh_issue_number": 43},
    ]
    store.closed_with_issue.return_value = []

    def _issue_state(number):
        if number == 42:
            raise RuntimeError("boom")
        return "CLOSED"

    client.issue_state.side_effect = _issue_state

    stats = run_reconcile(store, client)

    store.mark_operator_resolved.assert_called_once_with(4)
    assert stats["operator_resolved"] == 1


# ---------------------------------------------------------------------------
# run_reconcile — phase (c) closed-PG / open-GH orphan re-close
# ---------------------------------------------------------------------------


def test_reconcile_recloses_closed_pg_open_gh_orphan() -> None:
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = [{"number": 9, "title": "t", "body": "b"}]
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = [{"id": 5, "gh_issue_number": 9}]

    stats = run_reconcile(store, client)

    client.close.assert_called_once_with(9, "Closing (PG resolved).")
    assert stats["reclosed"] == 1


def test_reconcile_reclose_swallows_github_error() -> None:
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = [{"number": 9, "title": "t", "body": "b"}]
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = [{"id": 5, "gh_issue_number": 9}]
    client.close.side_effect = GitHubError("boom")

    stats = run_reconcile(store, client)

    assert stats["reclosed"] == 0


def test_reconcile_no_reclose_when_issue_not_in_open_set() -> None:
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = []
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = [{"id": 5, "gh_issue_number": 9}]

    stats = run_reconcile(store, client)

    client.close.assert_not_called()
    assert stats["reclosed"] == 0


def test_reconcile_c_skips_issue_owned_by_a_live_incident_after_reopen() -> None:
    """After a D4 reopen, a PRIOR closed row and the NEW active row can BOTH
    hold gh_issue_number=5 (the reopened issue). Phase (c) must not re-close
    it — that would clobber the live issue, and phase (b) would then falsely
    mark the active row operator_resolved."""
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = [{"number": 5, "title": "t", "body": "b"}]
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = [{"id": 2, "gh_issue_number": 5}]
    store.closed_with_issue.return_value = [{"id": 1, "gh_issue_number": 5}]

    stats = run_reconcile(store, client)

    client.close.assert_not_called()
    assert stats["reclosed"] == 0


def test_reconcile_c_recloses_issue_not_owned_by_any_active_incident() -> None:
    """Control: an orphaned closed-PG/open-GH issue NOT owned by any active
    incident is still re-closed (the active_nums guard must not over-trigger
    and suppress legitimate re-closes)."""
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = [{"number": 9, "title": "t", "body": "b"}]
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = [{"id": 5, "gh_issue_number": 9}]

    stats = run_reconcile(store, client)

    client.close.assert_called_once_with(9, "Closing (PG resolved).")
    assert stats["reclosed"] == 1


def test_reconcile_reclose_pass_one_bad_incident_does_not_abort_rest() -> None:
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = [
        {"number": 9, "title": "t", "body": "b"},
        {"number": 10, "title": "t", "body": "b"},
    ]
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = [
        {"id": 5, "gh_issue_number": 9},
        {"id": 6, "gh_issue_number": 10},
    ]

    def _close(number, comment):
        if number == 9:
            raise RuntimeError("boom")

    client.close.side_effect = _close

    stats = run_reconcile(store, client)

    assert stats["reclosed"] == 1


# ---------------------------------------------------------------------------
# run_reconcile — stats shape
# ---------------------------------------------------------------------------


def test_reconcile_returns_full_stats_dict() -> None:
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = [
        {"number": 1, "title": "t", "body": "b"},
        {"number": 2, "title": "t", "body": "b"},
    ]
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = []

    stats = run_reconcile(store, client)

    assert stats == {
        "open_issues": 2,
        "creates": 0,
        "operator_resolved": 0,
        "reclosed": 0,
    }


# ---------------------------------------------------------------------------
# scripts/incident_sweep.py — disabled gate
# ---------------------------------------------------------------------------


def test_sweep_cli_returns_3_when_both_flags_unset(sweep_cli, monkeypatch) -> None:
    monkeypatch.delenv("SIBYL_INCIDENTS_ENABLED", raising=False)
    monkeypatch.delenv("SIBYL_INCIDENTS_GITHUB", raising=False)

    assert sweep_cli.main() == 3


def test_sweep_cli_returns_3_when_only_enabled_set(sweep_cli, monkeypatch) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.delenv("SIBYL_INCIDENTS_GITHUB", raising=False)

    assert sweep_cli.main() == 3


def test_sweep_cli_returns_3_when_only_github_set(sweep_cli, monkeypatch) -> None:
    monkeypatch.delenv("SIBYL_INCIDENTS_ENABLED", raising=False)
    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")

    assert sweep_cli.main() == 3


def test_sweep_cli_returns_3_when_enabled_but_no_gh_client(sweep_cli, monkeypatch) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    monkeypatch.setattr(sweep_cli.GitHubClient, "from_env", classmethod(lambda cls: None))

    assert sweep_cli.main() == 3


def test_sweep_cli_runs_sweep_and_reconcile_under_lock(sweep_cli, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_SWEEP_LOCK", str(tmp_path / "sweep.lock"))

    fake_client = MagicMock()
    monkeypatch.setattr(sweep_cli.GitHubClient, "from_env", classmethod(lambda cls: fake_client))
    monkeypatch.setattr(sweep_cli, "IncidentStore", MagicMock())

    calls: dict[str, object] = {}

    def _fake_close_sweep(store, client, *, stability_seconds, tally=None):
        calls["close_sweep"] = (store, client, stability_seconds)
        return 2

    def _fake_reconcile(store, client, **kwargs):
        calls["reconcile"] = (store, client)
        return {"open_issues": 1, "creates": 0, "operator_resolved": 0, "reclosed": 0}

    monkeypatch.setattr(sweep_cli, "run_close_sweep", _fake_close_sweep)
    monkeypatch.setattr(sweep_cli, "run_reconcile", _fake_reconcile)

    assert sweep_cli.main() == 0
    assert "close_sweep" in calls
    assert "reconcile" in calls


def test_sweep_cli_skips_when_lock_already_held(sweep_cli, monkeypatch, tmp_path) -> None:
    import fcntl

    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    lock_path = tmp_path / "sweep.lock"
    monkeypatch.setenv("SIBYL_INCIDENTS_SWEEP_LOCK", str(lock_path))

    fake_client = MagicMock()
    monkeypatch.setattr(sweep_cli.GitHubClient, "from_env", classmethod(lambda cls: fake_client))
    monkeypatch.setattr(sweep_cli, "IncidentStore", MagicMock())
    monkeypatch.setattr(sweep_cli, "run_close_sweep", MagicMock())
    monkeypatch.setattr(sweep_cli, "run_reconcile", MagicMock())

    holder = open(lock_path, "w")
    try:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert sweep_cli.main() == 0
        sweep_cli.run_close_sweep.assert_not_called()
    finally:
        fcntl.flock(holder.fileno(), fcntl.LOCK_UN)
        holder.close()


def test_sweep_cli_fail_soft_returns_1_on_unexpected_error(
    sweep_cli, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_SWEEP_LOCK", str(tmp_path / "sweep.lock"))

    fake_client = MagicMock()
    monkeypatch.setattr(sweep_cli.GitHubClient, "from_env", classmethod(lambda cls: fake_client))

    def _boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(sweep_cli, "IncidentStore", _boom)

    assert sweep_cli.main() == 1


# ---------------------------------------------------------------------------
# Sweep window env parsing (panel review, #1544)
# ---------------------------------------------------------------------------


def test_window_env_valid_value_is_used(sweep_cli, monkeypatch) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_TTL_S", "3600")
    assert sweep_cli._window_env("SIBYL_INCIDENTS_TTL_S", "259200") == 3600


def test_window_env_missing_falls_back_to_default(sweep_cli, monkeypatch) -> None:
    monkeypatch.delenv("SIBYL_INCIDENTS_TTL_S", raising=False)
    assert sweep_cli._window_env("SIBYL_INCIDENTS_TTL_S", "259200") == 259200


def test_window_env_malformed_falls_back_instead_of_raising(sweep_cli, monkeypatch) -> None:
    """A typo'd window must not crash the sweep.

    An unguarded int() raised before run_reconcile, so a malformed value
    silently disabled PG<->GitHub reconciliation on EVERY timer tick.
    """
    monkeypatch.setenv("SIBYL_INCIDENTS_TTL_S", "not-a-number")
    assert sweep_cli._window_env("SIBYL_INCIDENTS_TTL_S", "259200") == 259200


@pytest.mark.parametrize("bad", ["0", "-1", "-259200"])
def test_window_env_non_positive_is_refused(sweep_cli, monkeypatch, bad) -> None:
    """Zero/negative must be refused, not honoured.

    `last_seen_at < now() - 0s` matches EVERY active incident, so a stray 0
    would mass-close the whole live incident set on one sweep.
    """
    monkeypatch.setenv("SIBYL_INCIDENTS_TTL_S", bad)
    assert sweep_cli._window_env("SIBYL_INCIDENTS_TTL_S", "259200") == 259200


# ---------------------------------------------------------------------------
# run_supersede_sweep — growing unit-liveness sets (follow-up to #1544)
# ---------------------------------------------------------------------------


def _liveness(inc_id: int, units: list[str], gh: int | None = None) -> dict:
    return {
        "id": inc_id,
        "signature_debug": "system|||unit liveness failed_units=" + ",".join(sorted(units)),
        "gh_issue_number": gh,
    }


def test_supersede_closes_the_strict_subset_and_keeps_the_superset() -> None:
    """A GROWING failed-unit set forks a new signature each time it grows, so the
    narrower incidents pile up open describing the same evolving condition.
    #1544 only collapsed re-fires of a STABLE set. Close strict subsets as
    `superseded`, keeping the maximal set as the live tracker."""
    manager = Mock()
    store = manager.store
    client = manager.client
    store.active_liveness_incidents.return_value = [
        _liveness(1, ["a.service"], gh=11),
        _liveness(2, ["a.service", "b.service"], gh=22),
    ]
    store.close.return_value = True

    n = run_supersede_sweep(store, client)

    assert n == 1
    store.close.assert_called_once_with(1, close_reason="superseded")
    names = [c[0] for c in manager.mock_calls]
    assert names.index("store.close") < names.index("client.close")
    assert client.close.call_args[0][0] == 11
    assert "supersede" in client.close.call_args[0][1].lower()


def test_supersede_leaves_disjoint_sets_alone() -> None:
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        _liveness(1, ["a.service"], gh=11),
        _liveness(2, ["b.service"], gh=22),
    ]
    assert run_supersede_sweep(store, client) == 0
    store.close.assert_not_called()
    client.close.assert_not_called()


def test_supersede_leaves_an_identical_set_alone() -> None:
    """Equal sets are NOT strict subsets — superseding either would be arbitrary
    (and the partial unique index means this should not happen anyway)."""
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        _liveness(1, ["a.service"], gh=11),
        _liveness(2, ["a.service"], gh=22),
    ]
    assert run_supersede_sweep(store, client) == 0
    store.close.assert_not_called()


def test_supersede_collapses_a_whole_chain() -> None:
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        _liveness(1, ["a.service"], gh=11),
        _liveness(2, ["a.service", "b.service"], gh=22),
        _liveness(3, ["a.service", "b.service", "c.service"], gh=33),
    ]
    store.close.return_value = True
    assert run_supersede_sweep(store, client) == 2
    closed_ids = sorted(c.args[0] for c in store.close.call_args_list)
    assert closed_ids == [1, 2], "only the maximal set survives"


def test_supersede_gh_error_still_closes_in_pg() -> None:
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        _liveness(1, ["a.service"], gh=11),
        _liveness(2, ["a.service", "b.service"], gh=22),
    ]
    store.close.return_value = True
    client.close.side_effect = GitHubError("boom")
    assert run_supersede_sweep(store, client) == 1
    store.close.assert_called_once_with(1, close_reason="superseded")
    client.close.assert_called_once()


def test_supersede_without_issue_number_still_closes_pg() -> None:
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        _liveness(1, ["a.service"], gh=None),
        _liveness(2, ["a.service", "b.service"], gh=22),
    ]
    store.close.return_value = True
    assert run_supersede_sweep(store, client) == 1
    client.close.assert_not_called()
    store.close.assert_called_once_with(1, close_reason="superseded")


def test_supersede_ignores_unparseable_signatures() -> None:
    """A malformed/non-liveness row must never be treated as an empty set — an
    empty set is a subset of everything and would supersede the whole family."""
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        {"id": 1, "signature_debug": "system|||unit liveness failed_units=", "gh_issue_number": 11},
        {"id": 2, "signature_debug": "garbage", "gh_issue_number": 22},
        _liveness(3, ["a.service"], gh=33),
    ]
    assert run_supersede_sweep(store, client) == 0
    store.close.assert_not_called()


def test_supersede_one_bad_incident_does_not_abort_the_sweep() -> None:
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        _liveness(1, ["a.service"], gh=11),
        _liveness(2, ["b.service"], gh=22),
        _liveness(3, ["a.service", "b.service", "c.service"], gh=33),
    ]

    def _close(inc_id, **kw):
        if inc_id == 1:
            raise RuntimeError("pg blip")
        return True

    store.close.side_effect = _close
    assert run_supersede_sweep(store, client) == 1


# ---------------------------------------------------------------------------
# Sweep wiring: supersede pass + unknown-event-type guardrail report
# ---------------------------------------------------------------------------


def test_sweep_cli_logs_unknown_event_types(sweep_cli, caplog) -> None:
    store = MagicMock()
    store.unknown_event_type_counts.return_value = [("Signal Correlation Degraded", 3)]
    # INFO, not WARNING: the 10-minute sweep would otherwise emit ~144 chronic
    # warnings/day for one un-triaged type.
    with caplog.at_level("INFO"):
        sweep_cli._log_unknown_event_types(store)
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "UNRECOGNIZED" in msg
    assert "Signal Correlation Degraded=3" in msg


def test_sweep_cli_silent_when_no_unknown_event_types(sweep_cli, caplog) -> None:
    store = MagicMock()
    store.unknown_event_type_counts.return_value = []
    with caplog.at_level("INFO"):
        sweep_cli._log_unknown_event_types(store)
    assert not [r for r in caplog.records if "UNRECOGNIZED" in r.getMessage()]


def test_sweep_cli_metric_failure_never_fails_the_sweep(sweep_cli, caplog) -> None:
    """The metric runs AFTER closes/reconcile have committed — a query blip must
    not turn a successful sweep into a failure."""
    store = MagicMock()
    store.unknown_event_type_counts.side_effect = RuntimeError("pg blip")
    with caplog.at_level("WARNING"):
        sweep_cli._log_unknown_event_types(store)  # must not raise
    assert any("metric failed" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# Panel-review hardening of the supersede sweep (#1555)
# ---------------------------------------------------------------------------


def test_supersede_ignores_a_non_liveness_message_quoting_the_marker() -> None:
    """A non-liveness incident whose MESSAGE merely quotes a liveness line must
    never enter the sweep. Matching the bare `failed_units=` substring anywhere
    in signature_debug let such a row be parsed into real-looking unit names and
    closed as `superseded` — hiding a genuine unrelated incident. Realistic
    source: a digest/summary alert that embeds the liveness text."""
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        {
            "id": 1,
            # event_type is a free-text AlertManager title (ingress fails open).
            # The quoted marker ends EXACTLY at the unit list — the exploitable
            # shape. With trailing prose the tokens would not match and this test
            # would pass vacuously.
            "signature_debug": "digest summary|||saw unit liveness failed_units=a.service",
            "gh_issue_number": 11,
        },
        _liveness(2, ["a.service", "b.service"], gh=22),
    ]
    assert run_supersede_sweep(store, client) == 0
    store.close.assert_not_called()
    client.close.assert_not_called()


def test_supersede_never_crosses_signature_families() -> None:
    """Unit sets are only comparable WITHIN one (event_type, domain, entity)
    family. Comparing across families closes a live incident on one box/domain
    because an unrelated one elsewhere happens to list a superset."""
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        {
            "id": 1,
            "signature_debug": "system|web||unit liveness failed_units=a.service",
            "gh_issue_number": 11,
        },
        {
            "id": 2,
            "signature_debug": "system|db||unit liveness failed_units=a.service,b.service",
            "gh_issue_number": 22,
        },
    ]
    assert run_supersede_sweep(store, client) == 0
    store.close.assert_not_called()


def test_supersede_requires_the_superseder_to_be_NEWER() -> None:
    """Shrink / partial recovery must not close the ACCURATE newer incident.

    C={a,b,c} is open; the operator fixes `a`; the next audit fires {b,c}, a new
    signature -> new incident D. Pure set containment closes D (it IS a subset),
    leaving the STALE C claiming `a` is still down — the board lies until TTL,
    and it churns a create+close every 10-minute sweep. Requiring the superseder
    to be strictly newer keeps the fresh, accurate incident and leaves the stale
    superset to the TTL sweep.
    """
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        _liveness(10, ["a.service", "b.service", "c.service"], gh=10),  # stale, older
        _liveness(20, ["b.service", "c.service"], gh=20),  # fresh, accurate, newer
    ]
    assert run_supersede_sweep(store, client) == 0, "the newer narrower incident must survive"
    store.close.assert_not_called()


def test_supersede_still_collapses_monotonic_growth_after_the_recency_guard() -> None:
    """The recency guard must not weaken the actual target: a growing set always
    produces a NEWER superset, so growth still collapses."""
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        _liveness(1, ["a.service"], gh=11),
        _liveness(2, ["a.service", "b.service"], gh=22),
        _liveness(3, ["a.service", "b.service", "c.service"], gh=33),
    ]
    store.close.return_value = True
    assert run_supersede_sweep(store, client) == 2
    assert sorted(c.args[0] for c in store.close.call_args_list) == [1, 2]


def test_supersede_gh_comment_names_the_surviving_incident() -> None:
    """The operator needs a pointer to the survivor; the old wording also claimed
    'newer incident' unconditionally, which the recency guard now makes true but
    which said nothing about WHICH one."""
    store, client = MagicMock(), MagicMock()
    store.active_liveness_incidents.return_value = [
        _liveness(1, ["a.service"], gh=11),
        _liveness(2, ["a.service", "b.service"], gh=22),
    ]
    store.close.return_value = True
    run_supersede_sweep(store, client)
    comment = client.close.call_args[0][1]
    assert "#22" in comment or "22" in comment, f"survivor not referenced: {comment}"



# ---------------------------------------------------------------------------
# A broken GitHub projection stays visible (review 2026-11-28)
# ---------------------------------------------------------------------------


def test_closers_and_reconcile_tally_every_github_close() -> None:
    store, client = MagicMock(), MagicMock()
    store.due_closes.return_value = [1]
    store.ttl_due_closes.return_value = [2, 3]
    store.get.side_effect = lambda i: {"id": i, "gh_issue_number": 10 + i}
    store.close.return_value = True

    def _close(number, comment):
        if number == 12:
            raise GitHubError("HTTP 401")

    client.close.side_effect = _close
    tally = ProjectionTally()

    run_close_sweep(store, client, stability_seconds=900, tally=tally)
    run_ttl_close_sweep(store, client, ttl_seconds=259200, tally=tally)
    assert (tally.ok, tally.failed) == (2, 1)

    client.list_open_incident_issues.return_value = [{"number": 12}]
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = [{"id": 2, "gh_issue_number": 12}]
    run_reconcile(store, client, tally=tally)
    assert (tally.ok, tally.failed) == (2, 2)


def test_a_close_without_an_issue_is_not_a_projection_attempt() -> None:
    store, client = MagicMock(), MagicMock()
    store.ttl_due_closes.return_value = [7]
    store.get.return_value = {"id": 7, "gh_issue_number": None}
    store.close.return_value = True
    tally = ProjectionTally()
    run_ttl_close_sweep(store, client, ttl_seconds=259200, tally=tally)
    assert (tally.ok, tally.failed) == (0, 0)


@pytest.fixture
def recorded(monkeypatch) -> list[tuple[str, str, dict, str]]:
    from sibyl.monitoring import incident_delivery

    seen: list[tuple[str, str, dict, str]] = []

    def _record(event_type, message, details, severity):
        seen.append((event_type, message, details, severity))
        return True

    monkeypatch.setattr(incident_delivery, "record_incident", _record)
    return seen


def test_a_failed_github_close_records_a_projection_incident(sweep_cli, recorded) -> None:
    sweep_cli._report_projection_health(ProjectionTally(ok=1, failed=3))
    [(event_type, message, details, severity)] = recorded
    assert (event_type, severity) == ("incident_projection_failed", "warning")
    assert "3 of 4 GitHub issue close(s) failed" in message
    assert details == {"failed": 3, "attempted": 4}


def test_all_closes_succeeding_sends_the_recovery(sweep_cli, recorded) -> None:
    sweep_cli._report_projection_health(ProjectionTally(ok=2, failed=0))
    [(event_type, _msg, _details, severity)] = recorded
    assert (event_type, severity) == ("incident_projection_recovered", "info")


def test_no_close_attempted_says_nothing(sweep_cli, recorded) -> None:
    sweep_cli._report_projection_health(ProjectionTally())
    assert recorded == []


def test_projection_report_never_raises(sweep_cli, monkeypatch, caplog) -> None:
    from sibyl.monitoring import incident_delivery

    def _boom(*a, **k):
        raise RuntimeError("pg blip")

    monkeypatch.setattr(incident_delivery, "record_incident", _boom)
    with caplog.at_level("WARNING"):
        sweep_cli._report_projection_health(ProjectionTally(failed=1))
    assert any("projection-health report failed" in r.getMessage() for r in caplog.records)


def test_projection_failure_signature_is_stable_across_counts(sweep_cli, recorded) -> None:
    from sibyl.monitoring.incident_signature import compute_signature

    sweep_cli._report_projection_health(ProjectionTally(ok=0, failed=1))
    sweep_cli._report_projection_health(ProjectionTally(ok=5, failed=7))
    (e1, m1, _, _), (e2, m2, _, _) = recorded
    assert compute_signature(e1, None, None, m1) == compute_signature(e2, None, None, m2)


def test_projection_events_are_registered_and_paired() -> None:
    from sibyl.monitoring import incident_policy, webhooks

    assert {"incident_projection_failed", "incident_projection_recovered"} <= (
        webhooks.ALL_EVENT_TYPES
    )
    assert webhooks.severity_for("incident_projection_failed") == "warning"
    assert incident_policy.is_known_incident_type("incident_projection_failed")
    assert incident_policy.recovery_for("incident_projection_failed") == (
        "incident_projection_recovered"
    )


def test_sweep_cli_exits_0_and_reports_when_github_closes_fail(
    sweep_cli, monkeypatch, tmp_path, recorded
) -> None:
    """A broken token must be visible (an incident) without failing the oneshot,
    which would page through the liveness sweeper instead."""
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_SWEEP_LOCK", str(tmp_path / "sweep.lock"))
    client = MagicMock()
    client.close.side_effect = GitHubError("HTTP 401: Bad credentials")
    client.list_open_incident_issues.return_value = []
    monkeypatch.setattr(sweep_cli.GitHubClient, "from_env", classmethod(lambda cls: client))
    store = MagicMock()
    store.due_closes.return_value = []
    store.ttl_due_closes.return_value = [7]
    store.get.return_value = {"id": 7, "gh_issue_number": 88}
    store.close.return_value = True
    store.active_liveness_incidents.return_value = []
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = []
    store.unknown_event_type_counts.return_value = []
    monkeypatch.setattr(sweep_cli, "IncidentStore", lambda: store)

    assert sweep_cli.main() == 0
    store.close.assert_called_once_with(7, close_reason="ttl_expired")
    assert [(e, sev) for e, _m, _d, sev in recorded] == [("incident_projection_failed", "warning")]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
