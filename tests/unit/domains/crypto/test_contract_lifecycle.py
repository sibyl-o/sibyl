"""Tests for contract lifecycle model."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.crypto.contract_lifecycle import (
    ContractLifecycleConfig,
    ContractLifecycleModel,
    LifecycleFeatures,
    LifecycleStage,
)


class TestLifecycleStage:
    def test_enum_values(self):
        assert LifecycleStage.OPENING == 0
        assert LifecycleStage.DISCOVERY == 1
        assert LifecycleStage.MATURE == 2
        assert LifecycleStage.TERMINAL == 3

    def test_is_int(self):
        assert int(LifecycleStage.OPENING) == 0
        assert int(LifecycleStage.TERMINAL) == 3


class TestContractLifecycleConfig:
    def test_default_config(self):
        cfg = ContractLifecycleConfig()
        assert cfg.opening_hours == 24.0
        assert cfg.terminal_hours == 4.0
        assert cfg.discovery_fraction == 0.4
        assert cfg.terminal_pin_threshold == 10

    def test_negative_opening_hours(self):
        with pytest.raises(ValueError, match="opening_hours"):
            ContractLifecycleConfig(opening_hours=-1.0)

    def test_negative_terminal_hours(self):
        with pytest.raises(ValueError, match="terminal_hours"):
            ContractLifecycleConfig(terminal_hours=-1.0)

    def test_discovery_fraction_zero(self):
        with pytest.raises(ValueError, match="discovery_fraction"):
            ContractLifecycleConfig(discovery_fraction=0.0)

    def test_discovery_fraction_one(self):
        with pytest.raises(ValueError, match="discovery_fraction"):
            ContractLifecycleConfig(discovery_fraction=1.0)

    def test_discovery_fraction_out_of_range(self):
        with pytest.raises(ValueError, match="discovery_fraction"):
            ContractLifecycleConfig(discovery_fraction=1.5)
        with pytest.raises(ValueError, match="discovery_fraction"):
            ContractLifecycleConfig(discovery_fraction=-0.1)


class TestLifecycleFeatures:
    def test_frozen(self):
        f = LifecycleFeatures(
            stage=0,
            time_fraction_elapsed=0.5,
            convergence_rate=0.3,
            terminal_proximity=25.0,
            volume_lifecycle_ratio=1.2,
            opening_premium=0.3,
        )
        with pytest.raises(AttributeError):
            f.stage = 1  # type: ignore[misc]


class TestContractLifecycleModelClassify:
    """Tests for ContractLifecycleModel.classify()."""

    def test_terminal_near_settlement(self):
        """Hours to settlement <= terminal_hours -> TERMINAL."""
        model = ContractLifecycleModel()
        assert (
            model.classify(hours_listed=100.0, hours_to_settlement=3.0) == LifecycleStage.TERMINAL
        )
        assert (
            model.classify(hours_listed=100.0, hours_to_settlement=0.0) == LifecycleStage.TERMINAL
        )

    def test_opening_just_listed(self):
        """Hours listed <= opening_hours -> OPENING (unless terminal)."""
        model = ContractLifecycleModel()
        assert (
            model.classify(hours_listed=12.0, hours_to_settlement=100.0) == LifecycleStage.OPENING
        )

    def test_terminal_overrides_opening(self):
        """Terminal takes priority even if also in opening window."""
        model = ContractLifecycleModel()
        # Listed 2 hours ago, settlement in 1 hour -> terminal wins
        assert model.classify(hours_listed=2.0, hours_to_settlement=1.0) == LifecycleStage.TERMINAL

    def test_discovery_early_midlife(self):
        """After opening, first 40% of mid-life -> DISCOVERY."""
        # Config: opening=24h, terminal=4h, discovery_fraction=0.4
        # Total lifetime = 200h, mid_life = 200 - 24 - 4 = 172h
        # discovery boundary = 172 * 0.4 = 68.8h into midlife
        # hours_listed=50 -> time_into_midlife = 50 - 24 = 26 < 68.8
        model = ContractLifecycleModel()
        assert (
            model.classify(hours_listed=50.0, hours_to_settlement=150.0) == LifecycleStage.DISCOVERY
        )

    def test_mature_late_midlife(self):
        """After discovery boundary -> MATURE."""
        # Total = 300h, mid_life = 300 - 24 - 4 = 272h
        # discovery boundary = 272 * 0.4 = 108.8h
        # hours_listed=200 -> time_into_midlife = 200 - 24 = 176 > 108.8
        model = ContractLifecycleModel()
        assert (
            model.classify(hours_listed=200.0, hours_to_settlement=100.0) == LifecycleStage.MATURE
        )

    def test_near_boundary_with_tiny_midlife(self):
        """Near-boundary case: very small mid_life still classifies correctly."""
        # The mid_life <= 0 branch requires total <= opening + terminal while
        # both hl > opening and hts > terminal — mathematically unreachable
        # with strict inequalities. Test near-boundary behavior instead.
        cfg = ContractLifecycleConfig(opening_hours=10.0, terminal_hours=10.0)
        model = ContractLifecycleModel(cfg)
        # hl=10.001, hts=10.001 -> total=20.002, mid_life=0.002
        result = model.classify(hours_listed=10.001, hours_to_settlement=10.001)
        assert result in (LifecycleStage.DISCOVERY, LifecycleStage.MATURE)

    def test_boundary_terminal_exact(self):
        """Exactly at terminal_hours boundary -> TERMINAL."""
        model = ContractLifecycleModel()
        assert (
            model.classify(hours_listed=100.0, hours_to_settlement=4.0) == LifecycleStage.TERMINAL
        )

    def test_boundary_opening_exact(self):
        """Exactly at opening_hours boundary -> OPENING."""
        model = ContractLifecycleModel()
        assert (
            model.classify(hours_listed=24.0, hours_to_settlement=100.0) == LifecycleStage.OPENING
        )


class TestContractLifecycleModelExtractFeatures:
    """Tests for ContractLifecycleModel.extract_features()."""

    def test_returns_lifecycle_features(self):
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=50.0,
            hours_to_settlement=150.0,
            current_price=65.0,
        )
        assert isinstance(f, LifecycleFeatures)

    def test_stage_matches_classify(self):
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=50.0,
            hours_to_settlement=150.0,
            current_price=65.0,
        )
        expected_stage = model.classify(50.0, 150.0)
        assert f.stage == int(expected_stage)

    def test_time_fraction_elapsed(self):
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=60.0,
            hours_to_settlement=40.0,
            current_price=50.0,
        )
        assert f.time_fraction_elapsed == pytest.approx(60.0 / 100.0)

    def test_time_fraction_zero_lifetime(self):
        """Both hours = 0 -> time_frac = 1.0."""
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=0.0,
            hours_to_settlement=0.0,
            current_price=50.0,
        )
        assert f.time_fraction_elapsed == pytest.approx(1.0)

    def test_terminal_proximity(self):
        """terminal_proximity = min(price, 100 - price)."""
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=50.0,
            hours_to_settlement=150.0,
            current_price=80.0,
        )
        assert f.terminal_proximity == pytest.approx(20.0)  # min(80, 20)

    def test_terminal_proximity_symmetric(self):
        """price=20 and price=80 should give same terminal_proximity."""
        model = ContractLifecycleModel()
        f1 = model.extract_features(
            hours_listed=50.0, hours_to_settlement=150.0, current_price=20.0
        )
        f2 = model.extract_features(
            hours_listed=50.0, hours_to_settlement=150.0, current_price=80.0
        )
        assert f1.terminal_proximity == pytest.approx(f2.terminal_proximity)

    def test_opening_premium(self):
        """opening_premium = |price - 50| / 50."""
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=50.0,
            hours_to_settlement=150.0,
            current_price=70.0,
        )
        assert f.opening_premium == pytest.approx(20.0 / 50.0)

    def test_opening_premium_at_center(self):
        """Price at 50 -> opening_premium = 0."""
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=50.0,
            hours_to_settlement=150.0,
            current_price=50.0,
        )
        assert f.opening_premium == pytest.approx(0.0)

    def test_volume_ratio_with_data(self):
        """With volume history, ratio = last / mean."""
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=50.0,
            hours_to_settlement=150.0,
            current_price=60.0,
            volume_history=[100.0, 200.0, 300.0, 400.0],
        )
        mean_vol = (100.0 + 200.0 + 300.0 + 400.0) / 4.0
        assert f.volume_lifecycle_ratio == pytest.approx(400.0 / mean_vol)

    def test_volume_ratio_without_data(self):
        """No volume history -> NaN."""
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=50.0,
            hours_to_settlement=150.0,
            current_price=60.0,
            volume_history=None,
        )
        assert math.isnan(f.volume_lifecycle_ratio)

    def test_volume_ratio_single_entry(self):
        """Single volume entry (< 2) -> NaN."""
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=50.0,
            hours_to_settlement=150.0,
            current_price=60.0,
            volume_history=[100.0],
        )
        assert math.isnan(f.volume_lifecycle_ratio)

    def test_convergence_rate_at_zero_time(self):
        """time_fraction=0 -> convergence_rate = NaN."""
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=0.0,
            hours_to_settlement=100.0,
            current_price=60.0,
        )
        assert math.isnan(f.convergence_rate)

    def test_convergence_rate_midlife(self):
        """Mid-life convergence rate is a finite number."""
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=50.0,
            hours_to_settlement=50.0,
            current_price=70.0,
        )
        assert not math.isnan(f.convergence_rate)
        assert -2.0 <= f.convergence_rate <= 2.0

    def test_feature_names_returns_six(self):
        model = ContractLifecycleModel()
        names = model.feature_names()
        assert len(names) == 6
        assert all(n.startswith("lifecycle_") for n in names)

    def test_features_as_dict(self):
        model = ContractLifecycleModel()
        f = model.extract_features(
            hours_listed=50.0,
            hours_to_settlement=150.0,
            current_price=65.0,
            volume_history=[100.0, 200.0, 300.0],
        )
        d = model.features_as_dict(f)
        assert set(d.keys()) == set(model.feature_names())
        assert d["lifecycle_stage"] == float(f.stage)
        assert d["lifecycle_time_frac"] == f.time_fraction_elapsed
        assert d["lifecycle_convergence_rate"] == f.convergence_rate
        assert d["lifecycle_terminal_proximity"] == f.terminal_proximity
        assert d["lifecycle_volume_ratio"] == f.volume_lifecycle_ratio
        assert d["lifecycle_opening_premium"] == f.opening_premium
