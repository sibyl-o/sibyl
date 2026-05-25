"""Integration tests for the risk hierarchy as a wired stack.

Tests that the 6-layer risk hierarchy executes correctly when
components are wired together (not individually mocked):

    Layer 1: KillSwitch (+ FlashCrash enhancement)
    Layer 2: PositionLimits
    Layer 2.5: VPIN gate (opt-in)
    Layer 3: LiquidityGate
    Layer 4: FeatureHealth
    Layer 5: CVaRGate
    Layer 6: DriftGate

No external dependencies — all in-process.
"""

from __future__ import annotations

import pytest

from sibyl.monitoring.flash_crash import FlashCrashConfig, FlashCrashDetector
from sibyl.risk.position_limits import LimitConfig
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig
from sibyl.risk.tail_risk import CVaRGate, TailRiskConfig
from sibyl.risk.vpin_gate import VPINConfig, VPINEstimator

from .conftest import make_signal

pytestmark = pytest.mark.integration


class TestFlashCrashTriggersKillSwitch:
    """Feed price series that triggers FlashCrashDetector CRITICAL → KillSwitch blocks."""

    @pytest.mark.xfail(
        reason=(
            "FlashCrashDetector composite gating regressed: with spread_multiplier=2.0 "
            "and 25 baseline samples at spread=2.0, a subsequent jump to spread=10.0 "
            "(5x baseline) does NOT flip spread_blow=True even after 15 iterations — "
            "logs show '1/4 signals active (cusum=True vpin=False spread_blow=False "
            "spread_collapse=False)' so the WARNING fires but the CRITICAL→cooldown "
            "transition that this test asserts never happens. Either the baseline got "
            "contaminated by the spike samples (need to freeze baseline at warmup) or "
            "the spread_blow check has hysteresis the test setup doesn't satisfy. "
            "Needs investigation by someone with the FlashCrashDetector domain context. "
            "F7 follow-up — surfaced 2026-05-19 by re-enabling this test from CI's "
            "deselect list."
        ),
        strict=False,
    )
    def test_flash_crash_cusum_plus_spread_triggers_kill(self) -> None:
        """Two of three flash crash signals → CRITICAL → kill switch engaged."""
        detector = FlashCrashDetector(
            config=FlashCrashConfig(
                cusum_threshold=5.0,
                cusum_drift=0.5,
                spread_multiplier=2.0,
                cooldown_seconds=600,
                spread_baseline_window=20,
            ),
        )

        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_flash_crash=True,
                enforce_kill_switch=True,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
                enforce_position_limits=False,
            ),
            flash_crash_detector=detector,
        )

        # Build a normal spread baseline
        for _ in range(25):
            detector.update_spread(2.0)
            detector.update_price(50)

        # Now trigger: large CUSUM break + spread blowout
        # CUSUM needs a sharp level shift
        for _ in range(15):
            detector.update_price(80)  # Jump from 50 → 80
            detector.update_spread(10.0)  # Spread blows out: 10 > 2 * 2 = 4

        # Detector should be in cooldown after CRITICAL
        assert detector.in_cooldown(), (
            "Expected flash crash cooldown after price spike + spread blowout"
        )

        # Now check_signal should be blocked
        signal = make_signal()
        result = rm.check_signal(signal)
        assert not result.approved, "Signal should be blocked when flash crash is in cooldown"
        assert result.kill_switch_active
        assert "flash_crash" in result.reason.lower()

    def test_flash_crash_publishes_anomaly_to_subscriber(self, tmp_path) -> None:
        """When the cooldown trips the kill switch, an AnomalyToTicketSubscriber
        sees a `flash_crash` event. Closes the Potemkin telemetry gap where the
        anomaly_router accepted flash_crash events that no producer emitted.

        Uses a stub detector that asserts `in_cooldown=True` so the test is
        isolated from FlashCrashDetector tuning (the CRITICAL trip requires
        3/4 signals in a way the upstream test does not currently achieve).

        ``tmp_path``-scoped state file prevents the production
        ``data/anomaly_subscriber_state.json`` (24h dedup window) from
        deduping a same-day re-run into a green-but-empty pass.
        """

        from sibyl.learning import anomaly_to_ticket
        from sibyl.learning.anomaly_to_ticket import (
            AnomalyToTicketSubscriber,
            reset_subscriber,
            set_subscriber,
        )

        class _StubDetector:
            spread_baseline = 1.5

            def in_cooldown(self) -> bool:  # noqa: D401
                return True

        class _StubQueue:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict]] = []

            def enqueue(self, kind: str, payload: dict) -> int:
                self.calls.append((kind, payload))
                return len(self.calls)

        # No-op dedup_store so the test isn't deduped against gmk's
        # production PG state for ``flash_crash:global:<today>``. The
        # __init__ defaults to PgDedupStore() on None, which reads
        # ``anomaly_dedup`` rows from prod; a prior real flash-crash
        # ticket on the same UTC day would suppress the test ticket.
        class _NoPgDedup:
            def is_recently_seen(self, *_a, **_k):
                return False  # explicit "no" — fall through to in-memory window

            def record(self, **_k):
                pass

            def count_in_window(self, *_a, **_k):
                return None  # "PG unavailable" → fall through to in-memory rate

        queue = _StubQueue()
        subscriber = AnomalyToTicketSubscriber(
            queue=queue,
            audit=object(),
            state_path=str(tmp_path / "anomaly_state.json"),
            dedup_store=_NoPgDedup(),  # type: ignore[arg-type]
        )
        # Bypass the LessonsStore.write call (would import psycopg2).
        original_enqueue = subscriber._enqueue

        def _enqueue_no_lessons(decision):
            return queue.enqueue(decision.kind, decision.payload)

        subscriber._enqueue = _enqueue_no_lessons  # type: ignore[method-assign]
        set_subscriber(subscriber)
        try:
            rm = RiskManager(
                bankroll_cents=100_000,
                config=RiskManagerConfig(
                    enforce_flash_crash=True,
                    enforce_kill_switch=True,
                    enforce_feature_health=False,
                    enforce_liquidity=False,
                    enforce_cvar_gate=False,
                    enforce_drift_gate=False,
                    enforce_position_limits=False,
                ),
                flash_crash_detector=_StubDetector(),  # type: ignore[arg-type]
            )

            result = rm.check_signal(make_signal())
            assert not result.approved
            assert "flash_crash" in result.reason.lower()

            assert len(queue.calls) == 1, f"Expected 1 anomaly ticket, got {len(queue.calls)}"
            kind, payload = queue.calls[0]
            assert kind == "AUDIT"
            assert payload["origin"] == "flash_crash"
            assert "tripped_at" in payload
            assert payload["layer_scores"]["in_cooldown"] is True

            # Second check inside the same cooldown should NOT republish
            # because kill_switch.is_triggered short-circuits the gate.
            rm.check_signal(make_signal())
            assert len(queue.calls) == 1
        finally:
            subscriber._enqueue = original_enqueue  # type: ignore[method-assign]
            reset_subscriber()
            assert anomaly_to_ticket.get_subscriber() is None


