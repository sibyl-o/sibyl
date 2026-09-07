"""The replay harness's own logic — the gate that judged the layer.

`replay()` is pure given fake providers, so the rules that make the harness a
gate rather than a report are pinned here without Postgres:

* a FALSE_QUIET (verdict QUIET on a day WITH rows) not in KNOWN_RESIDUALS is a
  NEW finding and sets the flag — the STOP condition stays strict for anything
  the layer has not already been shown to miss;
* a KNOWN residual is counted and listed but never sets the flag, and every
  entry must carry a reason, so "we knew about that" cannot be added silently;
* FALSE_DEAD (ACTIVE with no rows) never gates — it is the noisy direction;
* a retired unit's post-retirement days are EXCLUDED, not counted dead;
* a domain with no ACTIVE verdict in the window is marked UNFALSIFIABLE.
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from datetime import date
from enum import Enum
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "backtest_temporal_expectation.py"
_spec = importlib.util.spec_from_file_location("backtest_temporal_expectation", _SCRIPT)
assert _spec and _spec.loader
harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(harness)


class E(Enum):
    ACTIVE = "active"
    QUIET = "quiet"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class _V:
    state: E
    reason: str = "fake"


def _verdicts(mapping: dict[date, E | _V]):
    """An expectation_fn that answers from a fixed per-day table.

    Values may be a bare state (wrapped with a placeholder reason) or a full
    ``_V`` when the REASON is the thing under test — the instrument-failure
    gate reads it."""

    def expectation_fn(domain: str, as_of: date, *, providers):
        v = mapping.get(as_of, E.ACTIVE)
        return v if isinstance(v, _V) else _V(v)

    return expectation_fn


CLOCKS = {"nfl": ("venue_session", "event_coverage"), "crypto": ("venue_session", "event_coverage")}
D1, D2, D3 = date(2026, 8, 1), date(2026, 8, 2), date(2026, 8, 3)


RUN_DAY = date(2026, 9, 8)  # inside every residual's `until`; tests override to expire


def _run(activity, mapping, *, today=RUN_DAY):
    return harness.replay(
        activity,
        providers=[],
        expectation_fn=_verdicts(mapping),
        domain_clocks=CLOCKS,
        expectation_enum=E,
        today=today,
    )


NFL_RESIDUAL_DAYS = sorted(d for (dom, d) in harness.KNOWN_RESIDUALS if dom == "nfl")


def _all_residuals_reproduced() -> tuple[dict, dict]:
    """A fixture in which every NFL residual is observed as (QUIET, rows>0)."""
    activity = {"nfl": {d: 3 for d in NFL_RESIDUAL_DAYS}}
    mapping = {d: E.QUIET for d in NFL_RESIDUAL_DAYS}
    return activity, mapping


class TestTheStopCondition:
    def test_a_new_false_quiet_sets_the_flag(self):
        # crypto has no residuals, so the fixture isolates the NEW case
        summary, _, flag = _run({"crypto": {D1: 5}}, {D1: E.QUIET})
        assert flag is True
        assert summary["crypto"]["FALSE_QUIET"] == 1
        assert summary["crypto"]["false_quiet_days"] == [D1.isoformat()]

    def test_known_residuals_that_all_reproduce_do_not_set_the_flag(self):
        """The first version of this test reproduced ONE of NFL's three residual
        days; the re-validation predicate correctly read the other two as STALE
        and fired. The gate was right and the test was wrong."""
        activity, mapping = _all_residuals_reproduced()
        summary, _, flag = _run(activity, mapping)
        assert flag is False, summary["nfl"]
        assert summary["nfl"]["FALSE_QUIET"] == 0
        assert summary["nfl"]["KNOWN_RESIDUAL"] == len(NFL_RESIDUAL_DAYS)
        assert summary["nfl"]["STALE_RESIDUAL"] == 0
        assert summary["nfl"]["known_residual_days"] == [d.isoformat() for d in NFL_RESIDUAL_DAYS]

    def test_a_known_residual_does_not_excuse_a_NEW_one_beside_it(self):
        activity, mapping = _all_residuals_reproduced()
        activity["nfl"][D3] = 4
        mapping[D3] = E.QUIET
        summary, _, flag = _run(activity, mapping)
        assert flag is True
        assert summary["nfl"]["FALSE_QUIET"] == 1
        assert summary["nfl"]["KNOWN_RESIDUAL"] == len(NFL_RESIDUAL_DAYS)

    def test_false_dead_never_gates(self):
        summary, _, flag = _run({"crypto": {D1: 0, D2: 7}}, {D1: E.ACTIVE, D2: E.ACTIVE})
        assert flag is False
        assert summary["crypto"]["FALSE_DEAD"] == 1

    def test_every_known_residual_carries_a_reason_and_an_expiry(self):
        """An entry is a predicate with a deadline, not a comment."""
        for key, (reason, until) in harness.KNOWN_RESIDUALS.items():
            assert isinstance(reason, str) and reason.strip(), key
            assert isinstance(until, date), key


class TestAResidualIsAPredicate:
    """Panel review (PR #2145): a reason string cannot fail, so a contributor
    could bless a real defect with a plausible sentence and green the gate. An
    entry now has to REPRODUCE every replay — rows present, verdict still QUIET —
    and it expires. The moment the rows or the verdict move, it fires."""

    def test_a_residual_whose_rows_are_gone_is_STALE_and_gates(self):
        activity, mapping = _all_residuals_reproduced()
        gone = NFL_RESIDUAL_DAYS[0]
        activity["nfl"][gone] = 0  # a backfill removed the rows
        summary, _, flag = _run(activity, mapping)
        assert flag is True
        assert summary["nfl"]["STALE_RESIDUAL"] == 1
        assert "not reproduced" in summary["nfl"]["stale_residuals"][0]
        assert gone.isoformat() in summary["nfl"]["stale_residuals"][0]

    def test_a_residual_whose_verdict_changed_is_STALE_and_gates(self):
        activity, mapping = _all_residuals_reproduced()
        fixed = NFL_RESIDUAL_DAYS[1]
        mapping[fixed] = E.ACTIVE  # a fetcher fix now sees the slate
        summary, _, flag = _run(activity, mapping)
        assert flag is True
        assert summary["nfl"]["STALE_RESIDUAL"] == 1
        assert summary["nfl"]["FALSE_QUIET"] == 0, "it did not become a new false-quiet"

    def test_an_expired_residual_gates_even_if_it_still_reproduces(self):
        activity, mapping = _all_residuals_reproduced()
        latest_until = max(u for (_r, u) in harness.KNOWN_RESIDUALS.values())
        summary, _, flag = _run(
            activity, mapping, today=date.fromordinal(latest_until.toordinal() + 1)
        )
        assert flag is True
        assert summary["nfl"]["STALE_RESIDUAL"] == len(NFL_RESIDUAL_DAYS)
        assert all("expired" in s for s in summary["nfl"]["stale_residuals"])

    def test_a_residual_for_a_domain_not_in_the_replay_is_not_judged(self):
        """Only replayed domains re-validate; a crypto-only replay cannot
        vouch for or against NFL's entries."""
        summary, _, flag = _run({"crypto": {D1: 5}}, {D1: E.ACTIVE})
        assert flag is False
        assert "nfl" not in summary


class TestAnInstrumentFailureCannotGreenTheGate:
    """Panel review (DeepSeek): a provider that dies mid-span turns every later
    day UNKNOWN, and a FALSE_QUIET-only gate exits 0 having validated nothing
    for that tail. An UNKNOWN whose reason names an exception now gates; a
    DECLARED UNKNOWN (no source yet, forward window exhausted) does not."""

    def test_a_raised_provider_gates(self):
        mapping = {
            D1: _V(E.UNKNOWN, "event_coverage=unknown: provider raised OperationalError: pg down")
        }
        summary, _, flag = _run({"crypto": {D1: 0}}, mapping)
        assert flag is True
        assert summary["crypto"]["INSTRUMENT_FAILURE"] == 1
        assert summary["crypto"]["instrument_failure_days"] == [D1.isoformat()]

    def test_a_source_unavailable_gates(self):
        mapping = {D1: _V(E.UNKNOWN, "schedule source unavailable: ConnectionError: refused")}
        _, _, flag = _run({"crypto": {D1: 0}}, mapping)
        assert flag is True

    def test_a_declared_unknown_does_not_gate(self):
        mapping = {
            D1: _V(E.UNKNOWN, "equities: Festina is a weekly book; not modelled yet"),
            D2: _V(E.UNKNOWN, "forward window exhausted: nhl_games knows through 2026-06-20"),
        }
        summary, _, flag = _run({"crypto": {D1: 0, D2: 0}}, mapping)
        assert flag is False
        assert summary["crypto"]["INSTRUMENT_FAILURE"] == 0
        assert summary["crypto"]["unknown"] == 2, "still counted and visible, just not gating"


class TestTheTruthHasABasis:
    """The CSV cannot say which civil day it was grouped on, so the query that
    makes it lives in the harness and is pinned here. The first two replays
    used ``predicted_at::date`` (UTC): Festina's rows are written Monday
    23:00 ET, Tuesday UTC, so every equities run was judged on the wrong day
    and 17 (domain, day) cells flipped between zero and non-zero on regroup."""

    def test_truth_is_grouped_on_the_ET_civil_day(self):
        sql = harness.TRUTH_SQL
        assert "AT TIME ZONE 'America/New_York'" in sql, sql
        assert "predicted_at" in sql and "is_backtest" in sql
        assert "predicted_at::date" not in sql, "UTC ::date is the replay-1/2 defect"

    def test_print_truth_sql_is_a_clean_exit(self, capsys):
        rc = harness.main(["--print-truth-sql"])
        assert rc == 0
        assert "America/New_York" in capsys.readouterr().out

    def test_activity_is_required_without_the_flag(self, capsys):
        assert harness.main([]) == 1
        assert "print-truth-sql" in capsys.readouterr().err


class TestProcessFactsAndFalsifiability:
    def test_a_retired_units_later_days_are_excluded_not_dead(self):
        retired = harness._RETIRED["crypto"]
        after = date.fromordinal(retired.toordinal() + 1)
        summary, table, flag = _run(
            {"crypto": {retired: 100, after: 0}}, {retired: E.ACTIVE, after: E.ACTIVE}
        )
        assert flag is False
        assert summary["crypto"]["FALSE_DEAD"] == 0
        assert summary["crypto"]["excluded_retired"] == 1
        assert all(r["day"] != after.isoformat() for r in table)

    def test_a_domain_with_no_active_day_is_marked_unfalsifiable(self):
        summary, _, _ = _run({"nfl": {D1: 0}}, {D1: E.QUIET})
        assert "UNFALSIFIABLE" in summary["nfl"]["active_branch"]

    def test_a_domain_with_an_active_day_is_exercised(self):
        summary, _, _ = _run({"nfl": {D1: 2}}, {D1: E.ACTIVE})
        assert summary["nfl"]["active_branch"] == "exercised"

    def test_an_unmapped_domain_is_skipped_with_a_note(self):
        summary, _, flag = _run({"bonds": {D1: 9}}, {D1: E.QUIET})
        assert flag is False
        assert "skipped" in summary["bonds"]["note"]
