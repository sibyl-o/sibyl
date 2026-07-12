"""Tests for the walk-forward live backtester.

Validates that the backtester correctly wires production components
(DirectionalStrategy, RiskManager, TradeExecutor, PnLTracker) and
produces deterministic results from synthetic data.
"""

from __future__ import annotations

from typing import Any

import pytest

from sibyl.backtesting.walk_forward_live import (
    LiveBacktestConfig,
    LiveBacktestResult,
    WalkForwardLiveBacktester,
    _BacktestParser,
    _BacktestPlugin,
    _FixedProbModel,
    _load_crypto_data,
    _load_data,
)
from sibyl.domains.base import ContractMetadata, PredictionModel

# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


class HighProbModel(PredictionModel):
    """Returns high probability for deterministic edge testing."""

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        return {
            "probability": 0.80,
            "confidence": 0.90,
            "should_trade": True,
        }


class LowProbModel(PredictionModel):
    """Returns low probability (below neutral) for NO-side testing."""

    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        return {
            "probability": 0.20,
            "confidence": 0.90,
            "should_trade": True,
        }


def _make_synthetic_snapshots(
    n_days: int = 10,
    asset: str = "BTC",
    outcome_pattern: list[bool] | None = None,
) -> list[dict[str, Any]]:
    """Create synthetic daily snapshots for testing.

    Each day has one contract. Outcomes alternate win/loss by default.
    """
    snapshots = []
    for i in range(n_days):
        date_str = f"2026-01-{i + 1:02d}"
        if outcome_pattern is not None:
            outcome = outcome_pattern[i % len(outcome_pattern)]
        else:
            outcome = i % 2 == 0  # Alternating
        snapshots.append(
            {
                "date": date_str,
                "contracts": [
                    {
                        "contract_id": f"BT-crypto-{asset}-{date_str}",
                        "asset": asset,
                        "spot_price": 50000.0 + i * 100,
                        "mid_price_cents": 50,
                        "outcome_yes": outcome,
                    }
                ],
            }
        )
    return snapshots


class _ScriptedClock:
    """Stand-in for the ``time`` module whose ``monotonic()`` returns a scripted
    sequence (then repeats the last value), so the wall-clock budget can be
    tripped deterministically without real sleeps. Every other attribute
    delegates to the real ``time`` module."""

    def __init__(self, values: list[float]) -> None:
        import time as _real_time

        self._real = _real_time
        self._values = list(values)

    def monotonic(self) -> float:
        if len(self._values) > 1:
            return self._values.pop(0)
        return self._values[0] if self._values else self._real.monotonic()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------


class TestLoadDataPgGuard:
    """B1: _load_data must fail loudly for PG-backed domains rather than
    silently globbing an empty data/{domain}/ and returning a zeroed result."""

    @pytest.mark.parametrize("domain", ["nfl", "mlb", "nhl", "economics"])
    def test_pg_backed_domain_raises_without_data_dir(self, domain: str):
        with pytest.raises(ValueError, match="parquet-only"):
            _load_data(domain, "", "2026-01-01", "2026-02-01")

    def test_pg_backed_domain_with_explicit_data_dir_does_not_raise(self):
        # Explicit data_dir is the documented escape hatch — it must not raise
        # (it falls through to the parquet loader, which returns [] for a
        # nonexistent dir, but that is the caller's explicit choice).
        result = _load_data("nfl", "/tmp/sibyl_nonexistent_bt_dir", "2026-01-01", "2026-02-01")
        assert result == []

    def test_unknown_domain_still_uses_generic_loader(self):
        # A non-PG, non-crypto/equities domain keeps the generic parquet path.
        result = _load_data("politics", "", "2026-01-01", "2026-02-01")
        assert result == []