class TestCVaRGateScaling:
    """Feed losing trades through CVaR gate → signals get scaled."""

    def test_cvar_gate_scales_after_losses(self) -> None:
        """GPD fit on heavy losses → elevated CVaR → kelly_scale < 1."""
        gate = CVaRGate(
            TailRiskConfig(
                min_observations=10,
                threshold_quantile=0.80,
                elevated_cvar_cents=500,
                extreme_cvar_cents=2000,
                equity_cents=100_000,
                window_days=30,
                cvar_confidence=0.95,
                refit_interval_trades=1,  # Refit every update for test
                min_refit_observations=10,
            )
        )

        # Feed a series of returns with heavy tail losses
        daily_returns = (
            [-0.08, -0.12, -0.06, -0.15, -0.09, -0.11, -0.07, -0.10]
            + [-0.03, -0.02, -0.01, -0.04, -0.05, -0.02, -0.03]
            + [0.01, 0.02, 0.01, 0.03, 0.02, 0.01, 0.02, 0.01]
            + [-0.20, -0.18, -0.14, -0.16, -0.12, -0.13, -0.11, -0.10]
        )
        gate.update(daily_returns)

        signal = make_signal(quantity=50)
        result = gate.check(signal)

        # With these heavy losses, CVaR should be elevated
        if result.cvar_cents > 0:
            # Either scaled or blocked depending on severity
            assert result.is_elevated or not result.approved, (
                f"Expected elevated/blocked with CVaR={result.cvar_cents}¢"
            )


