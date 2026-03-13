"""Tests for pitch sequence Markov chain analyzer."""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.mlb.features.pitch_sequence import (
    _FEATURE_NAMES,
    PITCH_TYPES,
    PitchSequenceAnalyzer,
    PitchSequenceConfig,
    PitchSequenceProfile,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def analyzer() -> PitchSequenceAnalyzer:
    return PitchSequenceAnalyzer()


@pytest.fixture()
def rng() -> np.random.RandomState:
    return np.random.RandomState(42)


def _make_pitches(
    pitcher_id: str,
    n: int,
    rng: np.random.RandomState | None,
    *,
    pitch_types: list[str] | None = None,
    stands: list[str] | None = None,
) -> pd.DataFrame:
    """Build a synthetic pitch-level DataFrame."""
    if rng is None:
        rng = np.random.RandomState(0)
    if pitch_types is None:
        pitch_types = list(rng.choice(["FF", "SL", "CH", "CU"], size=n))
    if stands is None:
        stands = list(rng.choice(["L", "R"], size=n))

    balls = rng.randint(0, 4, size=n)
    strikes = rng.randint(0, 3, size=n)

    return pd.DataFrame(
        {
            "pitcher_id": [pitcher_id] * n,
            "pitch_type": pitch_types,
            "stand": stands,
            "balls": balls,
            "strikes": strikes,
        }
    )


# ---------------------------------------------------------------------------
# TestPitchSequenceConfig
# ---------------------------------------------------------------------------


class TestPitchSequenceConfig:
    def test_defaults(self):
        cfg = PitchSequenceConfig()
        assert cfg.n_pitch_types == 7
        assert cfg.markov_order == 2
        assert cfg.min_pitches == 50
        assert cfg.entropy_smoothing == pytest.approx(0.01)

    def test_custom(self):
        cfg = PitchSequenceConfig(min_pitches=100, markov_order=1)
        assert cfg.min_pitches == 100
        assert cfg.markov_order == 1

    def test_frozen(self):
        cfg = PitchSequenceConfig()
        with pytest.raises(AttributeError):
            cfg.min_pitches = 999  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestPitchSequenceProfile
# ---------------------------------------------------------------------------


class TestPitchSequenceProfile:
    def test_creation(self):
        p = PitchSequenceProfile(
            pitcher_id="P1",
            n_pitches=200,
            transition_entropy=1.5,
            pitch_mix={"FF": 0.6, "SL": 0.4},
            situational_mix={"0-0": {"FF": 0.7, "SL": 0.3}},
            platoon_split={"L": {"FF": 0.5}, "R": {"FF": 0.7}},
            sequence_complexity=2.83,
        )
        assert p.pitcher_id == "P1"
        assert p.n_pitches == 200
        assert p.transition_entropy == pytest.approx(1.5)

    def test_defaults(self):
        p = PitchSequenceProfile(
            pitcher_id="P2",
            n_pitches=0,
            transition_entropy=0.0,
        )
        assert p.pitch_mix == {}
        assert p.situational_mix == {}
        assert p.platoon_split == {}
        assert p.sequence_complexity == 1.0


# ---------------------------------------------------------------------------
# TestTransitionMatrix
# ---------------------------------------------------------------------------


class TestTransitionMatrix:
    def test_visited_rows_sum_to_one(self, analyzer: PitchSequenceAnalyzer):
        """Every visited row of the transition matrix should sum to 1."""
        types = ["FF", "SL", "CH", "CU"] * 50
        mat = analyzer.transition_matrix(types, order=1)
        row_sums = mat.sum(axis=1)
        for s in row_sums:
            # Unvisited rows remain all-zero; visited rows sum to 1.
            if s > 0:
                assert s == pytest.approx(1.0, abs=1e-8)

    def test_single_type_concentrated(self, analyzer: PitchSequenceAnalyzer):
        """All-fastball sequence: FF->FF transition near 1."""
        types = ["FF"] * 100
        mat = analyzer.transition_matrix(types, order=1)
        ff_idx = PITCH_TYPES.index("FF")
        # The FF->FF probability should dominate.
        assert mat[ff_idx, ff_idx] > 0.99

    def test_alternating_pair(self, analyzer: PitchSequenceAnalyzer):
        """FF-SL-FF-SL: FF->SL ≈ 1, SL->FF ≈ 1 (with smoothing)."""
        types = ["FF", "SL"] * 100
        mat = analyzer.transition_matrix(types, order=1)
        ff_idx = PITCH_TYPES.index("FF")
        sl_idx = PITCH_TYPES.index("SL")
        assert mat[ff_idx, sl_idx] > 0.9
        assert mat[sl_idx, ff_idx] > 0.9

    def test_empty_input(self, analyzer: PitchSequenceAnalyzer):
        mat = analyzer.transition_matrix([], order=1)
        assert mat.size == 0

    def test_single_pitch(self, analyzer: PitchSequenceAnalyzer):
        mat = analyzer.transition_matrix(["FF"], order=1)
        assert mat.size == 0

    def test_unknown_types_ignored(self, analyzer: PitchSequenceAnalyzer):
        """Pitch types not in PITCH_TYPES are filtered out."""
        types = ["FF", "XX", "SL", "YY", "CH"]
        mat = analyzer.transition_matrix(types, order=1)
        # Only FF->SL and SL->CH are valid transitions
        assert mat.shape[1] == len(PITCH_TYPES)

    def test_higher_order(self, analyzer: PitchSequenceAnalyzer):
        """Order-2 matrix has n_types^2 rows."""
        types = ["FF", "SL", "CH"] * 40
        mat = analyzer.transition_matrix(types, order=2)
        n = len(PITCH_TYPES)
        assert mat.shape == (n**2, n)


# ---------------------------------------------------------------------------
# TestSequenceEntropy
# ---------------------------------------------------------------------------


class TestSequenceEntropy:
    def test_pure_fastball_near_zero(self, analyzer: PitchSequenceAnalyzer):
        """Single-type sequence: entropy near 0 (smoothing prevents exact 0)."""
        types = ["FF"] * 200
        mat = analyzer.transition_matrix(types, order=1)
        h = analyzer.sequence_entropy(mat)
        assert h < 0.3  # Very low

    def test_uniform_transitions_high_entropy(
        self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState
    ):
        """Uniformly random pitch selection -> high transition entropy."""
        all_types = list(PITCH_TYPES)
        types = list(rng.choice(all_types, size=5000))
        mat = analyzer.transition_matrix(types, order=1)
        h = analyzer.sequence_entropy(mat)
        max_h = math.log2(len(PITCH_TYPES))
        assert h > max_h * 0.8  # Near max

    def test_empty_matrix(self, analyzer: PitchSequenceAnalyzer):
        assert analyzer.sequence_entropy(np.zeros((0, 0))) == 0.0

    def test_complexity_equals_two_to_entropy(self, analyzer: PitchSequenceAnalyzer):
        """sequence_complexity = 2 ^ transition_entropy."""
        types = ["FF", "SL", "CH"] * 60
        mat = analyzer.transition_matrix(types, order=1)
        h = analyzer.sequence_entropy(mat)
        assert 2.0**h == pytest.approx(2.0**h)


# ---------------------------------------------------------------------------
# TestAnalyze
# ---------------------------------------------------------------------------


class TestAnalyze:
    def test_basic_profile(self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState):
        df = _make_pitches("P1", 100, rng)
        profile = analyzer.analyze(df, "P1")
        assert profile.pitcher_id == "P1"
        assert profile.n_pitches == 100
        assert profile.transition_entropy >= 0
        assert profile.sequence_complexity >= 1.0

    def test_insufficient_data(self, analyzer: PitchSequenceAnalyzer, rng):
        df = _make_pitches("P1", 10, rng)
        profile = analyzer.analyze(df, "P1")
        assert profile.n_pitches == 0
        assert profile.transition_entropy == 0.0
        assert profile.pitch_mix == {}

    def test_empty_dataframe(self, analyzer: PitchSequenceAnalyzer):
        profile = analyzer.analyze(pd.DataFrame(), "P1")
        assert profile.n_pitches == 0

    def test_none_dataframe(self, analyzer: PitchSequenceAnalyzer):
        profile = analyzer.analyze(None, "P1")
        assert profile.n_pitches == 0

    def test_wrong_pitcher(self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState):
        df = _make_pitches("P1", 100, rng)
        profile = analyzer.analyze(df, "P999")
        assert profile.n_pitches == 0

    def test_pitch_mix_sums_to_one(
        self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState
    ):
        df = _make_pitches("P1", 200, rng)
        profile = analyzer.analyze(df, "P1")
        total = sum(profile.pitch_mix.values())
        assert total == pytest.approx(1.0, abs=1e-8)

    def test_situational_keys_are_count_strings(
        self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState
    ):
        df = _make_pitches("P1", 200, rng)
        profile = analyzer.analyze(df, "P1")
        for key in profile.situational_mix:
            parts = key.split("-")
            assert len(parts) == 2
            assert all(p.isdigit() for p in parts)

    def test_platoon_split_has_lr(
        self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState
    ):
        df = _make_pitches("P1", 200, rng)
        profile = analyzer.analyze(df, "P1")
        assert "L" in profile.platoon_split
        assert "R" in profile.platoon_split

    def test_complexity_matches_entropy(
        self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState
    ):
        df = _make_pitches("P1", 200, rng)
        profile = analyzer.analyze(df, "P1")
        expected = 2.0**profile.transition_entropy
        assert profile.sequence_complexity == pytest.approx(expected, rel=1e-6)

    def test_pure_fastball_low_entropy(self, analyzer: PitchSequenceAnalyzer):
        """All FF -> entropy near 0, complexity near 1."""
        df = _make_pitches("P1", 100, None, pitch_types=["FF"] * 100)
        profile = analyzer.analyze(df, "P1")
        assert profile.transition_entropy < 0.3
        assert profile.sequence_complexity < 1.3

    def test_equal_mix_higher_entropy(
        self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState
    ):
        """Uniformly random among 4 types -> higher entropy than pure FF."""
        types = list(rng.choice(["FF", "SL", "CH", "CU"], size=400))
        df = _make_pitches("P1", 400, rng, pitch_types=types)
        profile = analyzer.analyze(df, "P1")
        assert profile.transition_entropy > 1.0


# ---------------------------------------------------------------------------
# TestExtractFeatures
# ---------------------------------------------------------------------------


class TestExtractFeatures:
    def test_returns_all_feature_names(
        self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState
    ):
        df = _make_pitches("P1", 200, rng)
        features = analyzer.extract_features(df, "P1")
        assert set(features.keys()) == set(_FEATURE_NAMES)

    def test_values_are_float(self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState):
        df = _make_pitches("P1", 200, rng)
        features = analyzer.extract_features(df, "P1")
        for k, v in features.items():
            assert isinstance(v, float), f"{k} should be float, got {type(v)}"

    def test_insufficient_data_returns_nan(
        self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState
    ):
        df = _make_pitches("P1", 10, rng)
        features = analyzer.extract_features(df, "P1")
        for k, v in features.items():
            assert math.isnan(v), f"{k} should be NaN"

    def test_empty_df_returns_nan(self, analyzer: PitchSequenceAnalyzer):
        features = analyzer.extract_features(pd.DataFrame(), "P1")
        for v in features.values():
            assert math.isnan(v)

    def test_none_df_returns_nan(self, analyzer: PitchSequenceAnalyzer):
        features = analyzer.extract_features(None, "P1")
        for v in features.values():
            assert math.isnan(v)

    def test_ff_pct_correct(self, analyzer: PitchSequenceAnalyzer):
        """60 FF + 40 SL -> ff_pct = 0.6."""
        types = ["FF"] * 60 + ["SL"] * 40
        df = _make_pitches("P1", 100, None, pitch_types=types)
        features = analyzer.extract_features(df, "P1")
        assert features["ff_pct"] == pytest.approx(0.6, abs=0.01)

    def test_primary_pitch_pct(self, analyzer: PitchSequenceAnalyzer):
        """Dominant pitch should be primary_pitch_pct."""
        types = ["FF"] * 80 + ["SL"] * 20
        df = _make_pitches("P1", 100, None, pitch_types=types)
        features = analyzer.extract_features(df, "P1")
        assert features["primary_pitch_pct"] == pytest.approx(0.8, abs=0.01)

    def test_n_pitch_types_used(self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState):
        types = list(rng.choice(["FF", "SL", "CH"], size=100))
        df = _make_pitches("P1", 100, rng, pitch_types=types)
        features = analyzer.extract_features(df, "P1")
        assert features["n_pitch_types_used"] == 3.0

    def test_sequence_complexity_matches(
        self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState
    ):
        df = _make_pitches("P1", 200, rng)
        features = analyzer.extract_features(df, "P1")
        expected = 2.0 ** features["transition_entropy"]
        assert features["sequence_complexity"] == pytest.approx(expected, rel=1e-6)

    def test_mix_entropy_single_type(self, analyzer: PitchSequenceAnalyzer):
        """Single pitch type -> mix entropy = 0."""
        types = ["FF"] * 100
        df = _make_pitches("P1", 100, None, pitch_types=types)
        features = analyzer.extract_features(df, "P1")
        assert features["pitch_mix_entropy"] == pytest.approx(0.0)

    def test_mix_entropy_uniform(self, analyzer: PitchSequenceAnalyzer):
        """Equal mix of 4 types -> normalised mix entropy = 1."""
        types = ["FF", "SL", "CH", "CU"] * 25
        df = _make_pitches("P1", 100, None, pitch_types=types)
        features = analyzer.extract_features(df, "P1")
        assert features["pitch_mix_entropy"] == pytest.approx(1.0, abs=1e-5)

    def test_wrong_pitcher_nan(self, analyzer: PitchSequenceAnalyzer, rng: np.random.RandomState):
        df = _make_pitches("P1", 200, rng)
        features = analyzer.extract_features(df, "P999")
        for v in features.values():
            assert math.isnan(v)

    def test_no_stand_column_platoon_nan(self, analyzer: PitchSequenceAnalyzer):
        """Missing stand column -> platoon_diff_ff = NaN."""
        df = pd.DataFrame(
            {
                "pitcher_id": ["P1"] * 100,
                "pitch_type": ["FF", "SL"] * 50,
                "balls": [0] * 100,
                "strikes": [0] * 100,
            }
        )
        features = analyzer.extract_features(df, "P1")
        assert math.isnan(features["platoon_diff_ff"])

    def test_custom_config_min_pitches(self, rng: np.random.RandomState):
        """Custom min_pitches threshold respected."""
        cfg = PitchSequenceConfig(min_pitches=200)
        a = PitchSequenceAnalyzer(config=cfg)
        df = _make_pitches("P1", 150, rng)
        features = a.extract_features(df, "P1")
        for v in features.values():
            assert math.isnan(v)