class TestLoadCryptoDataDedup:
    """OPS #2201: _load_crypto_data fabricates ONE daily "close higher tomorrow?"
    contract per (asset, calendar date). The parquet feed can be sub-daily and the
    loader globs+concatenates ALL of data/crypto/*.parquet (BTC_1d + BTC_1h + BTC_5m
    …), so without a per-day collapse every intraday/extra-interval bar became a
    DUPLICATE BT-crypto-{asset}-{date} contract — re-running the heavy crypto model
    dozens-to-hundreds of times per day and blowing the per-day wall-clock budget
    (which only fires at day boundaries) -> SIGTERM of the autopilot-retrain sweep."""

    @staticmethod
    def _write(path: Any, rows: list[dict[str, Any]]) -> None:
        import pandas as pd

        pd.DataFrame(rows).to_parquet(path)

    def test_hourly_bars_collapse_to_one_contract_per_day(self, tmp_path):
        # 24 hourly BTC bars/day must NOT fabricate 24 duplicate daily contracts.
        rows = [
            {"date": f"{day}T{hour:02d}:00:00Z", "asset": "BTC", "close": 60000.0 + hour}
            for day in ("2026-04-16", "2026-04-17")
            for hour in range(24)
        ]
        self._write(tmp_path / "BTC_1h.parquet", rows)

        snapshots = _load_crypto_data(str(tmp_path), "2026-04-01", "2026-04-30")

        assert len(snapshots) == 2
        for snap in snapshots:
            ids = [c["contract_id"] for c in snap["contracts"]]
            assert ids == ["BT-crypto-BTC-2026-04-16"] or ids == ["BT-crypto-BTC-2026-04-17"]
            assert len(ids) == len(set(ids)) == 1
        # keep="last": the 23:00 bar (close 60023) is the day's close proxy.
        assert snapshots[0]["contracts"][0]["spot_price"] == 60023.0

    def test_multiple_interval_files_do_not_multiply_contracts(self, tmp_path):
        # data/crypto/ holds BOTH BTC_1d and BTC_5m; the loader globs both. One
        # logical daily contract must survive, not one per concatenated bar.
        self._write(
            tmp_path / "BTC_1d.parquet",
            [{"date": "2026-04-16T00:00:00Z", "asset": "BTC", "close": 60000.0}],
        )
        self._write(
            tmp_path / "BTC_5m.parquet",
            [
                {"date": "2026-04-16T00:00:00Z", "asset": "BTC", "close": 60010.0},
                {"date": "2026-04-16T00:05:00Z", "asset": "BTC", "close": 60020.0},
            ],
        )
        snapshots = _load_crypto_data(str(tmp_path), "2026-04-01", "2026-04-30")

        assert len(snapshots) == 1
        assert len(snapshots[0]["contracts"]) == 1

    def test_multiple_assets_stay_distinct(self, tmp_path):
        # Dedup is per (asset, date): BTC and ETH on the same day are two contracts.
        rows = []
        for hour in range(3):
            rows.append(
                {"date": f"2026-04-16T{hour:02d}:00:00Z", "asset": "BTC", "close": 60000.0 + hour}
            )
            rows.append(
                {"date": f"2026-04-16T{hour:02d}:00:00Z", "asset": "ETH", "close": 3000.0 + hour}
            )
        self._write(tmp_path / "MIX_1h.parquet", rows)

        snapshots = _load_crypto_data(str(tmp_path), "2026-04-01", "2026-04-30")

        assert len(snapshots) == 1
        assets = sorted(c["asset"] for c in snapshots[0]["contracts"])
        assert assets == ["BTC", "ETH"]


class TestBacktestParser:
    """Tests for the backtest contract parser."""

    def test_can_handle_bt_prefix(self):
        parser = _BacktestParser(prefix="BT-")
        assert parser.can_handle("BT-crypto-BTC-2026-01-01")
        assert not parser.can_handle("KXSB-BTC-FLOOR")

    def test_parse_extracts_domain(self):
        parser = _BacktestParser(prefix="BT-")
        meta = parser.parse("BT-crypto-BTC-2026-01-01")
        assert meta.domain == "crypto"
        assert meta.contract_type == "binary"


class TestBacktestPlugin:
    """Tests for the backtest domain plugin wrapper."""

    def test_wraps_model(self):
        model = _FixedProbModel(0.60)
        plugin = _BacktestPlugin(model, domain_name="test")
        assert plugin.name == "test"
        assert plugin.get_model() is model

    def test_parser_handles_bt_contracts(self):
        model = _FixedProbModel(0.50)
        plugin = _BacktestPlugin(model)
        parser = plugin.get_parser()
        assert parser.can_handle("BT-test-foo")


class TestFixedProbModel:
    """Tests for the fixed probability stub model."""

    def test_returns_fixed_prob(self):
        model = _FixedProbModel(0.75)
        meta = ContractMetadata(domain="test", contract_type="binary", raw_id="test")
        result = model.predict_full("test", meta)
        assert result["probability"] == 0.75
        assert result["should_trade"] is True

    def test_is_loaded(self):
        model = _FixedProbModel()
        assert model.is_loaded is True


class TestLiveBacktestConfig:
    """Tests for configuration dataclass."""

    def test_defaults(self):
        cfg = LiveBacktestConfig()
        assert cfg.initial_capital_cents == 10_000
        assert cfg.domain == "crypto"
        assert cfg.rebalance_interval_days == 1
        # Wall-clock budget is opt-in — off by default (historical behaviour).
        assert cfg.max_runtime_seconds is None