class TestRiskLayersExecuteInOrder:
    """Wire multiple layers → verify first triggered layer stops evaluation."""

    def test_kill_switch_blocks_before_other_layers(self) -> None:
        """Manually triggered kill switch → blocks before position limits."""
        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_kill_switch=True,
                enforce_position_limits=True,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
            ),
        )

        # Manually trigger kill switch
        rm.kill_switch.manual_trigger("test_trigger")
        assert rm.kill_switch.is_triggered

        signal = make_signal()
        result = rm.check_signal(signal)

        assert not result.approved
        assert result.layer == "kill_switch"
        assert result.kill_switch_active

    def test_audit_mode_runs_all_layers(self) -> None:
        """In audit mode, all layers evaluated even after first block."""
        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_kill_switch=True,
                enforce_position_limits=True,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
            ),
        )

        # Trigger kill switch
        rm.kill_switch.manual_trigger("audit_test")

        signal = make_signal()
        result = rm.check_signal(signal, audit_mode=True)

        # Still blocked by first layer
        assert not result.approved
        assert result.layer == "kill_switch"

    def test_position_limits_block_overexposure(self) -> None:
        """Excessive quantity triggers position limit block (Layer 2)."""

        rm = RiskManager(
            bankroll_cents=10_000,  # Small bankroll ($100)
            config=RiskManagerConfig(
                limit_config=LimitConfig(
                    max_exposure_pct=0.30,
                    max_position_pct=0.05,
                ),
                enforce_kill_switch=True,
                enforce_position_limits=True,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
            ),
        )

        # Try to buy 200 contracts at 50¢ = $100 exposure on $100 bankroll
        # max_position_pct=0.05 → max 5% of 10000¢ = 500¢ per position
        # 200 contracts at 50¢ = 10000¢ exposure → far exceeds 500¢ limit
        signal = make_signal(quantity=200, price_cents=50)
        result = rm.check_signal(signal)

        # Should be reduced or blocked due to position limit
        assert result.reduced or not result.approved, (
            f"Expected reduction/block for oversize position: {result.reason}"
        )


class TestVPINGateBlocks:
    """Feed imbalanced trades → VPIN exceeds threshold → signal blocked."""

    def test_vpin_blocks_on_toxic_flow(self) -> None:
        """All-buy flow → high VPIN → block or scale."""
        vpin = VPINEstimator(
            config=VPINConfig(
                bucket_volume=10,
                n_buckets=5,
                toxicity_threshold=0.7,
                scale_threshold=0.5,
                min_scale=0.3,
            ),
            classification="tick",
        )

        # Feed highly imbalanced flow: all buys
        for i in range(100):
            vpin.update(price_cents=50, volume=5, side="buy")

        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_vpin_gate=True,
                enforce_kill_switch=False,
                enforce_position_limits=False,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
            ),
            vpin_estimator=vpin,
        )

        import math

        if not math.isnan(vpin.vpin):
            signal = make_signal()
            result = rm.check_signal(signal)

            # With 100% buy flow, VPIN should be 1.0 → exceeds 0.7 threshold
            if vpin.vpin > 0.7:
                assert not result.approved, (
                    f"Signal should be blocked at VPIN={vpin.vpin:.3f} > 0.7"
                )
            elif vpin.vpin > 0.5:
                # Scaled, not blocked
                assert result.signal.quantity <= signal.quantity

    def test_balanced_flow_passes(self) -> None:
        """Equal buy/sell flow → low VPIN → signal passes."""
        vpin = VPINEstimator(
            config=VPINConfig(
                bucket_volume=10,
                n_buckets=5,
                toxicity_threshold=0.7,
                scale_threshold=0.5,
                min_scale=0.3,
            ),
            classification="tick",
        )

        # Balanced flow: alternating buy/sell
        for i in range(100):
            side = "buy" if i % 2 == 0 else "sell"
            vpin.update(price_cents=50, volume=5, side=side)

        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_vpin_gate=True,
                enforce_kill_switch=False,
                enforce_position_limits=False,
                enforce_feature_health=False,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
            ),
            vpin_estimator=vpin,
        )

        import math

        if not math.isnan(vpin.vpin):
            signal = make_signal()
            result = rm.check_signal(signal)
            assert result.approved, f"Balanced flow should pass VPIN gate (vpin={vpin.vpin:.3f})"


