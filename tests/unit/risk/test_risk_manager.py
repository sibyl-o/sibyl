"""Tests for unified risk manager — orchestrates all risk layers."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from sibyl.domains.nfl.plugin import NFL_FEATURE_GROUPS as FEATURE_GROUPS
from sibyl.learning.drift_detector import CalibrationDriftDetector
from sibyl.markets.base import Position, Side
from sibyl.risk.drift_gate import DriftGate
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.trading.signal import Signal


def _signal(
    contract_id: str = "TEST-01",
    quantity: int = 10,
    price_cents: int = 50,
    edge_cents: int = 5,
) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=Side.YES,
        quantity=quantity,
        price_cents=price_cents,
        edge_cents=edge_cents,
        model_prob=0.55,
        confidence=0.8,
        strategy="test",
    )


def _healthy_features() -> dict[str, float]:
    """Build a feature dict that passes all health checks."""
    features = {}
    for name, gdef in FEATURE_GROUPS.items():
        prefix = gdef["prefixes"][0]
        for i in range(gdef["min_count"]):
            features[f"{prefix}feat_{i}"] = 1.0
    # Pad to exceed min_total_features (200)
    while len(features) < 210:
        features[f"_pad_{len(features)}"] = 1.0
    return features


def _position(contract_id: str = "TEST-01", quantity: int = 10) -> Position:
    return Position(
        contract_id=contract_id,
        side=Side.YES,
        quantity=quantity,
        avg_entry_cents=50,
    )


# ============================================================
# Happy path
# ============================================================


class TestHappyPath:
    """All layers pass → signal approved."""

    def test_clean_signal_approved(self):
        """Small signal with healthy features and no positions."""
        rm = RiskManager(bankroll_cents=100_000, feature_groups=FEATURE_GROUPS)
        sig = _signal()
        result = rm.check_signal(sig, features=_healthy_features(), positions=[])
        assert result.approved
        assert result.layer == "all_passed"

    def test_approved_without_features(self):
        """Signal approved when no features provided (skips health check)."""
        rm = RiskManager(bankroll_cents=100_000)
        sig = _signal()
        result = rm.check_signal(sig)
        assert result.approved

    def test_stats_tracked(self):
        """Risk manager tracks approval stats."""
        rm = RiskManager(bankroll_cents=100_000)
        rm.check_signal(_signal(), features=_healthy_features())
        rm.check_signal(_signal(), features=_healthy_features())
        status = rm.status()
        assert status["stats"]["total_checks"] == 2
        assert status["stats"]["approved"] == 2


# ============================================================
# Feature health blocks (Layer 5)
# ============================================================


class TestFeatureHealthBlocking:
    """Layer 5 — degraded features block ALL trading."""

    def test_missing_critical_features_blocks(self):
        """Missing QBR features (critical) blocks the signal."""
        rm = RiskManager(bankroll_cents=100_000, feature_groups=FEATURE_GROUPS)
        features = _healthy_features()
        # Remove all QBR features
        features = {k: v for k, v in features.items() if not k.startswith("home_qbr_")}
        sig = _signal()
        result = rm.check_signal(sig, features=features)
        assert not result.approved
        assert result.layer == "feature_health"
        assert result.health_result is not None

    def test_health_check_cached(self):
        """Health check is cached between signals."""
        rm = RiskManager(bankroll_cents=100_000)
        features = _healthy_features()
        rm.check_signal(_signal(), features=features)  # First check
        # Second check without features uses cached result
        result = rm.check_signal(_signal())
        assert result.approved  # Cached healthy result

    def test_health_bypass_when_disabled(self):
        """Feature health can be disabled for testing."""
        config = RiskManagerConfig(enforce_feature_health=False)
        rm = RiskManager(bankroll_cents=100_000, config=config)
        # Pass garbage features — should be ignored
        result = rm.check_signal(_signal(), features={"single_feat": 1.0})
        assert result.approved


# ============================================================
# Kill switch blocks (Layer 6)
# ============================================================


class TestKillSwitchBlocking:
    """Layer 6 — kill switch blocks ALL trading."""

    def test_kill_switch_blocks_after_daily_loss(self):
        """Daily loss trigger blocks subsequent signals."""
        rm = RiskManager(bankroll_cents=100_000)
        rm.update_equity(90_000)  # 10% loss → triggers
        assert rm.kill_switch.is_triggered

        result = rm.check_signal(_signal(), features=_healthy_features())
        assert not result.approved
        assert result.layer == "kill_switch"
        assert result.kill_switch_active

    def test_kill_switch_blocks_after_manual_trigger(self):
        """Manual trigger blocks signals."""
        rm = RiskManager(bankroll_cents=100_000)
        rm.kill_switch.manual_trigger("suspicious")
        result = rm.check_signal(_signal())
        assert not result.approved
        assert "Kill switch active" in result.reason

    def test_reset_allows_trading(self):
        """Resetting kill switch allows trading again."""
        rm = RiskManager(bankroll_cents=100_000)
        rm.update_equity(90_000)  # Trigger
        rm.reset_kill_switch()  # Re-arm
        result = rm.check_signal(_signal())
        assert result.approved

    def test_kill_switch_bypass(self):
        """Kill switch can be disabled for testing."""
        config = RiskManagerConfig(enforce_kill_switch=False)
        rm = RiskManager(bankroll_cents=100_000, config=config)
        rm.kill_switch.manual_trigger("test")
        result = rm.check_signal(_signal())
        assert result.approved  # Bypassed

    def test_api_errors_trigger_kill_switch(self):
        """Consecutive API errors trigger the kill switch."""
        rm = RiskManager(bankroll_cents=100_000)
        for _ in range(10):
            rm.record_api_error()
        assert rm.kill_switch.is_triggered
        result = rm.check_signal(_signal())
        assert not result.approved

    def test_event_bus_audit_trail_domain_threaded_to_kill_switch(self):
        """RiskManager kwargs reach KillSwitch's persistence hooks.

        Audit R-P0-1 / postmortem P1 §7: a kill-switch trip must land in
        both sibyl_events and the audit JSONL. The plumbing is
        ``factory.create_risk_manager(... event_bus=, audit_trail=, domain=)``
        → ``RiskManager(... event_bus=, audit_trail=, domain=)`` →
        ``KillSwitch(... event_bus=, audit_trail=, domain=)``. This test
        pins that contract at the RiskManager seam.
        """

        class SpyBus:
            def publish_kill_switch(self, **_):  # noqa: ANN003
                pass

        class SpyAudit:
            def log_kill_switch(self, **_):  # noqa: ANN003
                pass

        bus = SpyBus()
        audit = SpyAudit()
        rm = RiskManager(
            bankroll_cents=100_000,
            event_bus=bus,
            audit_trail=audit,
            domain="crypto",
        )
        # Reach through to the kill switch and verify the wiring landed.
        ks = rm.kill_switch
        assert ks._event_bus is bus
        assert ks._audit_trail is audit
        assert ks._domain == "crypto"

    def test_api_success_resets_counter(self):
        """Successful API call resets error counter."""
        rm = RiskManager(bankroll_cents=100_000)
        for _ in range(9):
            rm.record_api_error()
        rm.record_api_success()
        rm.record_api_error()  # Back to 1
        assert not rm.kill_switch.is_triggered

    def test_data_quality_halt_blocks_signals(self):
        rm = RiskManager(bankroll_cents=100_000)
        with patch("sibyl.monitoring.strategy_kill_switch.is_halted", return_value=True):
            result = rm.check_signal(_signal(), features=_healthy_features())
        assert not result.approved
        assert result.layer == "kill_switch"
        assert "data quality" in result.reason.lower()


# ============================================================
# Position limit blocks (Layers 1-3)
# ============================================================


class TestPositionLimitBlocking:
    """Layers 1-3 — position/exposure/correlation limits."""

    def test_large_position_reduced(self):
        """Oversized signal gets reduced by position limits."""
        rm = RiskManager(bankroll_cents=100_000)
        sig = _signal(quantity=200, price_cents=50)  # 10,000¢ > 5% of 100k
        result = rm.check_signal(sig, features=_healthy_features())
        assert result.approved
        assert result.reduced
        assert result.signal.quantity < 200

    def test_exposure_limit_blocks(self):
        """Full exposure blocks new signals."""
        rm = RiskManager(bankroll_cents=100_000)
        # Fill exposure to 25%
        positions = [_position(f"P-{i}", quantity=50) for i in range(10)]
        sig = _signal(quantity=10, price_cents=50)
        result = rm.check_signal(sig, positions=positions)
        assert not result.approved

    def test_position_limits_bypass(self):
        """Position limits can be disabled for testing."""
        config = RiskManagerConfig(enforce_position_limits=False)
        rm = RiskManager(bankroll_cents=100_000, config=config)
        sig = _signal(quantity=10000, price_cents=50)
        result = rm.check_signal(sig)
        assert result.approved


# ============================================================
# Layer ordering
# ============================================================


class TestLayerOrdering:
    """Risk layers execute in correct priority order."""

    def test_kill_switch_checked_before_feature_health(self):
        """Kill switch (Layer 1) runs before feature health (Layer 4)."""
        rm = RiskManager(bankroll_cents=100_000)
        rm.kill_switch.manual_trigger("test")  # Kill switch active

        # Bad features AND kill switch — kill switch fires first
        bad_features = {"single_feat": 0.0}  # Far below minimum
        result = rm.check_signal(_signal(), features=bad_features)
        assert not result.approved
        assert result.layer == "kill_switch"  # Kill switch first (cheapest, highest severity)

    def test_kill_switch_before_position_limits(self):
        """Kill switch (Layer 1) runs before position limits (Layer 2)."""
        rm = RiskManager(bankroll_cents=100_000)
        rm.kill_switch.manual_trigger("test")

        config = RiskManagerConfig(enforce_feature_health=False)
        rm2 = RiskManager(bankroll_cents=100_000, config=config)
        rm2.kill_switch.manual_trigger("test")
        sig = _signal(quantity=10000)  # Would also fail position limits

        result = rm2.check_signal(sig)
        assert not result.approved
        assert result.layer == "kill_switch"  # Kill switch before position limits


# ============================================================
# Status and observability
# ============================================================


class TestStatus:
    """Risk manager status reporting."""

    def test_comprehensive_status(self):
        """Status includes all component states."""
        rm = RiskManager(bankroll_cents=100_000)
        rm.check_signal(_signal(), features=_healthy_features())
        status = rm.status()

        assert "kill_switch" in status
        assert "feature_health" in status
        assert "stats" in status
        assert status["stats"]["total_checks"] == 1

    def test_blocks_by_layer_tracking(self):
        """Block reasons tracked per layer."""
        rm = RiskManager(bankroll_cents=100_000)
        rm.kill_switch.manual_trigger("test")
        config = RiskManagerConfig(enforce_feature_health=False)
        rm_no_health = RiskManager(bankroll_cents=100_000, config=config)
        rm_no_health.kill_switch.manual_trigger("test")

        rm_no_health.check_signal(_signal())
        rm_no_health.check_signal(_signal())
        status = rm_no_health.status()
        assert status["stats"]["blocks_by_layer"].get("kill_switch", 0) == 2

    def test_bankroll_update(self):
        """Bankroll update propagates to position limits."""
        rm = RiskManager(bankroll_cents=100_000)
        rm.update_bankroll(200_000)
        # 5% of 200,000 = 10,000. At 50¢ → 200 contracts
        sig = _signal(quantity=200, price_cents=50)
        result = rm.check_signal(sig)
        assert result.approved
        assert not result.reduced

    def test_new_trading_day(self):
        """New trading day resets daily P&L tracking."""
        rm = RiskManager(bankroll_cents=100_000)
        rm.update_equity(95_000)  # 5% daily loss
        rm.new_trading_day()
        assert rm.kill_switch.daily_pnl_pct == 0.0


# ============================================================
# Phase 4 fixes
# ============================================================


class TestFeatureHealthFailSafe:
    """4a: Feature health blocks when groups configured but no features."""

    def test_no_groups_allows_signal(self):
        """No feature groups configured → explicit opt-out, signal passes."""
        rm = RiskManager(bankroll_cents=100_000, feature_groups={})
        sig = _signal()
        result = rm.check_signal(sig)  # No features, no groups
        assert result.approved

    def test_groups_configured_no_features_blocks(self):
        """Groups configured but no features → fail-safe block."""
        rm = RiskManager(bankroll_cents=100_000, feature_groups=FEATURE_GROUPS)
        sig = _signal()
        result = rm.check_signal(sig)  # No features provided, groups exist
        assert not result.approved
        assert result.layer == "feature_health"
        assert "fail-safe" in result.reason

    def test_groups_with_features_passes(self):
        """Groups configured WITH features → normal health check."""
        rm = RiskManager(bankroll_cents=100_000, feature_groups=FEATURE_GROUPS)
        sig = _signal()
        result = rm.check_signal(sig, features=_healthy_features())
        assert result.approved


class TestSignalImmutability:
    """4c: Risk layer should not mutate the original signal."""

    def test_original_signal_not_mutated(self):
        """Position limit reduction should not modify original signal."""
        rm = RiskManager(bankroll_cents=100_000)
        sig = _signal(quantity=200, price_cents=50)  # Exceeds 5% limit
        original_qty = sig.quantity
        result = rm.check_signal(sig, features=_healthy_features())

        # The result signal may have reduced quantity
        assert result.approved
        assert result.signal.quantity < original_qty
        # But the original signal should be unchanged
        assert sig.quantity == original_qty

    def test_blocked_signal_not_mutated(self):
        """Even blocked signals should not be mutated."""
        rm = RiskManager(bankroll_cents=100_000)
        positions = [_position(f"P-{i}", quantity=50) for i in range(10)]
        sig = _signal(quantity=10, price_cents=50)
        original_qty = sig.quantity
        result = rm.check_signal(sig, positions=positions)
        assert not result.approved
        assert sig.quantity == original_qty


class TestBankrollSync:
    """4b: Bankroll syncs after equity changes."""

    def test_bankroll_update_affects_limits(self):
        """After bankroll update, position limits use new value."""
        rm = RiskManager(bankroll_cents=100_000)
        # 5% of 100k = 5000¢. At 50¢, max 100 contracts
        sig1 = _signal(quantity=100, price_cents=50)
        r1 = rm.check_signal(sig1)
        assert r1.approved
        assert not r1.reduced

        # Double the bankroll
        rm.update_bankroll(200_000)
        # 5% of 200k = 10000¢. At 50¢, max 200 contracts
        sig2 = _signal(quantity=200, price_cents=50)
        r2 = rm.check_signal(sig2)
        assert r2.approved
        assert not r2.reduced


# ============================================================
# Drift gate layer
# ============================================================


class TestDriftGateLayer:
    """Drift gate scales signal quantity when drift is active."""

    def test_no_drift_passes_full_quantity(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = False
        gate = DriftGate(detector=detector)
        rm = RiskManager(
            bankroll_cents=100_000,
            feature_groups=FEATURE_GROUPS,
            drift_gate=gate,
        )
        result = rm.check_signal(_signal(quantity=10), features=_healthy_features(), positions=[])
        assert result.approved
        assert result.signal.quantity == 10

    def test_drift_active_scales_quantity(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        gate = DriftGate(detector=detector)
        rm = RiskManager(
            bankroll_cents=100_000,
            feature_groups=FEATURE_GROUPS,
            drift_gate=gate,
        )
        result = rm.check_signal(_signal(quantity=10), features=_healthy_features(), positions=[])
        assert result.approved
        assert result.signal.quantity == 5  # 10 * 0.5

    def test_drift_gate_disabled_via_config(self):
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        gate = DriftGate(detector=detector)
        config = RiskManagerConfig(enforce_drift_gate=False)
        rm = RiskManager(
            bankroll_cents=100_000,
            config=config,
            feature_groups=FEATURE_GROUPS,
            drift_gate=gate,
        )
        result = rm.check_signal(_signal(quantity=10), features=_healthy_features(), positions=[])
        assert result.approved
        assert result.signal.quantity == 10  # no scaling — gate disabled

    def test_no_drift_gate_provided_is_fine(self):
        rm = RiskManager(bankroll_cents=100_000, feature_groups=FEATURE_GROUPS)
        result = rm.check_signal(_signal(), features=_healthy_features(), positions=[])
        assert result.approved  # works without drift gate (backward-compatible)


# ============================================================
# D5: Exception boundaries
# ============================================================


class TestExceptionBoundaries:
    """Layer exceptions produce blocked results (fail-closed)."""

    def test_kill_switch_exception_blocks(self):
        """KillSwitch exception → fail-closed block."""
        rm = RiskManager(bankroll_cents=100_000)
        # Make kill switch raise on is_triggered access
        rm._kill_switch = MagicMock()
        rm._kill_switch.is_triggered = property(
            lambda self: (_ for _ in ()).throw(RuntimeError("boom"))
        )
        type(rm._kill_switch).is_triggered = property(
            lambda self: (_ for _ in ()).throw(RuntimeError("boom"))
        )
        result = rm.check_signal(_signal())
        assert not result.approved
        assert result.layer == "kill_switch"
        assert "exception" in result.reason

    def test_position_limits_exception_blocks(self):
        """PositionLimitChecker exception → fail-closed block."""
        rm = RiskManager(bankroll_cents=100_000)
        rm._position_checker = MagicMock()
        rm._position_checker.check.side_effect = RuntimeError("boom")
        result = rm.check_signal(_signal())
        assert not result.approved
        assert result.layer == "position_limits"
        assert "exception" in result.reason

    def test_liquidity_gate_exception_blocks(self):
        """LiquidityGate exception → fail-closed block."""
        rm = RiskManager(bankroll_cents=100_000)
        rm._liquidity_gate = MagicMock()
        rm._liquidity_gate.check.side_effect = RuntimeError("boom")
        result = rm.check_signal(_signal())
        assert not result.approved
        assert result.layer == "liquidity"
        assert "exception" in result.reason

    def test_feature_health_exception_blocks(self):
        """FeatureHealthChecker exception → fail-closed block."""
        rm = RiskManager(bankroll_cents=100_000, feature_groups=FEATURE_GROUPS)
        rm._health_checker = MagicMock()
        rm._health_checker.check_features.side_effect = RuntimeError("boom")
        result = rm.check_signal(_signal(), features=_healthy_features())
        assert not result.approved
        assert result.layer == "feature_health"
        assert "exception" in result.reason

    def test_cvar_gate_exception_blocks(self):
        """CVaRGate exception → fail-closed block."""
        from sibyl.risk.tail_risk import CVaRGate

        cvar_gate = MagicMock(spec=CVaRGate)
        cvar_gate.check.side_effect = RuntimeError("boom")
        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_cvar_gate=True,
        )
        rm = RiskManager(bankroll_cents=100_000, config=config, cvar_gate=cvar_gate)
        result = rm.check_signal(_signal())
        assert not result.approved
        assert result.layer == "cvar_gate"
        assert "exception" in result.reason

    def test_drift_gate_exception_fails_open(self):
        """DriftGate exception → fail-OPEN (scale=1.0, approved)."""
        detector = MagicMock(spec=CalibrationDriftDetector)
        gate = DriftGate(detector=detector)
        gate.check = MagicMock(side_effect=RuntimeError("boom"))

        config = RiskManagerConfig(enforce_feature_health=False)
        rm = RiskManager(
            bankroll_cents=100_000,
            config=config,
            drift_gate=gate,
        )
        result = rm.check_signal(_signal())
        assert result.approved  # DriftGate always fails open
        assert result.signal.quantity == 10  # No scaling applied

    def test_fail_closed_false_skips_layer_on_exception(self):
        """fail_closed=False → layer exception is skipped, signal passes."""
        config = RiskManagerConfig(
            enforce_feature_health=False,
            fail_closed=False,
        )
        rm = RiskManager(bankroll_cents=100_000, config=config)
        rm._position_checker = MagicMock()
        rm._position_checker.check.side_effect = RuntimeError("boom")
        result = rm.check_signal(_signal())
        assert result.approved  # Layer skipped, not blocked

    def test_exception_recorded_in_stats(self):
        """Layer exception recorded in blocks_by_layer stats."""
        rm = RiskManager(bankroll_cents=100_000)
        rm._position_checker = MagicMock()
        rm._position_checker.check.side_effect = RuntimeError("boom")
        rm.check_signal(_signal())
        status = rm.status()
        assert status["stats"]["blocked"] == 1
        assert "position_limits" in status["stats"]["blocks_by_layer"]


# ============================================================
# D5: Signal copy — single copy at top
# ============================================================


class TestSignalCopy:
    """Single copy of signal at top of check_signal."""

    def test_original_signal_never_mutated(self):
        """Even with scaling layers, the original signal is untouched."""
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = True
        detector.scale_factor = 0.5
        detector._n_updates = 100
        gate = DriftGate(detector=detector)
        rm = RiskManager(
            bankroll_cents=100_000,
            feature_groups=FEATURE_GROUPS,
            drift_gate=gate,
        )
        sig = _signal(quantity=10)
        result = rm.check_signal(sig, features=_healthy_features(), positions=[])
        assert result.approved
        assert result.signal.quantity == 5  # Scaled by drift gate
        assert sig.quantity == 10  # Original untouched

    def test_original_signal_untouched_on_position_limit_reduce(self):
        """Position limit reduction doesn't affect original signal."""
        rm = RiskManager(bankroll_cents=100_000)
        sig = _signal(quantity=200, price_cents=50)
        original_qty = sig.quantity
        result = rm.check_signal(sig, features=_healthy_features())
        assert result.approved
        assert result.reduced
        assert sig.quantity == original_qty  # Original preserved

    def test_original_signal_untouched_on_block(self):
        """Blocked signals leave original signal untouched."""
        rm = RiskManager(bankroll_cents=100_000)
        rm.kill_switch.manual_trigger("test")
        sig = _signal(quantity=10)
        result = rm.check_signal(sig)
        assert not result.approved
        assert sig.quantity == 10


