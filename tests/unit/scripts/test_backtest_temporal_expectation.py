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


def _verdicts(mapping: dict[date, E]):
    """An expectation_fn that answers from a fixed per-day table."""

    def expectation_fn(domain: str, as_of: date, *, providers):
        return _V(mapping.get(as_of, E.ACTIVE))

    return expectation_fn


CLOCKS = {"nfl": ("venue_session", "event_coverage"), "crypto": ("venue_session", "event_coverage")}
D1, D2, D3 = date(2026, 8, 1), date(2026, 8, 2), date(2026, 8, 3)


def _run(activity, mapping):
    return harness.replay(
        activity,
        providers=[],
        expectation_fn=_verdicts(mapping),
        domain_clocks=CLOCKS,
        expectation_enum=E,
    )


class TestTheStopCondition:
    def test_a_new_false_quiet_sets_the_flag(self):
        summary, _, flag = _run({"nfl": {D1: 5}}, {D1: E.QUIET})
        assert flag is True
        assert summary["nfl"]["FALSE_QUIET"] == 1
        assert summary["nfl"]["false_quiet_days"] == [D1.isoformat()]

    def test_a_known_residual_is_listed_but_does_not_set_the_flag(self):
        known_day = next(d for (dom, d) in harness.KNOWN_RESIDUALS if dom == "nfl")
        summary, _, flag = _run({"nfl": {known_day: 3}}, {known_day: E.QUIET})
        assert flag is False
        assert summary["nfl"]["FALSE_QUIET"] == 0
        assert summary["nfl"]["KNOWN_RESIDUAL"] == 1
        assert summary["nfl"]["known_residual_days"] == [known_day.isoformat()]

    def test_a_known_residual_does_not_excuse_a_NEW_one_beside_it(self):
        known_day = next(d for (dom, d) in harness.KNOWN_RESIDUALS if dom == "nfl")
        summary, _, flag = _run({"nfl": {known_day: 3, D3: 4}}, {known_day: E.QUIET, D3: E.QUIET})
        assert flag is True
        assert summary["nfl"]["FALSE_QUIET"] == 1 and summary["nfl"]["KNOWN_RESIDUAL"] == 1

    def test_false_dead_never_gates(self):
        summary, _, flag = _run({"nfl": {D1: 0, D2: 7}}, {D1: E.ACTIVE, D2: E.ACTIVE})
        assert flag is False
        assert summary["nfl"]["FALSE_DEAD"] == 1

    def test_every_known_residual_carries_a_reason(self):
        """Adding an entry must name WHY the layer cannot see that activity."""
        for key, reason in harness.KNOWN_RESIDUALS.items():
            assert isinstance(reason, str) and reason.strip(), key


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