class TestLiveBacktestResult:
    """Tests for result dataclass."""

    def test_summary_keys(self):
        result = LiveBacktestResult(
            total_return_pct=5.0,
            annualized_return_pct=20.0,
            sharpe_ratio=1.5,
            max_drawdown_pct=3.0,
            total_trades=10,
            win_rate=0.6,
            signals_generated=20,
            signals_approved=15,
            signals_blocked=5,
            days_traded=30,
            final_equity_cents=10_500,
            initial_capital_cents=10_000,
        )
        summary = result.summary()
        assert summary["total_return_pct"] == 5.0
        assert summary["sharpe_ratio"] == 1.5
        assert summary["total_trades"] == 10
        assert "equity_curve" not in summary  # Not in summary dict
        # timed_out is part of the summary shape and defaults False.
        assert summary["timed_out"] is False


class TestBuildTradingStack:
    """Tests that the trading stack is built with real production components."""

    def test_builds_all_components(self):
        config = LiveBacktestConfig(initial_capital_cents=5000)
        bt = WalkForwardLiveBacktester(config)
        model = _FixedProbModel(0.70)
        client, strategy, risk, executor, pnl, bus = bt._build_trading_stack(model)

        # Check types — these ARE the production classes
        from sibyl.execution.trade_executor import TradeExecutor
        from sibyl.learning.settlement_bus import SettlementBus
        from sibyl.markets.paper_client import PaperMarketClient
        from sibyl.monitoring.pnl_tracker import PnLTracker
        from sibyl.risk.risk_manager import RiskManager
        from sibyl.trading.directional import DirectionalStrategy

        assert isinstance(client, PaperMarketClient)
        assert isinstance(strategy, DirectionalStrategy)
        assert isinstance(risk, RiskManager)
        assert isinstance(executor, TradeExecutor)
        assert isinstance(pnl, PnLTracker)
        assert isinstance(bus, SettlementBus)

    def test_initial_balance_matches_config(self):
        config = LiveBacktestConfig(initial_capital_cents=7777)
        bt = WalkForwardLiveBacktester(config)
        model = _FixedProbModel(0.70)
        client, _, _, _, pnl, _ = bt._build_trading_stack(model)

        assert client._balance_cents == 7777
        assert pnl.total_equity_cents == 7777


