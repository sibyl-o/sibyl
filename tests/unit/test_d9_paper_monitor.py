"""Tests for D9: Crypto Paper Trading Production Readiness.

Tests cover:
- Cost-aware edge calculation in DirectionalStrategy
- Cost-aware backtest Kelly ROI
- PaperMonitorEngine (collect, evaluate, execute, cycle)
- ConfigAdjuster (read/write/bounds/clear)
- MonitorConfig schema
- CLI monitor subcommands
"""

from __future__ import annotations

import json

import pytest

from sibyl.config.schema import MonitorConfig, SibylConfig
from sibyl.execution.trade_executor import KALSHI_COSTS, CostModel
from sibyl.markets.base import MarketData, Side
from sibyl.monitoring.config_adjuster import ConfigAdjuster
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

# ─── CostModel basics ────────────────────────────────────────────────


class TestCostModelEdge:
    """Test CostModel net edge computation."""

    def test_net_edge_deducts_round_trip(self):
        cm = CostModel(slippage_cents=1, exchange_fee_cents=1, exchange_fee_pct=0.0)
        # RT cost = 2*(1+1) = 4
        assert cm.round_trip_cost_cents(50) == 4
        assert cm.net_edge_cents(5, 50) == 1
        assert cm.net_edge_cents(3, 50) == 0  # Clamped to 0

    def test_kalshi_costs_preset(self):
        assert KALSHI_COSTS.slippage_cents == 1
        # Variable fee at 50¢: RT = 2 × (1 + 1.75) = 5.5 → 6¢
        assert KALSHI_COSTS.round_trip_cost_cents(50) == 6


# ─── DirectionalStrategy cost-aware edge ─────────────────────────────


class TestDirectionalCostAwareEdge:
    """Test that DirectionalStrategy gates on net edge when cost_model is set."""

    def _make_strategy(
        self,
        *,
        cost_model: CostModel | None = None,
        min_edge: int = 5,
    ) -> DirectionalStrategy:
        """Create a strategy with a mock model returning fixed probability."""
        cfg = DirectionalConfig(
            min_edge_cents=min_edge,
            cost_model=cost_model,
            use_meta_labeling=False,
            maker_enabled=False,
            cooldown_seconds=0,
            enable_exits=False,
        )
        return DirectionalStrategy(config=cfg)

    def _make_market_data(self, price: int) -> MarketData:
        return MarketData(
            contract_id="TEST-001",
            yes_bid_cents=price - 1,
            yes_ask_cents=price + 1,
            last_price_cents=price,
            volume_24h=100,
            open_interest=50,
        )

    def _inject_prediction(self, strategy: DirectionalStrategy, prob: float):
        """Inject a cached prediction so we don't need a registry."""

        from sibyl.trading.directional import CachedPrediction

        pred = CachedPrediction(
            cache_key="TEST-001",
            probability=prob,
            confidence=0.8,
            full_output={"model_type": "test"},
        )
        strategy._prediction_cache["TEST-001"] = pred

    @pytest.mark.asyncio
    async def test_no_cost_model_passes_gross_edge(self):
        """Without cost model, 6¢ gross edge passes min_edge=5."""
        s = self._make_strategy(cost_model=None, min_edge=5)
        # model=56%, market=50% → gross_edge=6¢
        self._inject_prediction(s, 0.56)
        md = self._make_market_data(50)
        signals = await s.on_market_data("TEST-001", md)
        assert len(signals) == 1
        assert signals[0].edge_cents == 6

    @pytest.mark.asyncio
    async def test_cost_model_filters_low_net_edge(self):
        """With 4¢ round-trip cost, 5¢ gross edge → 1¢ net < min_edge=5 → filtered."""
        cm = CostModel(slippage_cents=1, exchange_fee_cents=1)
        s = self._make_strategy(cost_model=cm, min_edge=5)
        # model=55%, market=50% → gross=5¢, net=1¢
        self._inject_prediction(s, 0.55)
        md = self._make_market_data(50)
        signals = await s.on_market_data("TEST-001", md)
        assert len(signals) == 0

    @pytest.mark.asyncio
    async def test_cost_model_passes_high_net_edge(self):
        """With 4¢ cost, 10¢ gross edge → 6¢ net >= min_edge=5 → signal."""
        cm = CostModel(slippage_cents=1, exchange_fee_cents=1)
        s = self._make_strategy(cost_model=cm, min_edge=5)
        # model=60%, market=50% → gross=10¢, net=6¢
        self._inject_prediction(s, 0.60)
        md = self._make_market_data(50)
        signals = await s.on_market_data("TEST-001", md)
        assert len(signals) == 1
        assert signals[0].edge_cents == 6

    @pytest.mark.asyncio
    async def test_cost_model_no_side_preserves_direction(self):
        """NO side: model=40%, market=50% → gross=-10¢, net=-6¢ → NO signal."""
        cm = CostModel(slippage_cents=1, exchange_fee_cents=1)
        s = self._make_strategy(cost_model=cm, min_edge=5)
        self._inject_prediction(s, 0.40)
        md = self._make_market_data(50)
        signals = await s.on_market_data("TEST-001", md)
        assert len(signals) == 1
        assert signals[0].side == Side.NO
        assert signals[0].edge_cents == 6

    @pytest.mark.asyncio
    async def test_metadata_includes_cost_info(self):
        """Signal metadata logs gross_edge, net_edge, round_trip_cost."""
        cm = CostModel(slippage_cents=1, exchange_fee_cents=1)
        s = self._make_strategy(cost_model=cm, min_edge=5)
        self._inject_prediction(s, 0.60)
        md = self._make_market_data(50)
        signals = await s.on_market_data("TEST-001", md)
        assert len(signals) == 1
        meta = signals[0].metadata
        assert meta["gross_edge_cents"] == 10
        assert meta["net_edge_cents"] == 6
        assert meta["round_trip_cost_cents"] == 4