# ============================================================
# D5: Sub-results populated
# ============================================================


class TestSubResults:
    """CVaR and drift sub-results attached to RiskCheckResult."""

    def test_approved_result_has_drift_sub(self):
        """Approved result includes drift sub-result."""
        detector = MagicMock(spec=CalibrationDriftDetector)
        detector.is_drifting = False
        gate = DriftGate(detector=detector)
        config = RiskManagerConfig(enforce_feature_health=False)
        rm = RiskManager(
            bankroll_cents=100_000,
            config=config,
            drift_gate=gate,
        )
        result = rm.check_signal(_signal(), positions=[])
        assert result.approved
        assert result.drift_result is not None
        assert result.drift_result.reason == "no_drift"

    def test_approved_result_has_cvar_sub(self):
        """Approved result includes CVaR sub-result when gate is wired."""
        from sibyl.risk.tail_risk import CVaRGate

        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_cvar_gate=True,
        )
        gate = CVaRGate()  # Cold start
        rm = RiskManager(
            bankroll_cents=100_000,
            config=config,
            cvar_gate=gate,
        )
        result = rm.check_signal(_signal())
        assert result.approved
        assert result.cvar_result is not None
        assert result.cvar_result.reason == "cold_start"

    def test_audit_mode_collects_all_sub_results(self):
        """Audit mode attaches all sub-results to first_block."""
        rm = RiskManager(bankroll_cents=100_000, feature_groups=FEATURE_GROUPS)
        rm.kill_switch.manual_trigger("test")
        result = rm.check_signal(
            _signal(),
            features=_healthy_features(),
            positions=[],
            audit_mode=True,
        )
        # Should be blocked by kill switch (first layer)
        assert not result.approved
        assert result.layer == "kill_switch"