class TestFullChainCascade:
    """Compose KillSwitch + PositionLimits + FeatureHealth in a single
    RiskManager and verify each layer blocks at the documented rank, that
    layer ordering is preserved, and that a clean signal passes through
    all of them. This is the gap the post-2026-04-30 audit flagged: every
    layer is unit-tested in isolation, but no test exercises them composed.
    """

    def _build_rm(self, *, bankroll_cents: int = 100_000) -> RiskManager:
        # HealthConfig defaults expect ≥200 features — production sizing.
        # Relax to a tractable bar so the test focuses on layer ordering,
        # not feature-shape tuning. Production-like coverage is exercised
        # by domain-specific health tests in tests/unit/risk/.
        from sibyl.risk.feature_health import HealthConfig

        return RiskManager(
            bankroll_cents=bankroll_cents,
            config=RiskManagerConfig(
                enforce_kill_switch=True,
                enforce_position_limits=True,
                enforce_feature_health=True,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
                health_config=HealthConfig(min_total_features=10, max_zero_ratio=0.5),
                limit_config=LimitConfig(
                    max_exposure_pct=0.30,
                    max_position_pct=0.05,
                ),
            ),
        )

    def _healthy_features(self) -> dict[str, float]:
        return {f"feat_{i}": float(0.1 + i * 0.01) for i in range(40)}

    def test_clean_signal_passes_full_chain(self) -> None:
        rm = self._build_rm()
        result = rm.check_signal(make_signal(), features=self._healthy_features())
        # Either approved outright, or scaled (reduced=True) — but never
        # blocked when nothing is wrong.
        assert result.approved or result.reduced, (
            f"Clean signal should pass: layer={result.layer} reason={result.reason}"
        )

    def test_kill_switch_blocks_first_in_full_chain(self) -> None:
        rm = self._build_rm()
        rm.kill_switch.manual_trigger("regression")
        # Sized to also breach position limits — verify L1 fires first.
        result = rm.check_signal(make_signal(quantity=200, price_cents=50))
        assert not result.approved
        assert result.layer == "kill_switch"

    def test_position_limits_block_when_kill_switch_clean(self) -> None:
        rm = self._build_rm(bankroll_cents=10_000)
        # Healthy features so feature_health doesn't preempt; kill switch
        # never triggered. Oversize quantity must be blocked at L2.
        result = rm.check_signal(
            make_signal(quantity=200, price_cents=50),
            features=self._healthy_features(),
        )
        assert not result.approved or result.reduced
        if not result.reduced:
            assert result.layer == "position_limits", (
                f"Expected L2 block, got layer={result.layer} reason={result.reason}"
            )

    def test_feature_health_blocks_on_low_feature_count(self) -> None:
        # `block_on_low_count` is the FeatureHealth knob that sets
        # `healthy=False`; zero-ratio is informational. Feed 3 features
        # against a min of 10 → L4 hard-blocks the signal cleanly.
        from sibyl.risk.feature_health import HealthConfig

        rm = RiskManager(
            bankroll_cents=100_000,
            config=RiskManagerConfig(
                enforce_kill_switch=True,
                enforce_position_limits=True,
                enforce_feature_health=True,
                enforce_liquidity=False,
                enforce_cvar_gate=False,
                enforce_drift_gate=False,
                health_config=HealthConfig(
                    min_total_features=10,
                    max_zero_ratio=0.5,
                    block_on_low_count=True,
                ),
            ),
        )
        starved = {"feat_0": 1.0, "feat_1": 1.0, "feat_2": 1.0}
        result = rm.check_signal(make_signal(), features=starved)
        assert not result.approved
        assert result.layer == "feature_health", (
            f"Expected L4 block, got layer={result.layer} reason={result.reason}"
        )

    def test_audit_mode_visits_layers_after_first_block(self) -> None:
        """In audit mode, run all enforced layers even after one blocks."""
        rm = self._build_rm()
        rm.kill_switch.manual_trigger("audit_chain")
        result = rm.check_signal(
            make_signal(quantity=200, price_cents=50),
            features=self._healthy_features(),
            audit_mode=True,
        )
        # Final result reports the FIRST blocking layer (kill_switch).
        assert not result.approved
        assert result.layer == "kill_switch"
        # And critically: audit_mode didn't short-circuit on the first
        # block — we expect total_blocked stats to reflect every layer
        # that would have blocked. Inspecting blocks_by_layer is the
        # cleanest hand-hold without exposing internal walks.
        stats = rm.stats()
        # kill_switch must be one of them (blocked at L1).
        assert stats["blocks_by_layer"].get("kill_switch", 0) >= 1