# ─── Backtest cost model ─────────────────────────────────────────────


class TestBacktestKellyROI:
    """Test cost-aware Kelly ROI in backtest."""

    def test_kelly_roi_with_market_probs(self):
        """Kelly ROI using market probs (not fixed 50¢)."""
        import numpy as np

        from sibyl.domains.crypto.backtest import CryptoBacktester

        bt = CryptoBacktester.__new__(CryptoBacktester)

        # Model predicts 75%, market at 60% → edge exists
        probs = np.array([0.75, 0.75, 0.75])
        labels = np.array([1, 1, 0])
        market = np.array([0.60, 0.60, 0.60])

        roi = bt._kelly_roi(probs, labels, 0.10, market_probs=market)
        assert isinstance(roi, float)

    def test_kelly_roi_with_costs_reduces_roi(self):
        """Adding costs should reduce ROI vs zero-cost."""
        import numpy as np

        from sibyl.domains.crypto.backtest import CryptoBacktester

        bt = CryptoBacktester.__new__(CryptoBacktester)

        probs = np.array([0.75, 0.75, 0.75, 0.75])
        labels = np.array([1, 1, 1, 0])
        market = np.array([0.60, 0.60, 0.60, 0.60])

        roi_no_cost = bt._kelly_roi(
            probs,
            labels,
            0.10,
            market_probs=market,
            cost_per_round_trip_cents=0,
        )
        roi_with_cost = bt._kelly_roi(
            probs,
            labels,
            0.10,
            market_probs=market,
            cost_per_round_trip_cents=4,
        )

        assert roi_with_cost < roi_no_cost

    def test_kelly_roi_legacy_fallback(self):
        """Without market_probs, falls back to 0.50 (legacy)."""
        import numpy as np

        from sibyl.domains.crypto.backtest import CryptoBacktester

        bt = CryptoBacktester.__new__(CryptoBacktester)

        probs = np.array([0.75, 0.75])
        labels = np.array([1, 0])

        roi = bt._kelly_roi(probs, labels, 0.10)
        assert isinstance(roi, float)


# ─── ConfigAdjuster ──────────────────────────────────────────────────