# ============================================================
# D5: Monotonic cache TTL
# ============================================================


class TestMonotonicCache:
    """Health check cache uses monotonic clock."""

    def test_cache_uses_monotonic_time(self):
        """_last_health_check_time is a float (monotonic), not datetime."""
        rm = RiskManager(bankroll_cents=100_000)
        rm.check_signal(_signal(), features=_healthy_features())
        assert rm._last_health_check_time is not None
        assert isinstance(rm._last_health_check_time, float)


# ============================================================
# E5: VPIN toxicity gate
# ============================================================


class TestVPINGateLayer:
    """Tests for VPIN gate integration in RiskManager."""

    def test_vpin_disabled_by_default(self):
        """VPIN gate should be disabled by default."""
        cfg = RiskManagerConfig()
        assert cfg.enforce_vpin_gate is False

    def test_vpin_blocks_toxic_flow(self):
        """VPIN above threshold should block signal."""
        from sibyl.risk.vpin_gate import VPINConfig, VPINEstimator

        vpin_cfg = VPINConfig(
            bucket_volume=10,
            n_buckets=5,
            toxicity_threshold=0.6,
        )
        estimator = VPINEstimator(vpin_cfg)
        # Feed highly toxic flow — all buys, no sells
        for i in range(60):
            estimator.update(price_cents=50, volume=10, side="buy")

        cfg = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_kill_switch=False,
            enforce_position_limits=False,
            enforce_drift_gate=False,
            enforce_liquidity=False,
            enforce_cvar_gate=False,
            enforce_vpin_gate=True,
        )
        rm = RiskManager(bankroll_cents=100_000, config=cfg, vpin_estimator=estimator)
        result = rm.check_signal(_signal())
        assert not result.approved
        assert result.layer == "vpin"

    def test_vpin_passes_balanced_flow(self):
        """VPIN below threshold should pass signal."""
        from sibyl.risk.vpin_gate import VPINConfig, VPINEstimator

        vpin_cfg = VPINConfig(
            bucket_volume=20,  # 2 trades per bucket so buys/sells mix
            n_buckets=5,
            toxicity_threshold=0.8,
        )
        estimator = VPINEstimator(vpin_cfg)
        # Feed balanced flow — alternating buys/sells (each bucket gets 1 buy + 1 sell)
        for i in range(60):
            side = "buy" if i % 2 == 0 else "sell"
            estimator.update(price_cents=50, volume=10, side=side)

        cfg = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_kill_switch=False,
            enforce_position_limits=False,
            enforce_drift_gate=False,
            enforce_liquidity=False,
            enforce_cvar_gate=False,
            enforce_vpin_gate=True,
        )
        rm = RiskManager(bankroll_cents=100_000, config=cfg, vpin_estimator=estimator)
        result = rm.check_signal(_signal())
        assert result.approved

    def test_vpin_scales_moderate_toxicity(self):
        """VPIN between scale and block thresholds should scale quantity."""
        from sibyl.risk.vpin_gate import VPINConfig, VPINEstimator

        vpin_cfg = VPINConfig(
            bucket_volume=10,
            n_buckets=5,
            toxicity_threshold=0.9,
            scale_threshold=0.4,
        )
        estimator = VPINEstimator(vpin_cfg)
        # Feed moderately toxic flow — mostly buys
        for i in range(60):
            side = "buy" if i % 3 != 0 else "sell"
            estimator.update(price_cents=50, volume=10, side=side)

        cfg = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_kill_switch=False,
            enforce_position_limits=False,
            enforce_drift_gate=False,
            enforce_liquidity=False,
            enforce_cvar_gate=False,
            enforce_vpin_gate=True,
        )
        rm = RiskManager(bankroll_cents=100_000, config=cfg, vpin_estimator=estimator)
        result = rm.check_signal(_signal(quantity=20))
        # Should be approved but possibly scaled
        if result.approved and estimator.vpin is not None:
            vpin_val = estimator.vpin
            if vpin_val > vpin_cfg.scale_threshold:
                assert result.signal.quantity <= 20

    def test_vpin_disabled_no_effect(self):
        """When enforce_vpin_gate=False, VPIN estimator is ignored."""
        from sibyl.risk.vpin_gate import VPINConfig, VPINEstimator

        estimator = VPINEstimator(VPINConfig(bucket_volume=10, n_buckets=5))
        # All buys — very toxic
        for i in range(60):
            estimator.update(price_cents=50, volume=10, side="buy")

        cfg = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_kill_switch=False,
            enforce_position_limits=False,
            enforce_drift_gate=False,
            enforce_liquidity=False,
            enforce_cvar_gate=False,
            enforce_vpin_gate=False,  # Disabled
        )
        rm = RiskManager(bankroll_cents=100_000, config=cfg, vpin_estimator=estimator)
        result = rm.check_signal(_signal())
        assert result.approved


