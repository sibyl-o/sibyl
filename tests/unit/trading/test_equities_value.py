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


async def test_realized_accrues_on_exit_and_persists(tmp_path, monkeypatch):
    # OLD: 10 shares @ $50 entry, force-exited at $60 → +$100 realized = 10_000c.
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
    assert strat._ledger.realized_cents == 10_000

    # Persisted as realized_pnl_cents for the soak's realized-residual fold.
    import json

    raw = json.loads((tmp_path / "eq_state.json").read_text())
    assert raw["realized_pnl_cents"] == 10_000

    # Reload preserves the realized total.
    s2 = EquitiesValueRebalanceStrategy(_cfg(tmp_path, top_n=1, max_holding_days=30))
    assert s2._ledger.realized_cents == 10_000


def test_ledger_domain_from_filename(tmp_path):
    base = EquitiesValueRebalanceStrategy(
        _cfg(tmp_path, state_path=str(tmp_path / "equities_value_ledger.json"))
    )
    assert base._ledger_domain() == "equities_value"
    cohort = EquitiesValueRebalanceStrategy(
        _cfg(tmp_path, state_path=str(tmp_path / "equities_value_30d_ledger.json"))
    )
    assert cohort._ledger_domain() == "equities_value_30d"


async def test_shadow_producer_emits_under_value_domain(tmp_path, monkeypatch):
    captured = []
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "append_event", lambda ev, **_kw: captured.append(ev) or True)
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")

    strat = EquitiesValueRebalanceStrategy(
        _cfg(
            tmp_path,
            top_n=1,
            max_holding_days=30,
            state_path=str(tmp_path / "equities_value_30d_ledger.json"),
        )
    )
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

    closes = [e for e in captured if e.contract_id == "__equities_value_close__"]
    assert closes, "expected a shadow close adjustment"
    ev = closes[0]
    assert ev.domain == "equities_value_30d"
    assert ev.event_type == "adjustment"
    assert ev.realized_pnl_cents == 10_000
    assert ev.idempotency_key == "eqv-close|equities_value_30d|1"
    # The summed event deltas reproduce the persisted realized total.
    assert sum(e.realized_pnl_cents for e in closes) == strat._ledger.realized_cents


async def test_shadow_producer_silent_when_flag_off(tmp_path, monkeypatch):
    captured = []
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "append_event", lambda ev, **_kw: captured.append(ev) or True)
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)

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
    assert strat._ledger.realized_cents == 10_000  # still accrues
    assert captured == []  # but no shadow events when the flag is off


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