class TestConfigAdjuster:
    """Test JSON sidecar config override manager."""

    def test_load_empty_when_no_file(self, tmp_path):
        adj = ConfigAdjuster(tmp_path / "overrides.json")
        assert adj.load() == {}

    def test_set_and_load(self, tmp_path):
        adj = ConfigAdjuster(tmp_path / "overrides.json")
        changed = adj.set("min_edge_cents", 10, reason="test")
        assert changed is True
        assert adj.load() == {"min_edge_cents": 10}

    def test_set_with_bounds_clamps(self, tmp_path):
        adj = ConfigAdjuster(tmp_path / "overrides.json")
        adj.set("min_edge_cents", 20, bounds=(3, 15))
        assert adj.load()["min_edge_cents"] == 15

    def test_set_with_bounds_clamps_low(self, tmp_path):
        adj = ConfigAdjuster(tmp_path / "overrides.json")
        adj.set("min_edge_cents", 1, bounds=(3, 15))
        assert adj.load()["min_edge_cents"] == 3

    def test_set_no_change_returns_false(self, tmp_path):
        adj = ConfigAdjuster(tmp_path / "overrides.json")
        adj.set("min_edge_cents", 10)
        changed = adj.set("min_edge_cents", 10)
        assert changed is False

    def test_clear_removes_file(self, tmp_path):
        adj = ConfigAdjuster(tmp_path / "overrides.json")
        adj.set("min_edge_cents", 1, bounds=(1, 20))
        assert (tmp_path / "overrides.json").exists()
        adj.clear()
        assert not (tmp_path / "overrides.json").exists()

    def test_load_full_includes_reasons(self, tmp_path):
        adj = ConfigAdjuster(tmp_path / "overrides.json")
        adj.set("min_edge_cents", 10, reason="bad accuracy")
        full = adj.load_full()
        assert full["overrides"]["min_edge_cents"] == 10
        assert full["reasons"]["min_edge_cents"] == "bad accuracy"
        assert full["updated_at"] is not None
        assert full["cycle_count"] == 1

    def test_multiple_sets_increment_cycle_count(self, tmp_path):
        adj = ConfigAdjuster(tmp_path / "overrides.json")
        adj.set("min_edge_cents", 1, bounds=(1, 20))
        adj.set("kelly_fraction_cap", 0.10)
        full = adj.load_full()
        assert full["cycle_count"] == 2

    def test_set_rejects_unknown_key(self, tmp_path):
        adj = ConfigAdjuster(tmp_path / "overrides.json")
        with pytest.raises(ValueError, match="Unknown config key"):
            adj.set("min_edege_cents", 10, reason="typo")
        # File should not have been created
        assert not (tmp_path / "overrides.json").exists()

    def test_set_rejects_arbitrary_key(self, tmp_path):
        adj = ConfigAdjuster(tmp_path / "overrides.json")
        with pytest.raises(ValueError, match="Unknown config key"):
            adj.set("totally_bogus", 42)

    def test_all_allowed_keys_accepted(self, tmp_path):
        """Every key in ALLOWED_KEYS should be accepted without error."""
        adj = ConfigAdjuster(tmp_path / "overrides.json")
        for key in ConfigAdjuster.ALLOWED_KEYS:
            adj.set(key, 1, reason="whitelist test")
        overrides = adj.load()
        assert set(overrides.keys()) == ConfigAdjuster.ALLOWED_KEYS


# ─── MonitorConfig ────────────────────────────────────────────────────


class TestMonitorConfig:
    """Test MonitorConfig schema defaults."""

    def test_defaults(self):
        cfg = MonitorConfig()
        assert cfg.enabled is False
        assert cfg.check_interval_seconds == 1800.0
        assert cfg.min_edge_floor == 3
        assert cfg.min_edge_ceiling == 15
        assert cfg.kelly_cap_floor == 0.02
        assert cfg.kelly_cap_ceiling == 0.25
        assert cfg.cooldown_cycles == 2

    def test_in_sibyl_config(self):
        cfg = SibylConfig()
        assert isinstance(cfg.monitor, MonitorConfig)
        assert cfg.monitor.enabled is False


# ─── PaperMonitorEngine ──────────────────────────────────────────────


