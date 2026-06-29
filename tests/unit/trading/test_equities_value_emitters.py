"""ADR-013 shadow-ledger emitters for the equities cohort value-rebalance book.

The cohort book is a dollar/NAV book (fractional shares) → a RESIDUAL ledger book
like the base equities Alpaca book: every close/trim emits an 'adjustment' event
carrying the realized delta, and the strategy publishes a residual snapshot
(realized_pnl_cents only) at the soak key. These tests prove the chain:
realized accounting → 'adjustment' emission (tagged equities_<H>d) → residual
snapshot → fold reconciles Σ(adjustments) to the snapshot.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import sibyl.learning.paper_ledger as pl
from sibyl.learning.paper_ledger import fold_to_tracker
from sibyl.trading.equities_value import EquitiesValueConfig, EquitiesValueRebalanceStrategy

TS = datetime(2026, 6, 5, tzinfo=UTC)


def _strat(tmp_path, h: int = 30):
    state = tmp_path / f"equities_value_{h}d_ledger.json"
    ev = EquitiesValueConfig(
        max_holding_days=h,
        state_path=str(state),
        bankroll_dollars=25_000.0,
        round_trip_cost_bps=5.0,
    )
    return EquitiesValueRebalanceStrategy(ev)


def _capture(monkeypatch):
    """Patch append_event to capture emitted events (no DB)."""
    captured: list = []
    monkeypatch.setattr(pl, "append_event", lambda ev, **kw: bool(captured.append(ev)) or True)
    return captured


def test_sell_all_emits_adjustment_with_cohort_domain(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    captured = _capture(monkeypatch)
    s = _strat(tmp_path, 30)
    s._ledger.holdings["AAPL"] = {"shares": 10.0, "entry_price": 100.0, "entry_date": "2026-01-01"}
    s._ledger.cash = 24_000.0

    # Sell 10 @110: proceeds 1100, cost 5bps*1100=0.55, realized=(1100-0.55)-10*100=99.45 → 9945c
    s._sell_all("AAPL", 110.0, TS)

    assert s._ledger.realized_cents == 9945
    assert len(captured) == 1
    ev = captured[0]
    assert ev.event_type == "adjustment"
    assert ev.domain == "equities_30d"  # cohort tag, NOT generic "equities"
    assert ev.account == "paper"
    assert ev.realized_pnl_cents == 9945
    assert "AAPL" not in s._ledger.holdings  # lot closed


def test_residual_snapshot_folds_to_emitted_adjustments(tmp_path, monkeypatch):
    """Σ(emitted adjustments) == residual snapshot realized → soak reconciles."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    captured = _capture(monkeypatch)
    s = _strat(tmp_path, 250)
    s._ledger.holdings = {
        "MSFT": {"shares": 5.0, "entry_price": 200.0, "entry_date": "2026-01-01"},
        "NVDA": {"shares": 2.0, "entry_price": 500.0, "entry_date": "2026-01-01"},
    }
    s._ledger.cash = 14_000.0

    s._sell_all("MSFT", 220.0, TS)  # gain
    s._sell_partial("NVDA", 1.0, 450.0, TS)  # loss on 1 share

    s._write_residual_snapshot()
    snap = json.loads((tmp_path / "paper_equities_250d_state.json").read_text())

    # Residual classification: realized only, NO cash_cents/day_start_equity_cents.
    assert "realized_pnl_cents" in snap
    assert "cash_cents" not in snap and "day_start_equity_cents" not in snap
    assert snap["realized_pnl_cents"] == s._ledger.realized_cents

    # Fold the emitted events realized-only → reproduces the snapshot exactly.
    folded = fold_to_tracker(captured, 0)
    assert folded.realized_pnl_cents == snap["realized_pnl_cents"]
    assert all(e.domain == "equities_250d" for e in captured)


def test_no_emit_when_shadow_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    captured = _capture(monkeypatch)
    s = _strat(tmp_path, 60)
    s._ledger.holdings["T"] = {"shares": 10.0, "entry_price": 20.0, "entry_date": "2026-01-01"}
    s._sell_all("T", 22.0, TS)
    # Realized still tracked in the ledger, but NO shadow event without the gate.
    assert s._ledger.realized_cents != 0
    assert captured == []


def test_realized_survives_ledger_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    _capture(monkeypatch)
    s = _strat(tmp_path, 90)
    s._ledger.holdings["KO"] = {"shares": 4.0, "entry_price": 50.0, "entry_date": "2026-01-01"}
    s._sell_all("KO", 60.0, TS)
    realized = s._ledger.realized_cents
    assert realized > 0
    s._save_ledger()
    # Reload: realized_cents persists so emissions resume from the right baseline.
    s2 = _strat(tmp_path, 90)
    assert s2._ledger.realized_cents == realized


def test_adjustment_idempotency_key_is_date_granular(tmp_path, monkeypatch):
    """#41 regression: two overlapping same-day cycle invocations (µs-apart
    ``occurred``, the concurrent-process signature from the forensic) must
    produce the SAME idempotency key so ``ON CONFLICT DO NOTHING`` dedups —
    while a different DAY must NOT collide (no over-dedup of a later close).

    Pre-fix the key embedded the µs ``occurred`` → unique per invocation → a
    restart-overlap double-wrote each close (the +3326c equities_252d drift)."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    captured = _capture(monkeypatch)
    s = _strat(tmp_path, 252)

    t1 = datetime(2026, 6, 27, 17, 39, 0, 100, tzinfo=UTC)
    t2 = datetime(2026, 6, 27, 17, 39, 0, 130, tzinfo=UTC)  # +30µs (two processes)
    s._emit_realized("V", 2336, t1)
    s._emit_realized("V", 2336, t2)
    assert len(captured) == 2
    assert captured[0].idempotency_key == captured[1].idempotency_key, (
        "same-day µs-apart emissions must share a key so ON CONFLICT dedups"
    )
    assert captured[0].idempotency_key == "adjustment|V|2026-06-27|"

    # A genuinely different day must NOT collide with the prior close.
    s._emit_realized("V", 500, datetime(2026, 6, 28, 9, 0, tzinfo=UTC))
    assert captured[2].idempotency_key != captured[0].idempotency_key