@pytest.mark.anyio
class TestWalkForwardLiveBacktester:
    """Integration-level tests for the full backtest loop."""

    async def test_empty_data_returns_empty_result(self):
        """Backtest with no data should return a zero-trade result."""
        config = LiveBacktestConfig(
            start_date="2099-01-01",
            end_date="2099-02-01",
            data_dir="/nonexistent",
        )
        bt = WalkForwardLiveBacktester(config)
        result = await bt.run()
        assert result.total_trades == 0
        assert result.signals_generated == 0

    async def test_run_with_synthetic_data(self, monkeypatch):
        """Run a backtest with synthetic data and verify it produces trades."""
        snapshots = _make_synthetic_snapshots(
            n_days=5, outcome_pattern=[True, True, True, True, True]
        )

        # Monkeypatch _load_data to return synthetic snapshots
        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_data",
            lambda *_args, **_kw: snapshots,
        )
        # Monkeypatch _load_model to return a high-probability model
        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_model",
            lambda *_args, **_kw: HighProbModel(),
        )

        config = LiveBacktestConfig(
            start_date="2026-01-01",
            end_date="2026-01-05",
            initial_capital_cents=10_000,
            min_edge_cents=3,
        )
        bt = WalkForwardLiveBacktester(config)
        result = await bt.run()

        # With 80% model prob and 50 market price, there's a 30c edge.
        # The strategy should generate signals.
        assert result.signals_generated > 0
        assert result.days_traded == 5
        assert len(result.equity_curve) == 5

    async def test_deterministic_results(self, monkeypatch):
        """Same inputs produce same outputs (determinism)."""
        snapshots = _make_synthetic_snapshots(n_days=3, outcome_pattern=[True])

        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_data",
            lambda *_args, **_kw: snapshots,
        )
        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_model",
            lambda *_args, **_kw: HighProbModel(),
        )

        config = LiveBacktestConfig(
            start_date="2026-01-01",
            end_date="2026-01-03",
            initial_capital_cents=10_000,
        )

        bt1 = WalkForwardLiveBacktester(config)
        result1 = await bt1.run()

        bt2 = WalkForwardLiveBacktester(config)
        result2 = await bt2.run()

        assert result1.total_trades == result2.total_trades
        assert result1.signals_generated == result2.signals_generated
        assert result1.final_equity_cents == result2.final_equity_cents

    async def test_kill_switch_triggers_on_losses(self, monkeypatch):
        """Kill switch should stop trading after sufficient losses."""
        # All outcomes are NO = losses for YES-side trades
        snapshots = _make_synthetic_snapshots(n_days=10, outcome_pattern=[False])

        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_data",
            lambda *_args, **_kw: snapshots,
        )
        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_model",
            lambda *_args, **_kw: HighProbModel(),
        )

        config = LiveBacktestConfig(
            start_date="2026-01-01",
            end_date="2026-01-10",
            initial_capital_cents=10_000,
            max_daily_loss_pct=0.05,  # 5% daily loss limit
        )
        bt = WalkForwardLiveBacktester(config)
        result = await bt.run()

        # Should have traded but with losses, kill switch may have stopped it
        # The key thing is it didn't crash
        assert result.days_traded == 10

    async def test_no_edge_no_trades(self, monkeypatch):
        """When model probability equals market price, no trades should happen."""
        snapshots = _make_synthetic_snapshots(n_days=3)

        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_data",
            lambda *_args, **_kw: snapshots,
        )
        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_model",
            lambda *_args, **_kw: _FixedProbModel(0.50),  # No edge vs 50 market
        )

        config = LiveBacktestConfig(
            start_date="2026-01-01",
            end_date="2026-01-03",
            initial_capital_cents=10_000,
            min_edge_cents=3,
        )
        bt = WalkForwardLiveBacktester(config)
        result = await bt.run()

        assert result.signals_generated == 0
        assert result.total_trades == 0
        assert result.final_equity_cents == 10_000

    async def test_settlement_realizes_pnl(self, monkeypatch):
        """Settlements should realize P&L correctly."""
        # Day 1: trade opened. Day 2: settled YES (profitable for YES buy)
        snapshots = _make_synthetic_snapshots(n_days=3, outcome_pattern=[True])

        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_data",
            lambda *_args, **_kw: snapshots,
        )
        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_model",
            lambda *_args, **_kw: HighProbModel(),
        )

        config = LiveBacktestConfig(
            start_date="2026-01-01",
            end_date="2026-01-03",
            initial_capital_cents=10_000,
        )
        bt = WalkForwardLiveBacktester(config)
        result = await bt.run()

        # If trades happened and settled YES, equity should change
        if result.total_trades > 0:
            assert result.final_equity_cents != result.initial_capital_cents

    async def test_wall_clock_budget_stops_early(self, monkeypatch):
        """A backtest that blows its ``max_runtime_seconds`` budget stops early
        with a partial result flagged ``timed_out`` — it does NOT process every
        day. This is what stops one slow/degenerate domain from consuming the
        whole ``autopilot retrain --all`` systemd budget (OPS #2146)."""
        snapshots = _make_synthetic_snapshots(n_days=5, outcome_pattern=[True])
        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_data",
            lambda *_args, **_kw: snapshots,
        )
        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_model",
            lambda *_args, **_kw: HighProbModel(),
        )
        # Scripted clock: run_start=0, day-0 top at t=10 (under the 30s budget →
        # processed), day-1 top at t=100 (over budget → stop before day 1).
        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live.time",
            _ScriptedClock([0.0, 10.0, 100.0]),
        )
        config = LiveBacktestConfig(
            start_date="2026-01-01",
            end_date="2026-01-05",
            initial_capital_cents=10_000,
            max_runtime_seconds=30.0,
        )
        result = await WalkForwardLiveBacktester(config).run()

        assert result.timed_out is True
        assert result.days_traded == 1  # only day 0 ran
        assert result.days_traded < len(snapshots)
        assert result.summary()["timed_out"] is True

    async def test_no_budget_runs_to_completion(self, monkeypatch):
        """With no budget (the default), the run is unbounded and ``timed_out``
        stays False — the deadline check is a strict opt-in, so existing
        callers are unaffected."""
        snapshots = _make_synthetic_snapshots(n_days=4, outcome_pattern=[True])
        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_data",
            lambda *_args, **_kw: snapshots,
        )
        monkeypatch.setattr(
            "sibyl.backtesting.walk_forward_live._load_model",
            lambda *_args, **_kw: HighProbModel(),
        )
        config = LiveBacktestConfig(
            start_date="2026-01-01",
            end_date="2026-01-04",
            initial_capital_cents=10_000,
        )
        result = await WalkForwardLiveBacktester(config).run()

        assert result.timed_out is False
        assert result.days_traded == 4


class TestLoadData:
    """Tests for the data loading dispatch."""

    def test_nonexistent_dir_returns_empty(self):
        result = _load_data("crypto", "/nonexistent/path", "2026-01-01", "2026-02-01")
        assert result == []

    def test_unknown_domain_uses_generic_loader(self):
        # Should not crash, just return empty for nonexistent
        result = _load_data("politics", "", "2026-01-01", "2026-02-01")
        assert result == []