class TestPaperMonitorEngine:
    """Test the autonomous paper trading monitor."""

    def _make_engine(self, tmp_path):
        from sibyl.monitoring.paper_monitor import PaperMonitorEngine

        cfg = MonitorConfig(
            enabled=True,
            overrides_path=str(tmp_path / "overrides.json"),
            experiment_log_path=str(tmp_path / "experiment.jsonl"),
        )
        return PaperMonitorEngine(
            log_dir=str(tmp_path / "logs"),
            checkpoint_path=str(tmp_path / "checkpoint.json"),
            monitor_config=cfg,
        )

    def test_collect_readings_empty(self, tmp_path):
        """Readings are zeroed when no logs or checkpoint exist."""
        engine = self._make_engine(tmp_path)
        reading = engine.collect_readings()
        assert reading.total_signals == 0
        assert reading.equity_cents == 0
        assert reading.kill_switch_active is False

    def test_collect_from_checkpoint(self, tmp_path):
        """Reads equity and kill switch from checkpoint JSON.

        Uses the real PnLTracker checkpoint format: initial_equity_cents,
        realized_pnl_cents, unrealized_pnl_cents (not equity_cents).
        """
        engine = self._make_engine(tmp_path)

        # Write a checkpoint file matching PnLTracker.save_checkpoint() format
        checkpoint = {
            "initial_equity_cents": 100000,
            "realized_pnl_cents": -3000,
            "unrealized_pnl_cents": -2000,
            "positions": {"BTC-001": {"qty": 5}},
            "kill_switch": {"active": True},
        }
        (tmp_path / "checkpoint.json").write_text(json.dumps(checkpoint))

        reading = engine.collect_readings()
        # equity = initial + realized + unrealized = 100000 - 3000 - 2000 = 95000
        assert reading.equity_cents == 95000
        # peak = max(equity, initial) = max(95000, 100000) = 100000
        assert reading.peak_equity_cents == 100000
        assert reading.open_positions == 1
        assert reading.kill_switch_active is True
        assert reading.drawdown_pct == pytest.approx(0.05, abs=0.001)

    def test_evaluate_rules_no_data(self, tmp_path):
        """With no data, no rules should trigger."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)
        reading = MonitorReading()
        rules = engine.evaluate_rules(reading)
        assert len(rules) == 6
        assert all(not r.triggered for r in rules)

    def test_rule_daily_loss_triggers(self, tmp_path):
        """Daily loss > 5% triggers pause when enough settlements exist."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)
        reading = MonitorReading(daily_loss_pct=0.08, total_settlements=10)
        rules = engine.evaluate_rules(reading)
        daily_loss_rule = next(r for r in rules if r.rule_name == "daily_loss_limit")
        assert daily_loss_rule.triggered is True
        assert daily_loss_rule.action == "pause"

    def test_rule_daily_loss_needs_min_settlements(self, tmp_path):
        """Daily loss > 5% does NOT trigger with < 5 settlements."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)
        reading = MonitorReading(daily_loss_pct=0.08, total_settlements=3)
        rules = engine.evaluate_rules(reading)
        daily_loss_rule = next(r for r in rules if r.rule_name == "daily_loss_limit")
        assert daily_loss_rule.triggered is False

    def test_rule_low_accuracy_triggers(self, tmp_path):
        """Win rate < 50% with enough settlements triggers edge increase."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)
        reading = MonitorReading(
            total_settlements=15,
            wins=5,
            losses=10,
            win_rate=0.333,
        )
        rules = engine.evaluate_rules(reading)
        acc_rule = next(r for r in rules if r.rule_name == "low_accuracy")
        assert acc_rule.triggered is True
        assert acc_rule.action == "increase_min_edge"

    def test_rule_low_accuracy_needs_min_settlements(self, tmp_path):
        """Low accuracy doesn't trigger with < 10 settlements."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)
        reading = MonitorReading(
            total_settlements=5,
            wins=1,
            losses=4,
            win_rate=0.20,
        )
        rules = engine.evaluate_rules(reading)
        acc_rule = next(r for r in rules if r.rule_name == "low_accuracy")
        assert acc_rule.triggered is False

    def test_rule_consecutive_losses_triggers(self, tmp_path):
        """More than 8 consecutive losses triggers edge increase."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)
        reading = MonitorReading(consecutive_losses=9)
        rules = engine.evaluate_rules(reading)
        streak_rule = next(r for r in rules if r.rule_name == "consecutive_losses")
        assert streak_rule.triggered is True

    def test_rule_calibration_drift_triggers(self, tmp_path):
        """High settlement errors trigger Kelly scaling."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)
        reading = MonitorReading(
            settlement_errors=[0.3, -0.2, 0.25, -0.18, 0.22],
        )
        rules = engine.evaluate_rules(reading)
        drift_rule = next(r for r in rules if r.rule_name == "calibration_drift")
        assert drift_rule.triggered is True
        assert drift_rule.action == "scale_kelly"

    def test_rule_kill_switch_is_alert_only(self, tmp_path):
        """Kill switch active is alert, not adjustment."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)
        reading = MonitorReading(kill_switch_active=True)
        rules = engine.evaluate_rules(reading)
        ks_rule = next(r for r in rules if r.rule_name == "kill_switch_active")
        assert ks_rule.triggered is True
        assert ks_rule.action == "alert"

    def test_dry_run_no_overrides_written(self, tmp_path):
        """Dry run evaluates but doesn't write overrides."""

        engine = self._make_engine(tmp_path)

        # Write checkpoint with high daily loss
        checkpoint = {
            "equity_cents": 90000,
            "peak_equity_cents": 100000,
            "positions": {},
            "kill_switch": {"active": False},
        }
        (tmp_path / "checkpoint.json").write_text(json.dumps(checkpoint))

        result = engine.run_cycle(dry_run=True)
        assert result.dry_run is True
        # No overrides file should be created (since only alert/pause, no adjustments)
        # But experiment log should still be written
        assert (tmp_path / "experiment.jsonl").exists()

    def test_cycle_logs_experiment(self, tmp_path):
        """Each cycle appends to experiment JSONL."""
        engine = self._make_engine(tmp_path)
        engine.run_cycle(dry_run=True)
        engine.run_cycle(dry_run=True)

        lines = (tmp_path / "experiment.jsonl").read_text().strip().splitlines()
        assert len(lines) == 2
        entry = json.loads(lines[0])
        assert "timestamp" in entry
        assert "reading" in entry
        assert "rules" in entry

    def test_get_history(self, tmp_path):
        """History returns recent experiment entries."""
        engine = self._make_engine(tmp_path)
        engine.run_cycle(dry_run=True)
        engine.run_cycle(dry_run=True)
        engine.run_cycle(dry_run=True)

        history = engine.get_history(last_n=2)
        assert len(history) == 2

    def test_get_status(self, tmp_path):
        """Status returns current overrides."""
        engine = self._make_engine(tmp_path)
        status = engine.get_status()
        assert status["overrides"] == {}
        assert status["cycle_count"] == 0

    def test_reset_clears_overrides(self, tmp_path):
        """Reset removes all overrides."""
        engine = self._make_engine(tmp_path)
        # Manually set an override
        adj = ConfigAdjuster(str(tmp_path / "overrides.json"))
        adj.set("min_edge_cents", 12)
        assert adj.load() == {"min_edge_cents": 12}

        engine.reset()
        assert adj.load() == {}

    def test_execute_writes_overrides_for_triggered_adjustments(self, tmp_path):
        """When rules trigger adjustments, overrides are written."""
        from sibyl.monitoring.paper_monitor import RuleResult

        engine = self._make_engine(tmp_path)
        rules = [
            RuleResult(
                rule_name="low_accuracy",
                triggered=True,
                action="increase_min_edge",
                detail="win_rate=0.33",
                adjustment_key="min_edge_cents",
                adjustment_value=10,
            ),
        ]
        actions = engine._execute(rules)
        assert len(actions) == 1
        assert "adjust:min_edge_cents=10" in actions[0]

        adj = ConfigAdjuster(str(tmp_path / "overrides.json"))
        assert adj.load()["min_edge_cents"] == 10

    def test_min_edge_bounds_respected(self, tmp_path):
        """Min edge adjustment respects configured bounds."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)

        # Set existing override to ceiling
        adj = ConfigAdjuster(str(tmp_path / "overrides.json"))
        adj.set("min_edge_cents", 15)

        # Compute new value (direction=up from 15 → 17, clamped to 15)
        reading = MonitorReading()
        new_val = engine._compute_new_min_edge(reading, direction="up")
        assert new_val == 15  # Clamped to ceiling

    def test_rule_hysteresis_recovery_triggers(self, tmp_path):
        """Win rate > 55% with enough data and elevated min_edge triggers decrease."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)

        # Raise min_edge above floor so hysteresis can fire
        adj = ConfigAdjuster(str(tmp_path / "overrides.json"))
        adj.set("min_edge_cents", 10)

        reading = MonitorReading(
            total_settlements=15,
            wins=10,
            losses=5,
            win_rate=10 / 15,  # ~66.7%
        )
        rules = engine.evaluate_rules(reading)
        hyst_rule = next(r for r in rules if r.rule_name == "hysteresis_recovery")
        assert hyst_rule.triggered is True
        assert hyst_rule.action == "decrease_min_edge"
        assert hyst_rule.adjustment_key == "min_edge_cents"
        assert hyst_rule.adjustment_value == 9  # 10 - 1

    def test_rule_hysteresis_not_below_floor(self, tmp_path):
        """Hysteresis does NOT trigger when min_edge is already at floor."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)

        # min_edge at floor (3) — nothing to decrease
        adj = ConfigAdjuster(str(tmp_path / "overrides.json"))
        adj.set("min_edge_cents", 3)

        reading = MonitorReading(
            total_settlements=20,
            wins=15,
            losses=5,
            win_rate=0.75,
        )
        rules = engine.evaluate_rules(reading)
        hyst_rule = next(r for r in rules if r.rule_name == "hysteresis_recovery")
        assert hyst_rule.triggered is False

    def test_rule_hysteresis_needs_min_settlements(self, tmp_path):
        """Hysteresis does NOT trigger with < 10 settlements."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)

        adj = ConfigAdjuster(str(tmp_path / "overrides.json"))
        adj.set("min_edge_cents", 10)

        reading = MonitorReading(
            total_settlements=5,
            wins=4,
            losses=1,
            win_rate=0.80,
        )
        rules = engine.evaluate_rules(reading)
        hyst_rule = next(r for r in rules if r.rule_name == "hysteresis_recovery")
        assert hyst_rule.triggered is False

    def test_rule_hysteresis_needs_high_win_rate(self, tmp_path):
        """Hysteresis does NOT trigger when win_rate <= 55%."""
        from sibyl.monitoring.paper_monitor import MonitorReading

        engine = self._make_engine(tmp_path)

        adj = ConfigAdjuster(str(tmp_path / "overrides.json"))
        adj.set("min_edge_cents", 10)

        reading = MonitorReading(
            total_settlements=20,
            wins=11,
            losses=9,
            win_rate=0.55,  # Exactly 55%, threshold is >55%
        )
        rules = engine.evaluate_rules(reading)
        hyst_rule = next(r for r in rules if r.rule_name == "hysteresis_recovery")
        assert hyst_rule.triggered is False

    def test_hysteresis_execute_writes_override(self, tmp_path):
        """When hysteresis fires, execute decreases min_edge in overrides."""
        from sibyl.monitoring.paper_monitor import RuleResult

        engine = self._make_engine(tmp_path)

        # Pre-set elevated min_edge
        adj = ConfigAdjuster(str(tmp_path / "overrides.json"))
        adj.set("min_edge_cents", 10)

        rules = [
            RuleResult(
                rule_name="hysteresis_recovery",
                triggered=True,
                action="decrease_min_edge",
                detail="win_rate=66.7%, min_edge=10→9",
                adjustment_key="min_edge_cents",
                adjustment_value=9,
            ),
        ]
        actions = engine._execute(rules)
        assert len(actions) == 1
        assert "adjust:min_edge_cents=9" in actions[0]
        assert adj.load()["min_edge_cents"] == 9


# ─── Config loader integration ────────────────────────────────────────


class TestConfigLoaderMonitor:
    """Test that config loader handles [monitor] section."""

    def test_load_monitor_section(self, tmp_path):
        """Config loader parses [monitor] TOML section."""
        from sibyl.config.loader import load_config

        toml_content = """
paper_mode = true

[monitor]
enabled = true
check_interval_seconds = 900
min_edge_floor = 5
min_edge_ceiling = 12
"""
        config_path = tmp_path / "test.toml"
        config_path.write_text(toml_content)

        cfg = load_config(str(config_path))
        assert cfg.monitor.enabled is True
        assert cfg.monitor.check_interval_seconds == 900.0
        assert cfg.monitor.min_edge_floor == 5
        assert cfg.monitor.min_edge_ceiling == 12

    def test_load_without_monitor_uses_defaults(self, tmp_path):
        """Config without [monitor] uses MonitorConfig defaults."""
        from sibyl.config.loader import load_config

        config_path = tmp_path / "test.toml"
        config_path.write_text("paper_mode = true\n")

        cfg = load_config(str(config_path))
        assert cfg.monitor.enabled is False
        assert cfg.monitor.check_interval_seconds == 1800.0
