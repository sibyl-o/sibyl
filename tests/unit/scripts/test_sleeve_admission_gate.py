"""A sleeve whose producer has never produced must not accrue measurement rows.

For 40 days the campaign accrued a flat NAV row every business day for 11 arms,
9 of which had never placed a single order — `sibyl-strat@` was disabled with
zero instances ever started. Those rows were not "flat performance"; they were
the seeded capital base restated 29 times, and they counted toward a release
gate (M2's ">=30 rows") exactly as if they were evidence.

The gate: **having ever traded is a precondition for accrual.** An arm that
traded and then stopped is admitted (it produced, and its silence is a real
observation). An arm that has never traded is a phantom, and a phantom's rows
are worse than no rows — they look like data.

Deliberately keyed on the TRADE LOG rather than on process liveness: a process
can be up and produce nothing, which is precisely what `sibyl-dx-paper` did for
390 cycles.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from write_options_sleeve_returns import admitted_strategies  # noqa: E402


def _entry(strategy: str, status: str = "filled") -> dict:
    return {
        "timestamp": "2026-07-08T14:47:50Z",
        "strategy": strategy,
        "status": status,
        "legs": [{"symbol": "AAPL260731C00310000", "side": "buy", "qty": 1}],
    }


def test_an_arm_that_has_traded_is_admitted() -> None:
    assert admitted_strategies([_entry("gamma_scalp")]) == {"gamma_scalp"}


def test_an_arm_that_has_never_traded_is_NOT_admitted() -> None:
    """The 9-of-11 case. Nothing in the log ⇒ nothing produced it."""
    assert admitted_strategies([_entry("gamma_scalp")]) == {"gamma_scalp"}
    assert "iron_condor" not in admitted_strategies([_entry("gamma_scalp")])


def test_admission_SURVIVES_the_producer_going_quiet() -> None:
    """An arm that traded and then stopped stays admitted.

    Its silence is a real observation about a real producer — that is exactly
    what the campaign is meant to measure. Only "never produced anything" is
    disqualifying, because that is unmeasured rather than measured-as-flat.
    """
    log = [_entry("butterfly")]  # traded once, long ago, never again
    assert "butterfly" in admitted_strategies(log)


def test_the_historical_fleet_admits_exactly_the_two_arms_that_traded() -> None:
    """Regression pin on the real 2026-07 fleet, not a synthetic case.

    163 fills across the campaign's whole life, from exactly two arms. The gate
    must admit those two and refuse the other nine.
    """
    log = [_entry("gamma_scalp") for _ in range(111)] + [_entry("butterfly") for _ in range(52)]
    never_traded = [
        "calendar_spread",
        "collar",
        "dispersion",
        "earnings_straddle",
        "iron_condor",
        "protective_put",
        "vol_arb",
        "vrp_harvest",
        "vrp_harvest_paper",
    ]
    admitted = admitted_strategies(log)
    assert admitted == {"gamma_scalp", "butterfly"}
    for arm in never_traded:
        assert arm not in admitted, f"{arm} never traded but was admitted"


@pytest.mark.parametrize("status", ["filled", "partial", "rejected", "canceled", "new"])
def test_any_order_status_counts_as_having_produced(status: str) -> None:
    """An order that was REJECTED still proves the producer tried to trade.

    Admission asks "did this thing ever attempt to produce", not "did it
    profit" — narrowing to filled would reclassify a producer erroring on every
    submission (the most likely real dead-ish state) as a phantom.
    """
    assert admitted_strategies([_entry("vol_arb", status=status)]) == {"vol_arb"}


def test_malformed_entries_do_not_admit_and_do_not_crash() -> None:
    """A corrupt log line must never mint an admission out of nothing."""
    log = [{"no_strategy": True}, {"strategy": None}, {"strategy": ""}, _entry("collar")]
    assert admitted_strategies(log) == {"collar"}


def test_an_empty_log_admits_nobody() -> None:
    """The honest degenerate case: no trades, no admissions, no accrual. It must
    NOT fail open — an unreadable or empty log is exactly when a phantom fleet
    would otherwise sail through."""
    assert admitted_strategies([]) == set()


def test_the_entries_may_be_any_iterable_of_dicts(tmp_path: Path) -> None:
    """Fed straight from the JSONL reader without materialising a list."""
    p = tmp_path / "t.jsonl"
    p.write_text("".join(json.dumps(_entry(s)) + "\n" for s in ("a", "b")))
    gen = (json.loads(line) for line in p.read_text().splitlines() if line.strip())
    assert admitted_strategies(gen) == {"a", "b"}
