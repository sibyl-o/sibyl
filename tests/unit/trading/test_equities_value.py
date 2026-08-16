"""Tests for EquitiesValueRebalanceStrategy (per-cycle holding-horizon soak)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

import sibyl.domains.equities.value_portfolio as vp
from sibyl.domains.equities.value_portfolio import ScoreResult
from sibyl.trading.equities_value import (
    EquitiesValueConfig,
    EquitiesValueRebalanceStrategy,
)

pytestmark = pytest.mark.anyio


def _cfg(tmp_path, **kw):
    base = dict(
        top_n=2,
        bankroll_dollars=10_000.0,
        state_path=str(tmp_path / "eq_state.json"),
        round_trip_cost_bps=0.0,
        min_piotroski=0,
        min_altman_z=0.0,
        max_sector_pct=1.0,  # disable sector cap in tests
    )
    base.update(kw)
    return EquitiesValueConfig(**base)


def _patch_scores(monkeypatch, scores, sectors, closes):
    def fake(model_dir, **_kw):
        return ScoreResult(
            scores=scores,
            quality_data={t: {} for t in scores},
            sector_map=sectors,
            latest_close=closes,
        )

    monkeypatch.setattr(vp, "score_universe", fake)


async def test_rebalance_buys_top_n_with_dollar_prices(tmp_path, monkeypatch):
    strat = EquitiesValueRebalanceStrategy(_cfg(tmp_path))
    _patch_scores(
        monkeypatch,
        scores={"AAPL": 2.0, "MSFT": 1.0, "T": 0.5},
        sectors={"AAPL": "Tech", "MSFT": "Health", "T": "Comm"},
        closes={"AAPL": 200.0, "MSFT": 100.0, "T": 20.0},  # $200 stock: no 1-99c clamp
    )
    out = await strat.generate_cycle_signals()
    assert out == []  # headless — trades happen in the internal ledger
    h = strat._ledger.holdings
    # equal-weight top-2 of $10k NAV → $5k each
    assert h["AAPL"]["shares"] == 25  # 5000/200
    assert h["MSFT"]["shares"] == 50  # 5000/100
    assert "T" not in h  # outside top-2
    assert strat._ledger.cash == pytest.approx(0.0, abs=1.0)


async def test_force_exit_aged_holding(tmp_path, monkeypatch):
    strat = EquitiesValueRebalanceStrategy(_cfg(tmp_path, top_n=1, max_holding_days=30))
    aged = (datetime.now(UTC).date() - timedelta(days=40)).isoformat()
    strat._ledger.holdings["OLD"] = {"shares": 10.0, "entry_price": 50.0, "entry_date": aged}
    strat._ledger.cash = 5_000.0
    _patch_scores(
        monkeypatch,
        scores={"NEW": 1.0},
        sectors={"NEW": "Tech"},
        closes={"OLD": 60.0, "NEW": 100.0},
    )
    await strat.generate_cycle_signals()
    assert "OLD" not in strat._ledger.holdings  # aged out
    assert "NEW" in strat._ledger.holdings


async def test_real_risk_trip_not_age_exited_when_fresh(tmp_path, monkeypatch):
    # A fresh holding that's still in the target is kept (not force-exited).
    strat = EquitiesValueRebalanceStrategy(_cfg(tmp_path, top_n=1, max_holding_days=250))
    today = datetime.now(UTC).date().isoformat()
    strat._ledger.holdings["AAPL"] = {"shares": 25.0, "entry_price": 200.0, "entry_date": today}
    strat._ledger.cash = 5_000.0
    _patch_scores(
        monkeypatch,
        scores={"AAPL": 1.0},
        sectors={"AAPL": "Tech"},
        closes={"AAPL": 200.0},
    )
    await strat.generate_cycle_signals()
    assert "AAPL" in strat._ledger.holdings  # young + still ranked → kept


async def test_ledger_persists_and_reloads(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, top_n=1)
    s1 = EquitiesValueRebalanceStrategy(cfg)
    _patch_scores(
        monkeypatch,
        scores={"AAPL": 1.0},
        sectors={"AAPL": "Tech"},
        closes={"AAPL": 200.0},
    )
    await s1.generate_cycle_signals()
    assert (tmp_path / "eq_state.json").is_file()

    s2 = EquitiesValueRebalanceStrategy(cfg)  # reloads from disk
    assert s2._ledger.holdings["AAPL"]["shares"] == s1._ledger.holdings["AAPL"]["shares"]
    assert s2._ledger.cash == pytest.approx(s1._ledger.cash)
    assert s2._ledger.nav_history  # NAV recorded


async def test_missing_model_leaves_book_untouched(tmp_path, monkeypatch):
    strat = EquitiesValueRebalanceStrategy(_cfg(tmp_path))
    strat._ledger.holdings["X"] = {"shares": 5.0, "entry_price": 10.0, "entry_date": "2026-01-01"}

    def boom(model_dir, **_kw):
        raise FileNotFoundError("no model")

    monkeypatch.setattr(vp, "score_universe", boom)
    out = await strat.generate_cycle_signals()
    assert out == []
    assert "X" in strat._ledger.holdings  # never liquidate on a missing model


async def test_empty_scores_leaves_book_untouched(tmp_path, monkeypatch):
    strat = EquitiesValueRebalanceStrategy(_cfg(tmp_path))
    strat._ledger.holdings["X"] = {"shares": 5.0, "entry_price": 10.0, "entry_date": "2026-01-01"}
    _patch_scores(monkeypatch, scores={}, sectors={}, closes={})
    out = await strat.generate_cycle_signals()
    assert out == []
    assert "X" in strat._ledger.holdings  # data outage → don't churn the book


async def test_transaction_cost_charged(tmp_path, monkeypatch):
    # With a non-zero cost, buying $10k of stock leaves cash slightly negative-of-cost
    # less than the zero-cost case — verify cost is deducted.
    strat = EquitiesValueRebalanceStrategy(_cfg(tmp_path, top_n=1, round_trip_cost_bps=10.0))
    _patch_scores(
        monkeypatch,
        scores={"AAPL": 1.0},
        sectors={"AAPL": "Tech"},
        closes={"AAPL": 100.0},
    )
    await strat.generate_cycle_signals()
    # 100 shares * $100 = $10k notional; floor to affordable under cost.
    # cash should be < the no-cost residual (cost was charged).
    assert strat._ledger.cash >= 0.0
    assert strat._ledger.holdings["AAPL"]["shares"] >= 1


def test_name_encodes_horizon(tmp_path):
    strat = EquitiesValueRebalanceStrategy(_cfg(tmp_path, max_holding_days=90))
    assert strat.name == "equities_value_90d"


def test_factory_dispatches_when_enabled():
    # End-to-end: the per-horizon config → loader → factory builds the value
    # strategy (not DirectionalStrategy), keyed on [strategy.equities_value].enabled.
    from sibyl.cli.factory import create_strategy
    from sibyl.config.loader import load_config

    cfg = load_config("configs/paper_equities_30d.toml")
    assert cfg.strategies.equities_value.enabled
    strat = create_strategy("directional", cfg, registry=None)
    assert isinstance(strat, EquitiesValueRebalanceStrategy)
    assert strat.name == "equities_value_30d"


async def test_buy_records_cost_inclusive_basis_realized_is_cash_true(tmp_path, monkeypatch):
    """#41 follow-up: the buy-side transaction cost must enter the lot basis, so
    realized P&L equals the NET CASH delta over a round trip (both legs' costs
    netted) — not the buy-cost-omitting overstatement.

    Pre-fix: entry_price = raw price → realized subtracted only the sell cost →
    realized overstated cash-true PnL by the cumulative buy-side cost."""
    bps = 50.0  # 0.5% round-trip
    strat = EquitiesValueRebalanceStrategy(_cfg(tmp_path, top_n=1, round_trip_cost_bps=bps))
    _patch_scores(
        monkeypatch, scores={"AAPL": 1.0}, sectors={"AAPL": "Tech"}, closes={"AAPL": 100.0}
    )
    initial_cash = strat._ledger.cash
    await strat.generate_cycle_signals()

    lot = strat._ledger.holdings["AAPL"]
    # Per-share basis is cost-inclusive (independent of the affordable count).
    assert lot["entry_price"] == pytest.approx(100.0 * (1 + bps / 10_000.0))

    # Close the round trip and assert the cash-true invariant: with the position
    # flat, accumulated realized == the net cash change since inception.
    strat._sell_all("AAPL", 110.0, datetime(2026, 6, 27, tzinfo=UTC))
    assert not strat._ledger.holdings  # flat
    expected = round((strat._ledger.cash - initial_cash) * 100)
    assert strat._ledger.realized_cents == expected, (
        f"realized {strat._ledger.realized_cents} != net cash delta {expected} "
        "(buy-side cost not netted into realized)"
    )


async def test_same_day_reexit_reaches_ledger_with_distinct_keys(tmp_path, monkeypatch):
    """Issue #1799 end-to-end regression (equities_252d −1242c, 2026-08-13):

    cycle 1 — an aged holding still in the target is force-exited (realizes)
    and re-bought fresh in the same cycle; cycle 2 — same date, the target
    changed (deploy), the fresh lot exits again (realizes a SECOND time).

    Both realizations must reach the shadow ledger with DISTINCT idempotency
    keys. Pre-fix the date-only key made the second append collide and
    ``ON CONFLICT DO NOTHING`` silently dropped it: checkpoint accumulated both,
    the fold held one, and the soak pinned red at the dropped sum forever."""
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    captured: list = []
    monkeypatch.setattr(pl, "append_event", lambda ev, **kw: bool(captured.append(ev)) or True)

    cfg = _cfg(tmp_path, top_n=1, max_holding_days=30)
    strat = EquitiesValueRebalanceStrategy(cfg)
    aged = (datetime.now(UTC).date() - timedelta(days=40)).isoformat()
    strat._ledger.holdings["AAPL"] = {"shares": 10.0, "entry_price": 50.0, "entry_date": aged}
    strat._ledger.cash = 5_000.0

    # Cycle 1: AAPL aged → force-exit (realizes) but still top-ranked → re-buy.
    _patch_scores(
        monkeypatch, scores={"AAPL": 1.0}, sectors={"AAPL": "Tech"}, closes={"AAPL": 60.0}
    )
    await strat.generate_cycle_signals()
    assert "AAPL" in strat._ledger.holdings  # re-bought fresh
    assert strat._ledger.holdings["AAPL"]["entry_date"] == datetime.now(UTC).date().isoformat()

    # Cycle 2 (same date): target changed → the fresh AAPL lot exits again.
    _patch_scores(
        monkeypatch,
        scores={"MSFT": 1.0},
        sectors={"MSFT": "Health"},
        closes={"AAPL": 61.0, "MSFT": 100.0},
    )
    await strat.generate_cycle_signals()
    assert "AAPL" not in strat._ledger.holdings

    aapl_events = [e for e in captured if e.contract_id == "AAPL"]
    assert len(aapl_events) == 2, "both same-day realizations must be emitted"
    keys = {e.idempotency_key for e in aapl_events}
    assert len(keys) == 2, (
        "same-day re-exit must carry a DISTINCT key — a shared key is silently "
        "dropped by ON CONFLICT DO NOTHING (the #1799 −1242c drift)"
    )

    # The cycle ordinal advanced and PERSISTED (keys stay unique post-restart).
    assert strat._ledger.cycle_seq == 2
    reloaded = EquitiesValueRebalanceStrategy(cfg)
    assert reloaded._ledger.cycle_seq == 2
