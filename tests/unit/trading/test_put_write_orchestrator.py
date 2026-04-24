"""Tests for put_write_orchestrator."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.monitoring.recommendations import RecommendationQueue
from sibyl.trading.put_write_orchestrator import (
    PutWriteConfig,
    RegimeInput,
    _vix_regime,
    contracts_to_sell,
    decide,
    run_once,
    select_contracts,
    target_expiry,
)

MON_2026_04_27 = datetime(2026, 4, 27, 14, 0, tzinfo=UTC)  # Monday


def _chain(expiry_iso: str, strikes_deltas: list[tuple[float, float]]) -> list[dict]:
    return [
        {
            "contract_symbol": f"SPY{expiry_iso.replace('-', '')[2:]}P{int(strike):08d}",
            "underlying": "SPY",
            "strike": strike,
            "expiry": expiry_iso,
            "type": "put",
            "bid": 1.20,
            "ask": 1.30,
            "delta": delta,
        }
        for strike, delta in strikes_deltas
    ]


class TestDecide:
    def test_sell_put_in_normal_regime(self):
        cfg = PutWriteConfig()
        inp = RegimeInput(
            vix=18.5,
            vvix_trend_up_days=1,
            realized_drawdown_pct=0.02,
            as_of=MON_2026_04_27,
        )
        d = decide(cfg, inp)
        assert d.sell_put
        assert d.target_delta == 0.10
        assert d.dte == 30
        # VIX=18.5 >= tail_hedge_max=18.0, so no tail hedge.
        assert d.add_tail_hedge is False

    def test_tail_hedge_when_vix_low(self):
        cfg = PutWriteConfig()
        inp = RegimeInput(
            vix=13.5,
            vvix_trend_up_days=0,
            realized_drawdown_pct=0.0,
            as_of=MON_2026_04_27,
        )
        d = decide(cfg, inp)
        assert d.sell_put
        assert d.add_tail_hedge is True

    def test_stand_down_vix_too_high(self):
        inp = RegimeInput(
            vix=35.0, vvix_trend_up_days=0, realized_drawdown_pct=0.0, as_of=MON_2026_04_27
        )
        d = decide(PutWriteConfig(), inp)
        assert not d.sell_put
        assert "vix_above_max" in d.reason

    def test_stand_down_vvix_rising(self):
        inp = RegimeInput(
            vix=16.0, vvix_trend_up_days=3, realized_drawdown_pct=0.0, as_of=MON_2026_04_27
        )
        d = decide(PutWriteConfig(), inp)
        assert not d.sell_put
        assert "vvix_rising" in d.reason

    def test_not_monday(self):
        wed = datetime(2026, 4, 29, 14, 0, tzinfo=UTC)
        inp = RegimeInput(vix=16.0, vvix_trend_up_days=0, realized_drawdown_pct=0.0, as_of=wed)
        d = decide(PutWriteConfig(), inp)
        assert not d.sell_put
        assert d.reason == "not_monday_entry_window"

    def test_drawdown_kill_priority(self):
        inp = RegimeInput(
            vix=14.0, vvix_trend_up_days=0, realized_drawdown_pct=0.15, as_of=MON_2026_04_27
        )
        d = decide(PutWriteConfig(), inp)
        assert not d.sell_put
        assert d.reason.startswith("kill_switch:drawdown")


class TestExpiryAndSelection:
    def test_target_expiry_is_next_months_third_friday(self):
        # As-of 2026-04-27 (Monday) → next month's 3rd Friday = 2026-05-15.
        cfg = PutWriteConfig()
        exp = target_expiry(cfg, MON_2026_04_27)
        assert exp.isoformat() == "2026-05-15"

    def test_select_contracts_picks_closest_to_target_delta(self):
        chain = _chain(
            "2026-05-15",
            [
                (540.0, -0.05),
                (530.0, -0.10),
                (520.0, -0.18),
            ],
        )
        short_put, _ = select_contracts(
            chain, target_delta=0.10, expiry=__import__("datetime").date(2026, 5, 15)
        )
        assert short_put is not None
        assert short_put["strike"] == 530.0

    def test_select_contracts_skips_wrong_expiry(self):
        chain = _chain("2026-06-19", [(530.0, -0.10)])
        short_put, _ = select_contracts(
            chain, target_delta=0.10, expiry=__import__("datetime").date(2026, 5, 15)
        )
        assert short_put is None

    def test_contracts_to_sell_capped_by_bankroll(self):
        cfg = PutWriteConfig()  # max_bankroll_pct=0.70
        # strike=500 × 100 = $50k per contract; $100k × 0.70 = $70k cap → 1 contract.
        n = contracts_to_sell(bankroll_usd=100_000, strike=500, config=cfg)
        assert n == 1

    def test_contracts_to_sell_zero_when_strike_too_high(self):
        cfg = PutWriteConfig()
        n = contracts_to_sell(bankroll_usd=10_000, strike=500, config=cfg)
        assert n == 0


class TestVixRegimeHelper:
    def test_labels(self):
        assert _vix_regime(10) == "complacent"
        assert _vix_regime(17) == "normal"
        assert _vix_regime(25) == "elevated"
        assert _vix_regime(35) == "stressed"


@pytest.mark.asyncio
async def test_run_once_emits_rec_on_normal_monday(tmp_path: Path, monkeypatch):
    cfg = PutWriteConfig()
    reg = RegimeInput(
        vix=16.0,
        vvix_trend_up_days=1,
        realized_drawdown_pct=0.02,
        as_of=MON_2026_04_27,
    )
    chain = _chain("2026-05-15", [(530.0, -0.10), (540.0, -0.05)])
    q = RecommendationQueue(queue_dir=tmp_path / "recs")

    report = await run_once(
        config=cfg,
        bankroll_usd=100_000,
        regime=reg,
        chain=chain,
        queue=q,
    )
    assert report["decision"] == "sell_put"
    assert report["recommendations_emitted"] == 1
    recs = q.pending()
    assert len(recs) == 1
    rec = recs[0]
    assert rec.strategy == "put_write"
    assert rec.side == "SELL_TO_OPEN"
    assert rec.qty >= 1
    assert "30-DTE put-write" in rec.reason


@pytest.mark.asyncio
async def test_run_once_no_trade_on_bad_regime(tmp_path: Path):
    cfg = PutWriteConfig()
    reg = RegimeInput(
        vix=35.0,
        vvix_trend_up_days=0,
        realized_drawdown_pct=0.0,
        as_of=MON_2026_04_27,
    )
    q = RecommendationQueue(queue_dir=tmp_path / "recs")
    report = await run_once(config=cfg, regime=reg, chain=[], queue=q)
    assert report["decision"] == "no_trade"
    assert report["recommendations_emitted"] == 0
    assert q.pending() == []


@pytest.mark.asyncio
async def test_run_once_no_suitable_put(tmp_path: Path):
    cfg = PutWriteConfig()
    reg = RegimeInput(
        vix=16.0, vvix_trend_up_days=0, realized_drawdown_pct=0.0, as_of=MON_2026_04_27
    )
    # Chain empty for this expiry.
    q = RecommendationQueue(queue_dir=tmp_path / "recs")
    report = await run_once(config=cfg, regime=reg, chain=[], queue=q)
    assert report["decision"] == "sell_put"  # gate passed
    assert report["reason"] == "no_option_chain"
    assert report["recommendations_emitted"] == 0


@pytest.mark.asyncio
async def test_dry_run_mode(tmp_path: Path):
    cfg = PutWriteConfig()
    reg = RegimeInput(
        vix=16.0, vvix_trend_up_days=1, realized_drawdown_pct=0.02, as_of=MON_2026_04_27
    )
    chain = _chain("2026-05-15", [(530.0, -0.10)])
    q = RecommendationQueue(queue_dir=tmp_path / "recs")
    report = await run_once(
        config=cfg,
        bankroll_usd=100_000,
        regime=reg,
        chain=chain,
        queue=q,
        dry_run=True,
    )
    # Gate passed, contract chosen, but no rec emitted.
    assert report["recommendations_emitted"] == 0
    assert "dry-run" in report["reason"]
    assert q.pending() == []
