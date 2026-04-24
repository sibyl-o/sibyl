"""Integration of FundingHarvest pure planner + Slack rec pipeline."""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.monitoring.recommendations import RecommendationQueue
from sibyl.trading.funding_harvest import (
    FundingAction,
    FundingHarvestConfig,
    FundingOpportunity,
    FundingOrder,
)
from sibyl.trading.funding_orchestrator import (
    _load_positions,
    _order_to_recommendation,
    _save_positions,
    run_once,
)


def _mk_ticker(symbol: str, mark: float, funding: float, spot: float):
    class _T:
        def __init__(self):
            self.symbol = symbol
            self.mark_price = mark
            self.index_price = spot
            self.last_price = mark
            self.bid = mark - 1
            self.ask = mark + 1
            self.funding_rate = funding
            self.next_funding_time_ms = 1_700_000_000_000

    return _T()


class _FakeBybit:
    def __init__(self, tickers: dict):
        self._tickers = tickers

    async def get_ticker(self, symbol: str):
        if symbol not in self._tickers:
            raise RuntimeError(f"no ticker for {symbol}")
        return self._tickers[symbol]


@pytest.mark.asyncio
async def test_run_once_emits_recs_for_open_decisions(tmp_path: Path, monkeypatch):
    # No opens on disk. BTC funding is high (0.0005 = 54% APY).
    monkeypatch.setattr(
        "sibyl.trading.funding_orchestrator.STATE_PATH",
        tmp_path / "state.json",
    )
    bybit = _FakeBybit(
        {
            "BTCUSDT": _mk_ticker("BTCUSDT", mark=72_010, funding=0.0005, spot=72_000),
            "ETHUSDT": _mk_ticker("ETHUSDT", mark=3_450, funding=0.0004, spot=3_448),
            "SOLUSDT": _mk_ticker("SOLUSDT", mark=150, funding=0.00005, spot=150),  # below min
        }
    )
    q = RecommendationQueue(queue_dir=tmp_path / "recs")

    report = await run_once(
        config=FundingHarvestConfig(),
        account_equity_usd=100_000,
        bybit_client=bybit,
        kraken_spot_prices={"BTCUSDT": 72_000, "ETHUSDT": 3_448, "SOLUSDT": 150},
        queue=q,
    )

    assert report["opportunities_evaluated"] == 3
    # BTC + ETH should OPEN, SOL should SKIP (below min funding).
    open_actions = [a for a in report["actions"] if a == "open"]
    assert len(open_actions) == 2
    # 2 recs emitted (OPEN), 1 SKIP (no rec).
    assert report["recommendations_emitted"] == 2
    pending = q.pending()
    assert len(pending) == 2
    assert all(r.strategy == "funding_harvest" for r in pending)


@pytest.mark.asyncio
async def test_run_once_handles_bybit_failure_gracefully(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "sibyl.trading.funding_orchestrator.STATE_PATH",
        tmp_path / "state.json",
    )

    class _AllFail:
        async def get_ticker(self, symbol):
            raise RuntimeError("bybit offline")

    q = RecommendationQueue(queue_dir=tmp_path / "recs")
    report = await run_once(
        config=FundingHarvestConfig(),
        account_equity_usd=100_000,
        bybit_client=_AllFail(),
        queue=q,
    )
    # No opportunities → no orders → no recs, but we don't crash.
    assert report["opportunities_evaluated"] == 0
    assert report["orders_planned"] == 0
    assert report["recommendations_emitted"] == 0


@pytest.mark.asyncio
async def test_dry_run_does_not_post_rec(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "sibyl.trading.funding_orchestrator.STATE_PATH",
        tmp_path / "state.json",
    )
    bybit = _FakeBybit(
        {
            "BTCUSDT": _mk_ticker("BTCUSDT", mark=72_010, funding=0.0005, spot=72_000),
            "ETHUSDT": _mk_ticker("ETHUSDT", mark=3_450, funding=0.0004, spot=3_448),
            "SOLUSDT": _mk_ticker("SOLUSDT", mark=150, funding=0.0005, spot=150),
        }
    )
    q = RecommendationQueue(queue_dir=tmp_path / "recs")
    report = await run_once(
        config=FundingHarvestConfig(),
        account_equity_usd=100_000,
        bybit_client=bybit,
        kraken_spot_prices={"BTCUSDT": 72_000, "ETHUSDT": 3_448, "SOLUSDT": 150},
        queue=q,
        dry_run=True,
    )
    assert report["recommendations_emitted"] == 0
    assert q.pending() == []


def test_state_roundtrip(tmp_path: Path):
    from sibyl.trading.funding_harvest import FundingPosition

    path = tmp_path / "state.json"
    p = FundingPosition(
        symbol="BTCUSDT",
        spot_qty=0.2,
        perp_qty=0.2,
        spot_entry_usd=14_400,
        perp_entry_usd=14_400,
        opened_at_iso="2026-04-24T12:00:00Z",
    )
    _save_positions({"BTCUSDT": p}, path=path)
    restored = _load_positions(path=path)
    assert "BTCUSDT" in restored
    assert restored["BTCUSDT"].spot_qty == pytest.approx(0.2)


def test_order_to_rec_shape():
    opp = FundingOpportunity(
        symbol="BTCUSDT",
        funding_rate_8h=0.0003,
        spot_price=72_000,
        perp_mark_price=72_010,
        basis_pct=0.000139,
    )
    order = FundingOrder(
        symbol="BTCUSDT",
        action=FundingAction.OPEN,
        spot_side="BUY",
        spot_qty=0.2,
        perp_side="Sell",
        perp_qty=0.2,
        reason="funding=0.00030 (32.9% APY)",
    )
    rec = _order_to_recommendation(order, opp)
    assert rec.strategy == "funding_harvest"
    assert rec.ticker == "BTCUSDT"
    assert rec.side == "OPEN_PAIR"
    assert rec.qty == 0.2
    assert "APY" in rec.reason
    assert 0 < rec.confidence <= 0.95
    assert "consecutive_negative_funding_3x" in rec.kill_switches
