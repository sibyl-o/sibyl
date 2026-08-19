"""Tests for scripts/write_benchmark_putwrite.py (W2-B put-write benchmark).

The put-write backtest realizes PnL ONLY at expiry (no intra-period MTM), so
the benchmark emits DAILY rows under the documented realized-step convention:
zero between realizations, a step at each expiry. The series is a BENCHMARK —
never a manifest row, never a trial, never scored.
"""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from write_benchmark_putwrite import (  # noqa: E402
    BENCHMARK_MODEL_ID,
    derive_benchmark_rows,
    main,
    realized_step_returns,
    upsert_rows,
)

from sibyl.backtesting.put_write_backtest import Trade  # noqa: E402


def _trade(entry: date, expiry: date, pnl: float) -> Trade:
    return Trade(
        entry_date=entry,
        expiry_date=expiry,
        spot_at_entry=500.0,
        iv_at_entry=0.2,
        strike=460.0,
        dte=(expiry - entry).days,
        n_contracts=1,
        premium_received=max(pnl, 100.0),
        spot_at_expiry=500.0,
        realized_pnl=pnl,
        assigned=pnl < 0,
    )


def _bdays(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def test_realized_step_returns_zero_between_and_step_at_expiry():
    days = _bdays(date(2026, 3, 2), 30)  # Mon 2026-03-02 onward
    expiry = days[20]
    trades = [_trade(days[0], expiry, 1_000.0), _trade(days[5], expiry, 500.0)]
    rows = realized_step_returns(trades, days, bankroll_usd=100_000.0)
    by_date = {r["date"]: r["return"] for r in rows}
    # grid starts at the FIRST ENTRY date; flat (0.0) before the expiry step
    assert rows[0]["date"] == days[0].isoformat()
    assert by_date[days[1].isoformat()] == 0.0
    # both trades share one expiry -> ONE step of (1000+500)/100000
    assert by_date[expiry.isoformat()] == pytest.approx(1_500.0 / 100_000.0)
    # flat again after
    assert by_date[days[21].isoformat()] == 0.0
    # compounding identity: prod(1+r) == (bankroll + total_pnl) / bankroll
    prod = 1.0
    for r in rows:
        prod *= 1.0 + r["return"]
    assert prod == pytest.approx(101_500.0 / 100_000.0)


def test_holiday_expiry_lands_on_next_trading_day():
    days = _bdays(date(2026, 3, 2), 30)
    saturday = days[10] + timedelta(days=(5 - days[10].weekday()))  # a Saturday
    trades = [_trade(days[0], saturday, 700.0)]
    rows = realized_step_returns(trades, days, bankroll_usd=100_000.0)
    by_date = {r["date"]: r["return"] for r in rows}
    first_after = next(d for d in days if d >= saturday)
    assert by_date[first_after.isoformat()] == pytest.approx(700.0 / 100_000.0)


def test_no_trades_no_rows():
    assert realized_step_returns([], _bdays(date(2026, 3, 2), 5), bankroll_usd=100_000.0) == []


def test_realization_dates_are_FLAGGED_by_the_producer():
    """Wave-3b's confirmatory unit is the expiry-to-expiry window (panel,
    unanimous: daily pairing against a step series overstates n). Window edges
    must come from the PRODUCER as flags, never inferred from `return != 0` —
    a realization whose net P&L happens to round to zero is still a window
    edge, and inferring edges from values would silently merge two windows."""
    days = _bdays(date(2026, 3, 2), 40)
    e1, e2 = days[10], days[30]
    trades = [
        _trade(days[0], e1, 1_000.0),
        # Net-ZERO realization: two trades cancel exactly on e2.
        _trade(days[12], e2, 750.0),
        _trade(days[13], e2, -750.0),
    ]
    rows = realized_step_returns(trades, days, bankroll_usd=100_000.0)
    flagged = [r["date"] for r in rows if r.get("realization")]
    assert flagged == [e1.isoformat(), e2.isoformat()], (
        "every settlement date is a window edge — including the net-zero one, "
        "which value-inference would have erased"
    )
    # Non-realization rows must not carry the flag at all (row shape stays
    # {date, return} for every consumer that predates the flag).
    for r in rows:
        if r["date"] not in flagged:
            assert "realization" not in r


def test_upsert_rows_is_idempotent_and_merges_by_date(tmp_path):
    out = tmp_path / "benchmark_putwrite.jsonl"
    upsert_rows(
        out, [{"date": "2026-07-01", "return": 0.0}, {"date": "2026-07-02", "return": 0.01}]
    )
    upsert_rows(
        out, [{"date": "2026-07-02", "return": 0.02}, {"date": "2026-07-03", "return": 0.0}]
    )
    rows = [json.loads(x) for x in out.read_text().splitlines() if x.strip()]
    assert [r["date"] for r in rows] == ["2026-07-01", "2026-07-02", "2026-07-03"]
    assert rows[1]["return"] == 0.02  # last write wins per date


def test_derive_benchmark_rows_end_to_end_synthetic():
    # ~5 months of flat 500.00 closes, VIX 20 -> every Monday enters, every
    # third-Friday expiry realizes a win (spot >= 10-delta strike).
    days = _bdays(date(2026, 1, 5), 110)
    prices = pd.DataFrame({"date": pd.to_datetime([d.isoformat() for d in days]), "close": 500.0})
    vix = pd.DataFrame({"date": prices["date"], "close": 20.0})
    rows = derive_benchmark_rows(prices, vix)
    assert rows, "flat-market synthetic must produce rows"
    # {date, return} always; `realization: True` ONLY on window-edge rows.
    assert all(set(r) in ({"date", "return"}, {"date", "return", "realization"}) for r in rows)
    assert any(r.get("realization") for r in rows), "at least one window edge"
    assert any(r["return"] > 0 for r in rows)  # at least one realized win step
    dates = [r["date"] for r in rows]
    assert dates == sorted(dates)


def test_main_missing_parquet_is_failsoft(tmp_path):
    rc = main(
        [
            "--spy-parquet",
            str(tmp_path / "absent_spy.parquet"),
            "--vix-parquet",
            str(tmp_path / "absent_vix.parquet"),
            "--out",
            str(tmp_path / "benchmark_putwrite.jsonl"),
        ]
    )
    assert rc == 0  # warn + skip, never a red oneshot
    assert not (tmp_path / "benchmark_putwrite.jsonl").exists()


def test_benchmark_model_id_matches_reserved_name():
    from sibyl.trading.sleeves.manifest import RESERVED_NAMES

    assert BENCHMARK_MODEL_ID == "benchmark_putwrite_v2", (
        "the v1 identity is INVALIDATED: its engine sized entries with expiry "
        "P&L credited at entry, reserved no collateral for open trades, and "
        "fed future-dated losses to the DD gate (panel audit 2026-08-19). A "
        "repaired engine must not publish under the identity whose history it "
        "contradicts — the 587 v1 rows stay frozen as history, never extended."
    )
    assert BENCHMARK_MODEL_ID in RESERVED_NAMES


def test_the_retired_v1_identity_stays_reserved():
    """`benchmark_putwrite` (v1) must remain in RESERVED_NAMES even though
    nothing writes it any more: the name now denotes a frozen, invalidated
    history, and a strategy claiming it would inherit that record."""
    from sibyl.trading.sleeves.manifest import RESERVED_NAMES

    assert "benchmark_putwrite" in RESERVED_NAMES


def test_the_default_out_path_carries_the_new_identity():
    from write_benchmark_putwrite import DEFAULT_OUT

    assert DEFAULT_OUT.endswith("benchmark_putwrite_v2.jsonl")
