"""Tests for MLB BiomechanicsCalculator pitch feature extraction."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.mlb.features.biomechanics import (
    _MIN_PITCHES,
    BiomechanicsCalculator,
    BiomechanicsConfig,
    PitchProfile,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def calc() -> BiomechanicsCalculator:
    return BiomechanicsCalculator()


@pytest.fixture()
def rng() -> np.random.RandomState:
    return np.random.RandomState(42)


def _make_statcast(
    pitcher_id: str,
    n: int,
    rng: np.random.RandomState,
    *,
    n_pitch_types: int = 4,
    release_x_spread: float = 0.1,
) -> pd.DataFrame:
    """Create a synthetic Statcast-style DataFrame."""
    pitch_labels = ["FF", "SL", "CH", "CU", "SI"][:n_pitch_types]
    return pd.DataFrame(
        {
            "pitcher": [pitcher_id] * n,
            "release_pos_x": rng.normal(-1.5, release_x_spread, n),
            "release_pos_z": rng.normal(5.8, 0.05, n),
            "release_speed": rng.normal(93.0, 2.0, n),
            "release_spin_rate": rng.normal(2300.0, 200.0, n),
            "spin_axis": rng.uniform(100, 260, n),
            "pitch_type": rng.choice(pitch_labels, n).tolist(),
        }
    )


# ---------------------------------------------------------------------------
# TestBiomechanicsConfig
# ---------------------------------------------------------------------------


class TestBiomechanicsConfig:
    def test_defaults(self):
        cfg = BiomechanicsConfig()
        assert cfg.n_clusters == 5
        assert cfg.lookback_pitches == 500
        assert cfg.release_point_dims == 3

    def test_custom(self):
        cfg = BiomechanicsConfig(n_clusters=3, lookback_pitches=200)
        assert cfg.n_clusters == 3
        assert cfg.lookback_pitches == 200


# ---------------------------------------------------------------------------
# TestPitchProfile
# ---------------------------------------------------------------------------


class TestPitchProfile:
    def test_creation(self):
        p = PitchProfile(
            pitcher_id="123",
            n_pitches=100,
            release_cluster_entropy=1.2,
            velocity_trend=-0.01,
            spin_axis_consistency=0.95,
            pitch_mix_entropy=0.8,
            tunneling_score=0.7,
        )
        assert p.pitcher_id == "123"
        assert p.n_pitches == 100


# ---------------------------------------------------------------------------
# TestComputeReleaseClusters
# ---------------------------------------------------------------------------


class TestComputeReleaseClusters:
    def test_basic_clustering(self, rng):
        """Two well-separated clusters should get different labels."""
        cfg = BiomechanicsConfig(n_clusters=2)
        calc2 = BiomechanicsCalculator(config=cfg)
        cluster_a = rng.normal([0, 0], 0.01, (50, 2))
        cluster_b = rng.normal([10, 10], 0.01, (50, 2))
        points = np.vstack([cluster_a, cluster_b])
        labels = calc2.compute_release_clusters(points)
        assert len(labels) == 100
        # First 50 should share a label, last 50 should share a different one
        assert len(np.unique(labels[:50])) == 1
        assert len(np.unique(labels[50:])) == 1
        assert labels[0] != labels[50]

    def test_single_cluster(self, calc, rng):
        """All identical points should get the same label."""
        points = np.ones((30, 2))
        labels = calc.compute_release_clusters(points)
        assert len(np.unique(labels)) == 1

    def test_all_same_points(self, calc):
        """Degenerate case: all points at origin."""
        points = np.zeros((20, 2))
        labels = calc.compute_release_clusters(points)
        assert len(labels) == 20
        assert len(np.unique(labels)) == 1

    def test_empty_array(self, calc):
        points = np.zeros((0, 2))
        labels = calc.compute_release_clusters(points)
        assert len(labels) == 0


# ---------------------------------------------------------------------------
# TestReleasePointEntropy
# ---------------------------------------------------------------------------


class TestReleasePointEntropy:
    def test_uniform_distribution_max_entropy(self, calc):
        """Uniform distribution across k clusters has entropy = log(k)."""
        labels = np.array([0, 1, 2, 3] * 25)  # 100 points, 4 clusters, 25 each
        entropy = calc.release_point_entropy(labels)
        expected = math.log(4)
        assert entropy == pytest.approx(expected, abs=1e-6)

    def test_single_cluster_zero_entropy(self, calc):
        """All points in one cluster -> entropy = 0."""
        labels = np.zeros(50, dtype=int)
        entropy = calc.release_point_entropy(labels)
        assert entropy == pytest.approx(0.0, abs=1e-6)

    def test_empty_labels(self, calc):
        labels = np.array([], dtype=int)
        assert calc.release_point_entropy(labels) == 0.0


# ---------------------------------------------------------------------------
# TestVelocityTrend
# ---------------------------------------------------------------------------


class TestVelocityTrend:
    def test_increasing_velocity(self, calc):
        """Strictly increasing velocity -> positive slope."""
        velocities = np.linspace(90, 95, 50)
        slope = calc.velocity_trend(velocities)
        assert slope > 0

    def test_decreasing_velocity(self, calc):
        """Strictly decreasing velocity -> negative slope (fatigue)."""
        velocities = np.linspace(95, 90, 50)
        slope = calc.velocity_trend(velocities)
        assert slope < 0

    def test_constant_velocity(self, calc):
        """Constant velocity -> zero slope."""
        velocities = np.full(50, 93.0)
        slope = calc.velocity_trend(velocities)
        assert slope == pytest.approx(0.0, abs=1e-10)

    def test_fewer_than_two(self, calc):
        """Single pitch -> 0 slope."""
        assert calc.velocity_trend(np.array([93.0])) == 0.0
        assert calc.velocity_trend(np.array([])) == 0.0


# ---------------------------------------------------------------------------
# TestSpinAxisConsistency
# ---------------------------------------------------------------------------


class TestSpinAxisConsistency:
    def test_all_same_angle(self, calc):
        """All pitches with identical spin axis -> consistency = 1."""
        axes = np.full(100, 180.0)
        r = calc.spin_axis_consistency(axes)
        assert r == pytest.approx(1.0, abs=1e-6)

    def test_uniform_random_low_consistency(self, calc):
        """Evenly spaced around the circle -> consistency near 0."""
        axes = np.linspace(0, 360, 361)[:-1]  # 0-359 degrees
        r = calc.spin_axis_consistency(axes)
        assert r < 0.05  # Very low consistency

    def test_empty(self, calc):
        assert calc.spin_axis_consistency(np.array([])) == 0.0

    def test_two_opposite_angles(self, calc):
        """Opposite angles (0 and 180) -> consistency near 0."""
        axes = np.array([0.0, 180.0])
        r = calc.spin_axis_consistency(axes)
        assert r < 0.01


# ---------------------------------------------------------------------------
# TestPitchMixEntropy
# ---------------------------------------------------------------------------


class TestPitchMixEntropy:
    def test_single_pitch_type(self, calc):
        """Only fastballs -> entropy = 0."""
        types = ["FF"] * 100
        assert calc.pitch_mix_entropy(types) == pytest.approx(0.0)

    def test_equal_mix_four_types(self, calc):
        """Equal mix of 4 types -> normalized entropy = 1.0."""
        types = ["FF", "SL", "CH", "CU"] * 25
        entropy = calc.pitch_mix_entropy(types)
        assert entropy == pytest.approx(1.0, abs=1e-6)

    def test_two_types_unequal(self, calc):
        """Two types, unequal mix -> 0 < entropy < 1."""
        types = ["FF"] * 75 + ["SL"] * 25
        entropy = calc.pitch_mix_entropy(types)
        assert 0.0 < entropy < 1.0

    def test_empty_list(self, calc):
        assert calc.pitch_mix_entropy([]) == 0.0


# ---------------------------------------------------------------------------
# TestTunnelingScore
# ---------------------------------------------------------------------------


class TestTunnelingScore:
    def test_same_release_all_types(self, calc):
        """All pitch types from same release point -> perfect tunneling."""
        points = np.tile([1.0, 5.8], (100, 1))
        types = ["FF", "SL", "CH", "CU"] * 25
        score = calc.tunneling_score(points, types)
        assert score == pytest.approx(1.0, abs=1e-6)

    def test_separate_clusters_poor_tunneling(self, calc, rng):
        """Each pitch type from a different release point -> low tunneling."""
        n_per = 50
        points = np.vstack(
            [
                rng.normal([0, 0], 0.01, (n_per, 2)),
                rng.normal([10, 10], 0.01, (n_per, 2)),
            ]
        )
        types = ["FF"] * n_per + ["CU"] * n_per
        score = calc.tunneling_score(points, types)
        assert score < 0.1  # Very low tunneling

    def test_insufficient_data(self, calc):
        """Fewer than 2 pitches -> 0."""
        points = np.array([[1.0, 5.8]])
        types = ["FF"]
        assert calc.tunneling_score(points, types) == 0.0

    def test_single_pitch_type_trivial(self, calc, rng):
        """Only one pitch type -> tunneling = 1 (trivially perfect)."""
        points = rng.normal(0, 1, (50, 2))
        types = ["FF"] * 50
        assert calc.tunneling_score(points, types) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# TestExtractFeatures
# ---------------------------------------------------------------------------


class TestExtractFeatures:
    def test_synthetic_statcast_all_keys(self, calc, rng):
        """All 6 feature keys present with real values."""
        df = _make_statcast("P001", 100, rng)
        features = calc.extract_features(df, "P001")
        expected_keys = {
            "release_entropy",
            "velocity_trend",
            "spin_consistency",
            "pitch_mix_entropy",
            "tunneling_score",
            "n_pitches",
        }
        assert set(features.keys()) == expected_keys
        for key, val in features.items():
            assert val is not None, f"{key} should not be None"
            assert isinstance(val, float), f"{key} should be float"

    def test_insufficient_data_returns_none(self, calc, rng):
        """Fewer than _MIN_PITCHES -> all None."""
        df = _make_statcast("P001", _MIN_PITCHES - 1, rng)
        features = calc.extract_features(df, "P001")
        for val in features.values():
            assert val is None

    def test_empty_df_returns_none(self, calc):
        features = calc.extract_features(pd.DataFrame(), "P001")
        for val in features.values():
            assert val is None

    def test_none_df_returns_none(self, calc):
        features = calc.extract_features(None, "P001")
        for val in features.values():
            assert val is None

    def test_wrong_pitcher_returns_none(self, calc, rng):
        """Pitcher not in the DataFrame -> None values."""
        df = _make_statcast("P001", 100, rng)
        features = calc.extract_features(df, "P999")
        for val in features.values():
            assert val is None

    def test_n_pitches_matches(self, calc, rng):
        """n_pitches feature equals the actual count."""
        n = 80
        df = _make_statcast("P001", n, rng)
        features = calc.extract_features(df, "P001")
        assert features["n_pitches"] == float(n)

    def test_lookback_limit(self, rng):
        """Only the last lookback_pitches are used."""
        cfg = BiomechanicsConfig(lookback_pitches=30)
        calc = BiomechanicsCalculator(config=cfg)
        df = _make_statcast("P001", 100, rng)
        features = calc.extract_features(df, "P001")
        assert features["n_pitches"] == 30.0

    def test_missing_column_returns_none(self, calc, rng):
        """Missing required column -> all None."""
        df = _make_statcast("P001", 50, rng)
        df = df.drop(columns=["spin_axis"])
        features = calc.extract_features(df, "P001")
        for val in features.values():
            assert val is None

    def test_nan_rows_dropped(self, calc, rng):
        """Rows with NaN in required columns are dropped."""
        df = _make_statcast("P001", 50, rng)
        # Inject NaN into 10 rows
        df.loc[df.index[:10], "release_speed"] = np.nan
        features = calc.extract_features(df, "P001")
        assert features["n_pitches"] == 40.0