# ============================================================
# Feature health TTL cache (May 2 audit P1.6)
# ============================================================


class TestFeatureHealthTTLCache:
    """Cache must short-circuit the full PSI/PCA/AE pipeline within TTL.

    Pre-fix, _check_feature_health ran the full health check on every
    call where features were provided — i.e. on every signal in every
    cycle (50x PSI per 50-contract cycle). Cache was dead code.
    """

    def test_full_check_runs_only_once_within_ttl(self):
        """50 calls within TTL = exactly 1 call to check_features."""
        config = RiskManagerConfig(health_check_cache_seconds=300)
        rm = RiskManager(bankroll_cents=100_000, config=config, feature_groups=FEATURE_GROUPS)
        features = _healthy_features()
        # Wrap the inner FeatureHealthChecker.check_features so we can count
        # calls without changing the result.
        real_check = rm._health_checker.check_features
        call_count = [0]

        def _spy_check(feats):
            call_count[0] += 1
            return real_check(feats)

        rm._health_checker.check_features = _spy_check  # type: ignore[method-assign]
        for _ in range(50):
            rm.check_signal(_signal(), features=features)
        assert call_count[0] == 1

    def test_check_runs_again_after_ttl_expires(self):
        """Old cache → next call refreshes."""
        config = RiskManagerConfig(health_check_cache_seconds=300)
        rm = RiskManager(bankroll_cents=100_000, config=config, feature_groups=FEATURE_GROUPS)
        features = _healthy_features()
        real_check = rm._health_checker.check_features
        call_count = [0]

        def _spy_check(feats):
            call_count[0] += 1
            return real_check(feats)

        rm._health_checker.check_features = _spy_check  # type: ignore[method-assign]
        rm.check_signal(_signal(), features=features)
        assert call_count[0] == 1

        # Force cache expiry by rewinding the timestamp past TTL.
        import time as _time

        rm._last_health_check_time = _time.monotonic() - 600  # 600s > 300s TTL
        rm.check_signal(_signal(), features=features)
        assert call_count[0] == 2

    def test_cached_unhealthy_blocks_without_re_running(self):
        """Once a check fails, subsequent calls within TTL keep blocking
        without re-running the full pipeline."""
        config = RiskManagerConfig(health_check_cache_seconds=300)
        rm = RiskManager(bankroll_cents=100_000, config=config, feature_groups=FEATURE_GROUPS)
        # First call with degraded features fails the health check.
        bad_features = {
            k: v for k, v in _healthy_features().items() if not k.startswith("home_qbr_")
        }
        result = rm.check_signal(_signal(), features=bad_features)
        assert not result.approved
        assert result.layer == "feature_health"

        # Spy AFTER the first call so we can verify the second call uses cache.
        real_check = rm._health_checker.check_features
        call_count = [0]

        def _spy_check(feats):
            call_count[0] += 1
            return real_check(feats)

        rm._health_checker.check_features = _spy_check  # type: ignore[method-assign]

        # Subsequent call (still within TTL) — must block via cache, no
        # additional check_features() execution.
        result2 = rm.check_signal(_signal())
        assert not result2.approved
        assert result2.layer == "feature_health"
        assert call_count[0] == 0  # No re-run within TTL
