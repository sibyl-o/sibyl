"""Tests for OnlineFeatureSelector — ADWIN-based per-feature importance drift detection."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from sibyl.learning.online_feature_selection import (
    OnlineFeatureSelector,
    OnlineFeatureSelectorConfig,
)
from sibyl.learning.settlement_bus import SettlementEvent

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _event(
    contract_id: str = "TEST-01",
    predicted_prob: float = 0.65,
    outcome: bool = True,
) -> SettlementEvent:
    return SettlementEvent(
        contract_id=contract_id,
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=500,
        side="YES",
        domain="crypto",
        settled_at=datetime.now(UTC),
    )


def _make_shap(n_features: int, values: list[float] | None = None) -> np.ndarray:
    """Create a 1-D SHAP array."""
    if values is not None:
        return np.array(values, dtype=float)
    return np.random.default_rng(42).uniform(0.01, 0.1, size=n_features)


def _feature_names(n: int) -> list[str]:
    return [f"feat_{i}" for i in range(n)]


# ===========================================================================
# Config validation
# ===========================================================================


class TestOnlineFeatureSelectorConfig:
    def test_default_config(self):
        cfg = OnlineFeatureSelectorConfig()
        assert cfg.delta == 0.002
        assert cfg.shap_window == 50
        assert cfg.min_importance_threshold == 0.001
        assert cfg.retirement_cooldown_settlements == 20

    def test_custom_config(self):
        cfg = OnlineFeatureSelectorConfig(
            delta=0.01,
            shap_window=100,
            min_importance_threshold=0.005,
            retirement_cooldown_settlements=10,
        )
        assert cfg.delta == 0.01
        assert cfg.shap_window == 100

    def test_invalid_delta_raises(self):
        with pytest.raises(ValueError, match="delta"):
            OnlineFeatureSelectorConfig(delta=0.0)

    def test_negative_delta_raises(self):
        with pytest.raises(ValueError, match="delta"):
            OnlineFeatureSelectorConfig(delta=-0.1)

    def test_invalid_shap_window_raises(self):
        with pytest.raises(ValueError, match="shap_window"):
            OnlineFeatureSelectorConfig(shap_window=0)

    def test_negative_importance_threshold_raises(self):
        with pytest.raises(ValueError, match="min_importance_threshold"):
            OnlineFeatureSelectorConfig(min_importance_threshold=-1)

    def test_negative_cooldown_raises(self):
        with pytest.raises(ValueError, match="retirement_cooldown"):
            OnlineFeatureSelectorConfig(retirement_cooldown_settlements=-1)

    def test_zero_cooldown_is_valid(self):
        cfg = OnlineFeatureSelectorConfig(retirement_cooldown_settlements=0)
        assert cfg.retirement_cooldown_settlements == 0

    def test_zero_threshold_is_valid(self):
        cfg = OnlineFeatureSelectorConfig(min_importance_threshold=0.0)
        assert cfg.min_importance_threshold == 0.0


# ===========================================================================
# Initial state
# ===========================================================================


class TestInitialState:
    def test_no_retired_features(self):
        sel = OnlineFeatureSelector()
        assert sel.retired_features == frozenset()

    def test_feature_mask_is_none(self):
        sel = OnlineFeatureSelector()
        assert sel.feature_mask is None

    def test_settlement_count_zero(self):
        sel = OnlineFeatureSelector()
        assert sel.settlement_count == 0

    def test_n_features_zero(self):
        sel = OnlineFeatureSelector()
        assert sel.n_features == 0

    def test_n_retired_zero(self):
        sel = OnlineFeatureSelector()
        assert sel.n_retired == 0


# ===========================================================================
# SHAP value ingestion
# ===========================================================================


class TestUpdateShapValues:
    def test_1d_array(self):
        sel = OnlineFeatureSelector()
        names = _feature_names(3)
        shap = np.array([0.1, 0.2, 0.3])
        sel.update_shap_values(shap, names)
        assert sel.n_features == 3

    def test_2d_array(self):
        sel = OnlineFeatureSelector()
        names = _feature_names(3)
        shap = np.array([[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]])
        sel.update_shap_values(shap, names)
        assert sel.n_features == 3

    def test_shape_mismatch_raises(self):
        sel = OnlineFeatureSelector()
        shap = np.array([0.1, 0.2, 0.3])
        with pytest.raises(ValueError, match="columns"):
            sel.update_shap_values(shap, ["a", "b"])

    def test_3d_array_raises(self):
        sel = OnlineFeatureSelector()
        shap = np.ones((2, 3, 4))
        with pytest.raises(ValueError, match="1-D or 2-D"):
            sel.update_shap_values(shap, _feature_names(4))

    def test_tracks_mean_importance(self):
        sel = OnlineFeatureSelector()
        names = ["a", "b"]
        sel.update_shap_values(np.array([0.1, -0.2]), names)
        assert sel.mean_importance("a") == pytest.approx(0.1)
        assert sel.mean_importance("b") == pytest.approx(0.2)  # abs

    def test_unseen_feature_returns_none(self):
        sel = OnlineFeatureSelector()
        assert sel.mean_importance("nonexistent") is None

    def test_multiple_updates_accumulate(self):
        sel = OnlineFeatureSelector()
        names = ["x"]
        sel.update_shap_values(np.array([0.2]), names)
        sel.update_shap_values(np.array([0.4]), names)
        assert sel.mean_importance("x") == pytest.approx(0.3)

    def test_negative_shap_uses_abs(self):
        sel = OnlineFeatureSelector()
        sel.update_shap_values(np.array([-0.5]), ["f"])
        assert sel.mean_importance("f") == pytest.approx(0.5)

    def test_new_features_registered_incrementally(self):
        sel = OnlineFeatureSelector()
        sel.update_shap_values(np.array([0.1]), ["a"])
        assert sel.n_features == 1
        sel.update_shap_values(np.array([0.2, 0.3]), ["a", "b"])
        assert sel.n_features == 2


# ===========================================================================
# Settlement subscriber protocol
# ===========================================================================


class TestSettlementProtocol:
    def test_increments_counter(self):
        sel = OnlineFeatureSelector()
        sel.on_settlement(_event())
        assert sel.settlement_count == 1
        sel.on_settlement(_event())
        assert sel.settlement_count == 2

    def test_implements_subscriber_protocol(self):
        from sibyl.learning.settlement_bus import SettlementSubscriber

        sel = OnlineFeatureSelector()
        assert isinstance(sel, SettlementSubscriber)

    def test_bus_subscription(self):
        from sibyl.learning.settlement_bus import SettlementBus

        bus = SettlementBus()
        sel = OnlineFeatureSelector()
        bus.subscribe(sel)
        bus.publish(_event())
        assert sel.settlement_count == 1


# ===========================================================================
# Retirement logic
# ===========================================================================


class TestRetirement:
    def _retire_feature(
        self,
        importance: float = 0.0001,
        cooldown: int = 5,
        shap_window: int = 10,
    ) -> OnlineFeatureSelector:
        """Helper: create a selector with one feature that should get retired.

        Uses 30 high-importance observations (to establish ADWIN baseline)
        then 300 near-zero observations (enough for ADWIN to detect drift AND
        drag the running mean below the threshold).
        """
        cfg = OnlineFeatureSelectorConfig(
            delta=0.5,  # High sensitivity for testing
            shap_window=shap_window,
            min_importance_threshold=0.05,
            retirement_cooldown_settlements=cooldown,
        )
        sel = OnlineFeatureSelector(config=cfg)
        names = ["good_feat", "dying_feat"]

        # Feed initial high importance (to establish baseline for ADWIN)
        for _ in range(30):
            sel.update_shap_values(np.array([0.5, 0.5]), names)

        # Now feed very low importance for dying_feat (triggers ADWIN drift)
        # Need enough observations to (a) trigger ADWIN and (b) drag mean below threshold
        for _ in range(300):
            sel.update_shap_values(np.array([0.5, importance]), names)

        # Must have enough settlements to pass cooldown
        for _ in range(cooldown + 1):
            sel.on_settlement(_event())

        return sel

    def test_retires_low_importance_with_drift(self):
        sel = self._retire_feature()
        # dying_feat should be retired (drift + low importance + cooldown)
        assert "dying_feat" in sel.retired_features

    def test_does_not_retire_high_importance(self):
        sel = self._retire_feature()
        # good_feat stays (high importance)
        assert "good_feat" not in sel.retired_features

    def test_feature_mask_reflects_retirement(self):
        sel = self._retire_feature()
        mask = sel.feature_mask
        assert mask is not None
        assert mask[0] is np.True_  # good_feat kept
        assert mask[1] is np.False_  # dying_feat retired

    def test_no_mask_when_no_retirements(self):
        cfg = OnlineFeatureSelectorConfig(
            delta=0.5,
            shap_window=5,
            min_importance_threshold=0.001,
            retirement_cooldown_settlements=0,
        )
        sel = OnlineFeatureSelector(config=cfg)
        # All features have high importance
        for _ in range(50):
            sel.update_shap_values(np.array([0.5, 0.5]), ["a", "b"])
        sel.on_settlement(_event())
        assert sel.feature_mask is None

    def test_cooldown_prevents_premature_retirement(self):
        cfg = OnlineFeatureSelectorConfig(
            delta=0.5,
            shap_window=5,
            min_importance_threshold=0.05,
            retirement_cooldown_settlements=100,  # Very long cooldown
        )
        sel = OnlineFeatureSelector(config=cfg)
        names = ["feat"]

        # Establish baseline then drop (enough low to drag mean below threshold)
        for _ in range(30):
            sel.update_shap_values(np.array([0.5]), names)
        for _ in range(300):
            sel.update_shap_values(np.array([0.0001]), names)

        # Only a few settlements -- not enough to pass cooldown
        for _ in range(5):
            sel.on_settlement(_event())

        assert "feat" not in sel.retired_features

    def test_importance_recovery_clears_drift(self):
        cfg = OnlineFeatureSelectorConfig(
            delta=0.5,
            shap_window=5,
            min_importance_threshold=0.05,
            retirement_cooldown_settlements=50,  # Long enough to allow recovery
        )
        sel = OnlineFeatureSelector(config=cfg)
        names = ["feat"]

        # Establish baseline, drop (triggers drift), then recover heavily
        for _ in range(30):
            sel.update_shap_values(np.array([0.5]), names)
        for _ in range(50):
            sel.update_shap_values(np.array([0.0001]), names)
        # Recover importance with many high values (pulls mean back above threshold)
        for _ in range(500):
            sel.update_shap_values(np.array([0.5]), names)

        # Process settlements (long cooldown = retirement check runs)
        for _ in range(60):
            sel.on_settlement(_event())

        # Mean importance has recovered above threshold, so drift marker cleared
        assert "feat" not in sel.retired_features

    def test_retirement_is_permanent(self):
        sel = self._retire_feature()
        assert "dying_feat" in sel.retired_features

        # Even if we feed high importance back, it stays retired
        for _ in range(100):
            sel.update_shap_values(np.array([0.5, 0.5]), ["good_feat", "dying_feat"])
        for _ in range(100):
            sel.on_settlement(_event())

        assert "dying_feat" in sel.retired_features

    def test_retired_feature_skipped_in_updates(self):
        sel = self._retire_feature()
        assert "dying_feat" in sel.retired_features
        # The mean_importance should stop updating once retired
        before = sel.mean_importance("dying_feat")
        sel.update_shap_values(np.array([0.5, 99.0]), ["good_feat", "dying_feat"])
        after = sel.mean_importance("dying_feat")
        assert before == after  # No change because updates are skipped

    def test_zero_cooldown_retires_immediately(self):
        cfg = OnlineFeatureSelectorConfig(
            delta=0.5,
            shap_window=5,
            min_importance_threshold=0.05,
            retirement_cooldown_settlements=0,
        )
        sel = OnlineFeatureSelector(config=cfg)
        names = ["feat"]
        # Establish baseline then drop (enough low to drag mean below threshold)
        for _ in range(30):
            sel.update_shap_values(np.array([0.5]), names)
        for _ in range(300):
            sel.update_shap_values(np.array([0.0001]), names)
        # Single settlement triggers retirement (cooldown=0)
        sel.on_settlement(_event())
        assert "feat" in sel.retired_features


class TestAnomalyPublishOnRetirement:
    """When a feature retires, publish a drift_detected event via the
    AnomalyToTicketSubscriber singleton."""

    def _setup_capture_subscriber(self):
        from sibyl.learning.anomaly_to_ticket import (
            reset_subscriber,
            set_subscriber,
        )

        reset_subscriber()
        captured: list[tuple[str, dict]] = []

        class FakeSub:
            def handle(self, event_type, payload):
                captured.append((event_type, dict(payload)))
                return 1

        set_subscriber(FakeSub())  # type: ignore[arg-type]
        return captured, reset_subscriber

    def _force_retirement(self) -> OnlineFeatureSelector:
        cfg = OnlineFeatureSelectorConfig(
            delta=0.5,
            shap_window=10,
            min_importance_threshold=0.05,
            retirement_cooldown_settlements=0,  # retire on next settlement
        )
        sel = OnlineFeatureSelector(config=cfg)
        names = ["good_feat", "dying_feat"]
        for _ in range(30):
            sel.update_shap_values(np.array([0.5, 0.5]), names)
        for _ in range(300):
            sel.update_shap_values(np.array([0.5, 0.0001]), names)
        return sel

    def test_publishes_drift_event_on_retirement(self):
        captured, teardown = self._setup_capture_subscriber()
        try:
            sel = self._force_retirement()
            sel.on_settlement(_event())  # _event() has domain="crypto"
            assert "dying_feat" in sel.retired_features
            drift_publishes = [c for c in captured if c[0] == "drift_detected"]
            assert len(drift_publishes) == 1
            payload = drift_publishes[0][1]
            assert payload["domain"] == "crypto"
            assert payload["feature"] == "dying_feat"
            assert payload["origin"] == "online_feature_retirement"
            # ADR-021 P0-F: retirement is SHAP-importance-decay driven, not a
            # PSI computation, so the payload carries an honest None sentinel
            # instead of the old fabricated 0.31 that only existed to clear the
            # router's `psi > 0.3` gate. The REAL signal that fires the ticket is
            # drift_confirmed=True; mean_importance is the measured magnitude.
            assert payload["psi"] is None
            assert payload["psi"] != 0.31
            assert payload["drift_confirmed"] is True
            assert payload["severity"] == "unknown"
            assert payload["mean_importance"] is not None
        finally:
            teardown()

    def test_no_publish_without_subscriber(self):
        from sibyl.learning.anomaly_to_ticket import reset_subscriber

        reset_subscriber()
        sel = self._force_retirement()
        # No exception, no crash even though there's no subscriber
        sel.on_settlement(_event())
        assert "dying_feat" in sel.retired_features

    def test_no_publish_without_domain(self):
        captured, teardown = self._setup_capture_subscriber()
        try:
            sel = self._force_retirement()
            # SettlementEvent with empty domain — router would drop, so we skip
            evt = SettlementEvent(
                contract_id="TEST-01",
                predicted_prob=0.65,
                outcome=True,
                realized_pnl_cents=500,
                side="YES",
                domain="",  # forces no-publish path
                settled_at=datetime.now(UTC),
            )
            sel.on_settlement(evt)
            drift_publishes = [c for c in captured if c[0] == "drift_detected"]
            assert drift_publishes == []
        finally:
            teardown()


# ===========================================================================
# Feature mask
# ===========================================================================


class TestFeatureMask:
    def test_mask_shape_matches_features(self):
        sel = OnlineFeatureSelector()
        names = _feature_names(5)
        sel.update_shap_values(np.ones(5) * 0.1, names)
        # No retirements yet
        assert sel.feature_mask is None
        assert sel.n_features == 5

    def test_mask_dtype_is_bool(self):
        sel = OnlineFeatureSelector(
            OnlineFeatureSelectorConfig(
                delta=0.5,
                shap_window=5,
                min_importance_threshold=0.05,
                retirement_cooldown_settlements=0,
            )
        )
        names = ["a", "b"]
        for _ in range(30):
            sel.update_shap_values(np.array([0.5, 0.5]), names)
        for _ in range(300):
            sel.update_shap_values(np.array([0.5, 0.0001]), names)
        sel.on_settlement(_event())
        mask = sel.feature_mask
        assert mask is not None
        assert mask.dtype == np.bool_


# ===========================================================================
# Diagnostics
# ===========================================================================


class TestDiagnostics:
    def test_is_drift_candidate(self):
        cfg = OnlineFeatureSelectorConfig(
            delta=0.5,
            shap_window=5,
            min_importance_threshold=0.05,
            retirement_cooldown_settlements=1000,  # Won't retire
        )
        sel = OnlineFeatureSelector(config=cfg)
        names = ["feat"]
        # Enough high then low to trigger ADWIN drift
        for _ in range(30):
            sel.update_shap_values(np.array([0.5]), names)
        for _ in range(300):
            sel.update_shap_values(np.array([0.0001]), names)
        # Drift detected but not retired (huge cooldown)
        sel.on_settlement(_event())
        assert sel.is_drift_candidate("feat")

    def test_status_dict(self):
        sel = OnlineFeatureSelector()
        sel.update_shap_values(np.array([0.1, 0.2]), ["a", "b"])
        status = sel.status()
        assert status["n_features"] == 2
        assert status["n_retired"] == 0
        assert status["settlement_count"] == 0
        assert isinstance(status["drift_candidates"], list)
        assert isinstance(status["retired"], list)


# ===========================================================================
# Persistence
# ===========================================================================


class TestPersistence:
    def test_save_creates_file(self, tmp_path: Path):
        sel = OnlineFeatureSelector()
        sel.update_shap_values(np.array([0.1, 0.2]), ["a", "b"])
        sel.on_settlement(_event())
        path = tmp_path / "selector.json"
        sel.save(path)
        assert path.exists()

    def test_save_produces_valid_json(self, tmp_path: Path):
        sel = OnlineFeatureSelector()
        sel.update_shap_values(np.array([0.1]), ["a"])
        path = tmp_path / "selector.json"
        sel.save(path)
        data = json.loads(path.read_text())
        assert "config" in data
        assert "settlement_count" in data
        assert "retired" in data
        assert "all_features" in data

    def test_roundtrip_preserves_state(self, tmp_path: Path):
        sel = OnlineFeatureSelector(OnlineFeatureSelectorConfig(delta=0.01, shap_window=10))
        sel.update_shap_values(np.array([0.1, 0.2]), ["a", "b"])
        sel.on_settlement(_event())
        sel.on_settlement(_event())

        path = tmp_path / "sel.json"
        sel.save(path)
        loaded = OnlineFeatureSelector.load(path)

        assert loaded.settlement_count == 2
        assert loaded.n_features == 2
        assert loaded._config.delta == 0.01
        assert loaded._config.shap_window == 10
        assert loaded.mean_importance("a") == sel.mean_importance("a")
        assert loaded.mean_importance("b") == sel.mean_importance("b")

    def test_roundtrip_preserves_retired(self, tmp_path: Path):
        cfg = OnlineFeatureSelectorConfig(
            delta=0.5,
            shap_window=5,
            min_importance_threshold=0.05,
            retirement_cooldown_settlements=0,
        )
        sel = OnlineFeatureSelector(config=cfg)
        for _ in range(30):
            sel.update_shap_values(np.array([0.5, 0.5]), ["a", "b"])
        for _ in range(300):
            sel.update_shap_values(np.array([0.5, 0.0001]), ["a", "b"])
        sel.on_settlement(_event())

        path = tmp_path / "sel.json"
        sel.save(path)
        loaded = OnlineFeatureSelector.load(path)

        assert loaded.retired_features == sel.retired_features


# ===========================================================================
# Integration with FeatureHealthChecker
# ===========================================================================


class TestFeatureHealthIntegration:
    def test_health_result_has_retired_features_field(self):
        from sibyl.risk.feature_health import HealthCheckResult

        result = HealthCheckResult(
            healthy=True,
            total_features=10,
            nonzero_features=10,
        )
        assert result.retired_features == frozenset()

    def test_health_result_with_retired(self):
        from sibyl.risk.feature_health import HealthCheckResult

        result = HealthCheckResult(
            healthy=True,
            total_features=10,
            nonzero_features=10,
            retired_features=frozenset({"feat_a", "feat_b"}),
        )
        assert len(result.retired_features) == 2
        assert "feat_a" in result.retired_features

    def test_checker_includes_retired_in_result(self):
        from sibyl.risk.feature_health import FeatureHealthChecker, HealthConfig

        cfg = OnlineFeatureSelectorConfig(
            delta=0.5,
            shap_window=5,
            min_importance_threshold=0.05,
            retirement_cooldown_settlements=0,
        )
        sel = OnlineFeatureSelector(config=cfg)
        # Force retirement of a feature (enough low-importance to drag mean below threshold)
        for _ in range(30):
            sel.update_shap_values(np.array([0.5, 0.5]), ["good", "bad"])
        for _ in range(300):
            sel.update_shap_values(np.array([0.5, 0.0001]), ["good", "bad"])
        sel.on_settlement(_event())

        checker = FeatureHealthChecker(
            config=HealthConfig(
                min_total_features=0,
                block_on_low_count=False,
            ),
            online_selector=sel,
        )
        features = {f"f{i}": float(i) for i in range(10)}
        result = checker.check_features(features)

        assert result.retired_features == sel.retired_features
        assert len(result.retired_features) > 0

    def test_checker_without_selector_has_empty_retired(self):
        from sibyl.risk.feature_health import FeatureHealthChecker, HealthConfig

        checker = FeatureHealthChecker(
            config=HealthConfig(min_total_features=0, block_on_low_count=False),
        )
        features = {f"f{i}": float(i) for i in range(10)}
        result = checker.check_features(features)
        assert result.retired_features == frozenset()

    def test_retired_features_do_not_block_trades(self):
        """Verify retirement is informational only -- does NOT set healthy=False."""
        from sibyl.risk.feature_health import FeatureHealthChecker, HealthConfig

        cfg = OnlineFeatureSelectorConfig(
            delta=0.5,
            shap_window=5,
            min_importance_threshold=0.05,
            retirement_cooldown_settlements=0,
        )
        sel = OnlineFeatureSelector(config=cfg)
        for _ in range(30):
            sel.update_shap_values(np.array([0.5, 0.5]), ["good", "bad"])
        for _ in range(300):
            sel.update_shap_values(np.array([0.5, 0.0001]), ["good", "bad"])
        sel.on_settlement(_event())

        checker = FeatureHealthChecker(
            config=HealthConfig(
                min_total_features=0,
                block_on_low_count=False,
                block_on_critical=False,
            ),
            online_selector=sel,
        )
        features = {f"f{i}": float(i) for i in range(10)}
        result = checker.check_features(features)

        # Health should still be True even with retired features
        assert result.healthy is True
        assert len(result.retired_features) > 0

    def test_summary_includes_retired(self):
        from sibyl.risk.feature_health import HealthCheckResult

        result = HealthCheckResult(
            healthy=True,
            total_features=10,
            nonzero_features=10,
            retired_features=frozenset({"feat_a"}),
        )
        summary = result.summary()
        assert "Retired features" in summary
        assert "feat_a" in summary


# ===========================================================================
# Edge cases
# ===========================================================================


class TestEdgeCases:
    def test_empty_shap_array(self):
        sel = OnlineFeatureSelector()
        sel.update_shap_values(np.array([]).reshape(0, 0), [])
        assert sel.n_features == 0

    def test_single_feature(self):
        sel = OnlineFeatureSelector()
        sel.update_shap_values(np.array([0.1]), ["only"])
        assert sel.n_features == 1
        assert sel.mean_importance("only") == pytest.approx(0.1)

    def test_many_settlements_no_shap(self):
        """Settlements without SHAP data should not crash."""
        sel = OnlineFeatureSelector()
        for _ in range(100):
            sel.on_settlement(_event())
        assert sel.settlement_count == 100
        assert sel.n_retired == 0

    def test_large_batch(self):
        sel = OnlineFeatureSelector()
        n = 200
        names = _feature_names(n)
        shap = np.random.default_rng(123).uniform(0, 0.1, size=(50, n))
        sel.update_shap_values(shap, names)
        assert sel.n_features == n


# ===========================================================================
# Module singleton (P3E) — get/set/reset, end-to-end drift→ticket flow
# ===========================================================================


class TestModuleSingleton:
    """Per-domain prediction paths reach the running selector via the
    process-wide singleton (no DI through every model.predict call).

    These tests verify the singleton lifecycle and that an importance
    feed routed through ``get_online_selector()`` still triggers the
    existing drift-publish path on retirement.
    """

    def setup_method(self) -> None:
        from sibyl.learning.online_feature_selection import reset_online_selector

        reset_online_selector()

    def teardown_method(self) -> None:
        from sibyl.learning.online_feature_selection import reset_online_selector

        reset_online_selector()

    def test_unset_returns_none(self):
        from sibyl.learning.online_feature_selection import get_online_selector

        assert get_online_selector() is None

    def test_set_and_get_roundtrip(self):
        from sibyl.learning.online_feature_selection import (
            get_online_selector,
            set_online_selector,
        )

        sel = OnlineFeatureSelector()
        set_online_selector(sel)
        assert get_online_selector() is sel

    def test_reset_clears(self):
        from sibyl.learning.online_feature_selection import (
            get_online_selector,
            reset_online_selector,
            set_online_selector,
        )

        set_online_selector(OnlineFeatureSelector())
        reset_online_selector()
        assert get_online_selector() is None

    def test_set_none_clears(self):
        from sibyl.learning.online_feature_selection import (
            get_online_selector,
            set_online_selector,
        )

        set_online_selector(OnlineFeatureSelector())
        set_online_selector(None)
        assert get_online_selector() is None

    def test_singleton_feed_publishes_drift_ticket(self):
        """End-to-end: domain feeds importance via singleton → settlement →
        retirement → drift_detected ticket published. Mirrors the wire a
        real domain extractor would use."""
        from sibyl.learning.anomaly_to_ticket import (
            reset_subscriber,
            set_subscriber,
        )
        from sibyl.learning.online_feature_selection import (
            OnlineFeatureSelectorConfig,
            get_online_selector,
            set_online_selector,
        )

        reset_subscriber()
        captured: list[tuple[str, dict]] = []

        class FakeSub:
            def handle(self, event_type, payload):
                captured.append((event_type, dict(payload)))
                return 1

        set_subscriber(FakeSub())  # type: ignore[arg-type]

        try:
            cfg = OnlineFeatureSelectorConfig(
                delta=0.5,
                shap_window=10,
                min_importance_threshold=0.05,
                retirement_cooldown_settlements=0,
            )
            set_online_selector(OnlineFeatureSelector(config=cfg))

            sel = get_online_selector()
            assert sel is not None
            names = ["ok_feat", "decay_feat"]
            for _ in range(30):
                sel.update_shap_values(np.array([0.5, 0.5]), names)
            for _ in range(300):
                sel.update_shap_values(np.array([0.5, 0.0001]), names)

            sel.on_settlement(_event())  # _event() carries domain="crypto"
            assert "decay_feat" in sel.retired_features
            drift = [c for c in captured if c[0] == "drift_detected"]
            assert len(drift) == 1
            assert drift[0][1]["feature"] == "decay_feat"
            assert drift[0][1]["domain"] == "crypto"
        finally:
            reset_subscriber()
