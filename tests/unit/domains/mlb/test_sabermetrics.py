"""Tests for the sabermetric feature calculator."""

from __future__ import annotations

import pandas as pd
import pytest

from sibyl.domains.mlb.features.sabermetrics import (
    SabermetricProfile,
    SabermetricsCalculator,
    SabermetricsConfig,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def calc() -> SabermetricsCalculator:
    return SabermetricsCalculator()


@pytest.fixture
def custom_calc() -> SabermetricsCalculator:
    return SabermetricsCalculator(SabermetricsConfig(league_avg_woba=0.300, fip_constant=3.10))


@pytest.fixture
def batting_df() -> pd.DataFrame:
    """Realistic 3-game batting boxscore for team NYY."""
    return pd.DataFrame(
        [
            {
                "team": "NYY",
                "game_id": 1,
                "ab": 35,
                "h": 10,
                "doubles": 3,
                "triples": 0,
                "hr": 2,
                "bb": 4,
                "so": 8,
                "hbp": 1,
                "sf": 1,
                "slg": 0.486,
                "avg": 0.286,
            },
            {
                "team": "NYY",
                "game_id": 2,
                "ab": 33,
                "h": 8,
                "doubles": 2,
                "triples": 1,
                "hr": 1,
                "bb": 5,
                "so": 9,
                "hbp": 0,
                "sf": 0,
                "slg": 0.424,
                "avg": 0.242,
            },
            {
                "team": "NYY",
                "game_id": 3,
                "ab": 30,
                "h": 7,
                "doubles": 1,
                "triples": 0,
                "hr": 3,
                "bb": 6,
                "so": 10,
                "hbp": 1,
                "sf": 1,
                "slg": 0.533,
                "avg": 0.233,
            },
            # Noise row for a different team
            {
                "team": "BOS",
                "game_id": 1,
                "ab": 34,
                "h": 9,
                "doubles": 2,
                "triples": 0,
                "hr": 1,
                "bb": 3,
                "so": 7,
                "hbp": 0,
                "sf": 1,
                "slg": 0.412,
                "avg": 0.265,
            },
        ]
    )


@pytest.fixture
def pitching_df() -> pd.DataFrame:
    """Realistic 3-game pitching boxscore for team NYY."""
    return pd.DataFrame(
        [
            {"team": "NYY", "game_id": 1, "ip": 9.0, "hr": 1, "bb": 3, "hbp": 0, "so": 8},
            {"team": "NYY", "game_id": 2, "ip": 9.0, "hr": 2, "bb": 4, "hbp": 1, "so": 10},
            {"team": "NYY", "game_id": 3, "ip": 9.0, "hr": 0, "bb": 2, "hbp": 0, "so": 11},
        ]
    )


# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------


class TestSabermetricsConfig:
    def test_default_league_avg_woba(self):
        cfg = SabermetricsConfig()
        assert cfg.league_avg_woba == 0.320

    def test_default_fip_constant(self):
        cfg = SabermetricsConfig()
        assert cfg.fip_constant == 3.15

    def test_default_linear_weights(self):
        cfg = SabermetricsConfig()
        assert cfg.w_bb == 0.690
        assert cfg.w_hr == 2.010
        assert cfg.w_1b == 0.880

    def test_frozen_immutability(self):
        cfg = SabermetricsConfig()
        with pytest.raises(AttributeError):
            cfg.league_avg_woba = 0.310  # type: ignore[misc]


# ---------------------------------------------------------------------------
# wOBA
# ---------------------------------------------------------------------------


class TestComputeWoba:
    def test_known_values(self, calc: SabermetricsCalculator):
        # 10 BB, 2 HBP, 50 singles, 15 doubles, 3 triples, 10 HR
        # denom = AB + BB + SF + HBP = 200 + 10 + 5 + 2 = 217
        woba = calc.compute_woba(
            bb=10, hbp=2, singles=50, doubles=15, triples=3, hr=10, ab=200, sf=5
        )
        assert woba is not None
        cfg = SabermetricsConfig()
        expected = (
            cfg.w_bb * 10
            + cfg.w_hbp * 2
            + cfg.w_1b * 50
            + cfg.w_2b * 15
            + cfg.w_3b * 3
            + cfg.w_hr * 10
        ) / 217
        assert woba == pytest.approx(expected, abs=1e-6)

    def test_zero_denominator_returns_none(self, calc: SabermetricsCalculator):
        result = calc.compute_woba(bb=0, hbp=0, singles=0, doubles=0, triples=0, hr=0, ab=0, sf=0)
        assert result is None

    def test_all_hr(self, calc: SabermetricsCalculator):
        """Team that only hits home runs — wOBA should be high."""
        woba = calc.compute_woba(bb=0, hbp=0, singles=0, doubles=0, triples=0, hr=10, ab=30, sf=0)
        assert woba is not None
        assert woba > 0.5  # Much above league average


# ---------------------------------------------------------------------------
# wRC+
# ---------------------------------------------------------------------------


class TestComputeWrcPlus:
    def test_league_average_woba_gives_100(self, calc: SabermetricsCalculator):
        wrc = calc.compute_wrc_plus(woba=0.320)
        assert wrc is not None
        assert wrc == pytest.approx(100.0, abs=0.01)

    def test_above_average(self, calc: SabermetricsCalculator):
        wrc = calc.compute_wrc_plus(woba=0.380)
        assert wrc is not None
        assert wrc > 100.0

    def test_park_factor_adjustment(self, calc: SabermetricsCalculator):
        wrc_neutral = calc.compute_wrc_plus(woba=0.350, park_factor=1.0)
        wrc_hitters = calc.compute_wrc_plus(woba=0.350, park_factor=1.05)
        assert wrc_neutral is not None and wrc_hitters is not None
        assert wrc_hitters < wrc_neutral  # Hitter park deflates wRC+

    def test_none_woba_returns_none(self, calc: SabermetricsCalculator):
        assert calc.compute_wrc_plus(woba=None) is None

    def test_zero_park_factor_returns_none(self, calc: SabermetricsCalculator):
        assert calc.compute_wrc_plus(woba=0.320, park_factor=0.0) is None


# ---------------------------------------------------------------------------
# BABIP
# ---------------------------------------------------------------------------


class TestComputeBabip:
    def test_known_values(self, calc: SabermetricsCalculator):
        # H=150, HR=20, AB=500, SO=120, SF=10
        # BABIP = (150-20)/(500-120-20+10) = 130/370
        babip = calc.compute_babip(hits=150, hr=20, ab=500, so=120, sf=10)
        assert babip is not None
        assert babip == pytest.approx(130 / 370, abs=1e-6)

    def test_zero_denominator_returns_none(self, calc: SabermetricsCalculator):
        # AB - SO - HR + SF = 10 - 5 - 5 + 0 = 0
        assert calc.compute_babip(hits=5, hr=5, ab=10, so=5, sf=0) is None

    def test_negative_denominator_returns_none(self, calc: SabermetricsCalculator):
        # AB - SO - HR + SF = 10 - 8 - 5 + 0 = -3
        assert calc.compute_babip(hits=5, hr=5, ab=10, so=8, sf=0) is None


# ---------------------------------------------------------------------------
# ISO
# ---------------------------------------------------------------------------


class TestComputeIso:
    def test_basic(self, calc: SabermetricsCalculator):
        iso = calc.compute_iso(slg=0.500, avg=0.280)
        assert iso is not None
        assert iso == pytest.approx(0.220, abs=1e-6)

    def test_none_inputs(self, calc: SabermetricsCalculator):
        assert calc.compute_iso(slg=None, avg=0.280) is None
        assert calc.compute_iso(slg=0.500, avg=None) is None

    def test_nan_inputs(self, calc: SabermetricsCalculator):
        assert calc.compute_iso(slg=float("nan"), avg=0.280) is None


# ---------------------------------------------------------------------------
# FIP
# ---------------------------------------------------------------------------


class TestComputeFip:
    def test_known_values(self, calc: SabermetricsCalculator):
        # HR=10, BB=30, HBP=5, SO=150, IP=180
        # FIP = (13*10 + 3*(30+5) - 2*150) / 180 + 3.15
        expected = (13 * 10 + 3 * 35 - 2 * 150) / 180 + 3.15
        fip = calc.compute_fip(hr=10, bb=30, hbp=5, so=150, ip=180.0)
        assert fip is not None
        assert fip == pytest.approx(expected, abs=1e-6)

    def test_zero_ip_returns_none(self, calc: SabermetricsCalculator):
        assert calc.compute_fip(hr=1, bb=2, hbp=0, so=5, ip=0.0) is None

    def test_perfect_pitcher(self, calc: SabermetricsCalculator):
        """Zero HR, BB, HBP — all strikeouts."""
        fip = calc.compute_fip(hr=0, bb=0, hbp=0, so=200, ip=200.0)
        assert fip is not None
        # FIP = (0 + 0 - 400) / 200 + 3.15 = -2.0 + 3.15 = 1.15
        assert fip == pytest.approx(1.15, abs=1e-6)


# ---------------------------------------------------------------------------
# FIP-
# ---------------------------------------------------------------------------


class TestComputeFipMinus:
    def test_league_avg_fip_gives_100(self, calc: SabermetricsCalculator):
        fip_minus = calc.compute_fip_minus(fip=4.08)
        assert fip_minus is not None
        assert fip_minus == pytest.approx(100.0, abs=0.01)

    def test_below_average_fip(self, calc: SabermetricsCalculator):
        fip_minus = calc.compute_fip_minus(fip=3.00)
        assert fip_minus is not None
        assert fip_minus < 100.0

    def test_none_fip_returns_none(self, calc: SabermetricsCalculator):
        assert calc.compute_fip_minus(fip=None) is None


# ---------------------------------------------------------------------------
# extract_features (DataFrame integration)
# ---------------------------------------------------------------------------


class TestExtractFeatures:
    def test_returns_all_keys(
        self, calc: SabermetricsCalculator, batting_df: pd.DataFrame, pitching_df: pd.DataFrame
    ):
        features = calc.extract_features(batting_df, pitching_df, "NYY")
        expected_keys = {"woba", "wrc_plus", "babip", "iso", "fip", "fip_minus"}
        assert set(features.keys()) == expected_keys

    def test_values_are_numeric(
        self, calc: SabermetricsCalculator, batting_df: pd.DataFrame, pitching_df: pd.DataFrame
    ):
        features = calc.extract_features(batting_df, pitching_df, "NYY")
        for key, val in features.items():
            assert val is None or isinstance(val, float), f"{key} is not float or None"

    def test_reasonable_ranges(
        self, calc: SabermetricsCalculator, batting_df: pd.DataFrame, pitching_df: pd.DataFrame
    ):
        features = calc.extract_features(batting_df, pitching_df, "NYY")
        # wOBA typically 0.250-0.450
        assert features["woba"] is not None
        assert 0.200 < features["woba"] < 0.500
        # BABIP typically 0.250-0.350
        assert features["babip"] is not None
        assert 0.100 < features["babip"] < 0.500
        # ISO typically 0.100-0.300
        assert features["iso"] is not None
        assert 0.050 < features["iso"] < 0.400
        # FIP typically 2.5-5.5
        assert features["fip"] is not None
        assert 1.0 < features["fip"] < 7.0

    def test_unknown_team_returns_nones(
        self, calc: SabermetricsCalculator, batting_df: pd.DataFrame, pitching_df: pd.DataFrame
    ):
        features = calc.extract_features(batting_df, pitching_df, "XXX")
        for val in features.values():
            assert val is None

    def test_empty_batting_df(self, calc: SabermetricsCalculator, pitching_df: pd.DataFrame):
        features = calc.extract_features(pd.DataFrame(), pitching_df, "NYY")
        assert features["woba"] is None
        assert features["babip"] is None
        # Pitching should still work
        assert features["fip"] is not None

    def test_empty_pitching_df(self, calc: SabermetricsCalculator, batting_df: pd.DataFrame):
        features = calc.extract_features(batting_df, pd.DataFrame(), "NYY")
        assert features["fip"] is None
        assert features["fip_minus"] is None
        # Batting should still work
        assert features["woba"] is not None

    def test_n_games_filter(
        self, calc: SabermetricsCalculator, batting_df: pd.DataFrame, pitching_df: pd.DataFrame
    ):
        feat_all = calc.extract_features(batting_df, pitching_df, "NYY", n_games=30)
        feat_one = calc.extract_features(batting_df, pitching_df, "NYY", n_games=1)
        # With only 1 game the stats should differ from using all 3
        assert feat_all["woba"] != feat_one["woba"]


# ---------------------------------------------------------------------------
# SabermetricProfile dataclass
# ---------------------------------------------------------------------------


class TestSabermetricProfile:
    def test_field_access(self):
        profile = SabermetricProfile(
            team="NYY",
            n_games=30,
            woba=0.335,
            wrc_plus=112.0,
            babip=0.298,
            iso=0.180,
            fip=3.45,
            fip_minus=85.0,
        )
        assert profile.team == "NYY"
        assert profile.n_games == 30
        assert profile.woba == 0.335
        assert profile.fip_minus == 85.0

    def test_mutable(self):
        profile = SabermetricProfile(
            team="NYY",
            n_games=30,
            woba=0.335,
            wrc_plus=112.0,
            babip=0.298,
            iso=0.180,
            fip=3.45,
            fip_minus=85.0,
        )
        profile.woba = 0.340
        assert profile.woba == 0.340

    def test_none_fields(self):
        profile = SabermetricProfile(
            team="NYY",
            n_games=0,
            woba=None,
            wrc_plus=None,
            babip=None,
            iso=None,
            fip=None,
            fip_minus=None,
        )
        assert profile.woba is None
        assert profile.fip is None


# ---------------------------------------------------------------------------
# Batch consistency
# ---------------------------------------------------------------------------


class TestBatchConsistency:
    def test_extract_matches_individual_computations(
        self, calc: SabermetricsCalculator, batting_df: pd.DataFrame, pitching_df: pd.DataFrame
    ):
        """Verify extract_features matches manual per-metric calls."""
        features = calc.extract_features(batting_df, pitching_df, "NYY")

        # Manually aggregate the NYY batting data
        nyy_bat = batting_df[batting_df["team"] == "NYY"]
        ab = float(nyy_bat["ab"].sum())
        h = float(nyy_bat["h"].sum())
        hr = float(nyy_bat["hr"].sum())
        bb = float(nyy_bat["bb"].sum())
        so = float(nyy_bat["so"].sum())
        hbp = float(nyy_bat["hbp"].sum())
        sf = float(nyy_bat["sf"].sum())
        doubles = float(nyy_bat["doubles"].sum())
        triples = float(nyy_bat["triples"].sum())
        singles = h - doubles - triples - hr

        manual_woba = calc.compute_woba(bb, hbp, singles, doubles, triples, hr, ab, sf)
        assert features["woba"] == pytest.approx(manual_woba, abs=1e-9)

        manual_babip = calc.compute_babip(h, hr, ab, so, sf)
        assert features["babip"] == pytest.approx(manual_babip, abs=1e-9)

    def test_custom_config_propagates(self, custom_calc: SabermetricsCalculator):
        """Custom config should affect all downstream calculations."""
        assert custom_calc.config.league_avg_woba == 0.300
        wrc = custom_calc.compute_wrc_plus(woba=0.300)
        assert wrc is not None
        assert wrc == pytest.approx(100.0, abs=0.01)
