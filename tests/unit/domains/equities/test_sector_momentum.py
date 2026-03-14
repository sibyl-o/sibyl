"""Tests for sector momentum model."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.sector_momentum import (
    SectorMomentumConfig,
    SectorMomentumModel,
    SectorMomentumSignal,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SECTORS = ("XLF", "XLK", "XLE", "XLV", "XLU", "XLI", "XLC", "XLY", "XLP", "XLRE", "XLB")


def _make_sector_returns(
    n_days: int = 252,
    seed: int = 42,
) -> dict[str, pd.Series]:
    """Generate realistic daily sector returns with distinct drift per sector.

    Each sector gets a different annualised drift so that rankings are
    deterministic across lookback windows.
    """
    rng = np.random.RandomState(seed)
    # Annualised drifts deliberately spread out so ranking is clear
    drifts = np.linspace(-0.10, 0.30, len(_SECTORS))
    daily_vol = 0.015
    idx = pd.bdate_range("2025-01-02", periods=n_days, freq="B")

    result: dict[str, pd.Series] = {}
    for i, sector in enumerate(_SECTORS):
        daily_drift = drifts[i] / 252
        rets = rng.normal(daily_drift, daily_vol, size=n_days)
        result[sector] = pd.Series(rets, index=idx, name=sector)
    return result


def _make_sector_df(n_days: int = 252, seed: int = 42) -> pd.DataFrame:
    """Same as _make_sector_returns but as a DataFrame."""
    d = _make_sector_returns(n_days, seed)
    return pd.DataFrame(d)


# ---------------------------------------------------------------------------
# TestConfig
# ---------------------------------------------------------------------------
class TestConfig:
    def test_defaults(self):
        cfg = SectorMomentumConfig()
        assert cfg.lookback_months == (1, 3, 6, 12)
        assert cfg.n_long == 3
        assert cfg.n_short == 3
        assert cfg.rebalance_freq == "monthly"
        assert cfg.momentum_weights == (0.4, 0.3, 0.2, 0.1)
        assert cfg.skip_last_month is True

    def test_custom_values(self):
        cfg = SectorMomentumConfig(
            lookback_months=(3, 6),
            n_long=2,
            n_short=2,
            rebalance_freq="weekly",
            momentum_weights=(0.6, 0.4),
            skip_last_month=False,
        )
        assert cfg.lookback_months == (3, 6)
        assert cfg.n_long == 2
        assert cfg.n_short == 2
        assert cfg.rebalance_freq == "weekly"
        assert cfg.momentum_weights == (0.6, 0.4)
        assert cfg.skip_last_month is False

    def test_frozen(self):
        cfg = SectorMomentumConfig()
        with pytest.raises(AttributeError):
            cfg.n_long = 5  # type: ignore[misc]

    def test_weights_length_mismatch(self):
        with pytest.raises(ValueError, match="momentum_weights length"):
            SectorMomentumConfig(
                lookback_months=(1, 3, 6),
                momentum_weights=(0.5, 0.5),
            )

    def test_weights_length_match(self):
        cfg = SectorMomentumConfig(
            lookback_months=(1, 3),
            momentum_weights=(0.7, 0.3),
        )
        assert len(cfg.lookback_months) == len(cfg.momentum_weights)


# ---------------------------------------------------------------------------
# TestSignal
# ---------------------------------------------------------------------------
class TestSignal:
    def test_creation_defaults(self):
        sig = SectorMomentumSignal()
        assert sig.sector_ranks == {}
        assert sig.long_sectors == []
        assert sig.short_sectors == []
        assert sig.momentum_scores == {}
        assert sig.cross_sectional_z == {}
        assert sig.lookback_returns == {}

    def test_creation_with_values(self):
        sig = SectorMomentumSignal(
            sector_ranks={"XLK": 1, "XLF": 2},
            long_sectors=["XLK"],
            short_sectors=["XLF"],
            momentum_scores={"XLK": 0.15, "XLF": -0.05},
            cross_sectional_z={"XLK": 1.0, "XLF": -1.0},
            lookback_returns={"XLK": {1: 0.05, 3: 0.10}},
        )
        assert sig.sector_ranks["XLK"] == 1
        assert sig.long_sectors == ["XLK"]
        assert len(sig.lookback_returns["XLK"]) == 2

    def test_mutable(self):
        sig = SectorMomentumSignal()
        sig.long_sectors = ["XLK", "XLV"]
        assert sig.long_sectors == ["XLK", "XLV"]


# ---------------------------------------------------------------------------
# TestComputeSignals
# ---------------------------------------------------------------------------
class TestComputeSignals:
    @pytest.fixture()
    def model(self) -> SectorMomentumModel:
        return SectorMomentumModel()

    @pytest.fixture()
    def sector_returns(self) -> dict[str, pd.Series]:
        return _make_sector_returns()

    def test_basic_ranking(self, model: SectorMomentumModel, sector_returns):
        sig = model.compute_signals(sector_returns)
        assert len(sig.sector_ranks) == len(_SECTORS)
        assert set(sig.sector_ranks.values()) == set(range(1, len(_SECTORS) + 1))

    def test_n_long_n_short(self, model: SectorMomentumModel, sector_returns):
        sig = model.compute_signals(sector_returns)
        assert len(sig.long_sectors) == 3
        assert len(sig.short_sectors) == 3
        # Long and short should not overlap
        assert not set(sig.long_sectors) & set(sig.short_sectors)

    def test_long_are_top_ranked(self, model: SectorMomentumModel, sector_returns):
        sig = model.compute_signals(sector_returns)
        for s in sig.long_sectors:
            assert sig.sector_ranks[s] <= model.config.n_long

    def test_short_are_bottom_ranked(self, model: SectorMomentumModel, sector_returns):
        sig = model.compute_signals(sector_returns)
        n = len(_SECTORS)
        for s in sig.short_sectors:
            assert sig.sector_ranks[s] > n - model.config.n_short

    def test_skip_last_month_effect(self, sector_returns):
        model_skip = SectorMomentumModel(SectorMomentumConfig(skip_last_month=True))
        model_no_skip = SectorMomentumModel(SectorMomentumConfig(skip_last_month=False))
        sig_skip = model_skip.compute_signals(sector_returns)
        sig_no_skip = model_no_skip.compute_signals(sector_returns)
        # Scores should differ because the window is different
        for s in _SECTORS:
            if sig_skip.momentum_scores[s] != 0.0 and sig_no_skip.momentum_scores[s] != 0.0:
                # At least some sectors should have different scores
                pass
        # Verify at least one sector differs
        diffs = [
            abs(sig_skip.momentum_scores[s] - sig_no_skip.momentum_scores[s])
            for s in _SECTORS
        ]
        assert max(diffs) > 1e-6

    def test_single_lookback(self):
        cfg = SectorMomentumConfig(
            lookback_months=(6,),
            momentum_weights=(1.0,),
            n_long=2,
            n_short=2,
        )
        model = SectorMomentumModel(cfg)
        returns = _make_sector_returns()
        sig = model.compute_signals(returns)
        assert len(sig.long_sectors) == 2
        assert len(sig.short_sectors) == 2
        # All lookback_returns dicts should have exactly one key
        for sector_lb in sig.lookback_returns.values():
            assert list(sector_lb.keys()) == [6]

    def test_dataframe_input(self, model: SectorMomentumModel):
        df = _make_sector_df()
        sig = model.compute_signals(df)
        assert len(sig.sector_ranks) == len(_SECTORS)
        assert len(sig.long_sectors) == 3

    def test_dict_input(self, model: SectorMomentumModel, sector_returns):
        sig = model.compute_signals(sector_returns)
        assert len(sig.sector_ranks) == len(_SECTORS)

    def test_empty_input(self, model: SectorMomentumModel):
        sig = model.compute_signals({})
        assert sig.sector_ranks == {}
        assert sig.long_sectors == []

    def test_lookback_returns_populated(self, model: SectorMomentumModel, sector_returns):
        sig = model.compute_signals(sector_returns)
        for sector in _SECTORS:
            assert sector in sig.lookback_returns
            for m in model.config.lookback_months:
                assert m in sig.lookback_returns[sector]

    def test_momentum_scores_populated(self, model: SectorMomentumModel, sector_returns):
        sig = model.compute_signals(sector_returns)
        assert len(sig.momentum_scores) == len(_SECTORS)
        for score in sig.momentum_scores.values():
            assert isinstance(score, float)


# ---------------------------------------------------------------------------
# TestTrailingReturn
# ---------------------------------------------------------------------------
class TestTrailingReturn:
    @pytest.fixture()
    def model(self) -> SectorMomentumModel:
        return SectorMomentumModel(SectorMomentumConfig(skip_last_month=False))

    def test_positive_returns(self, model: SectorMomentumModel):
        rets = pd.Series([0.01] * 63)  # 3 months of 1% daily
        val = model._compute_trailing_return(rets, months=3)
        expected = (1.01 ** 63) - 1
        assert abs(val - expected) < 1e-8

    def test_zero_returns(self, model: SectorMomentumModel):
        rets = pd.Series([0.0] * 100)
        val = model._compute_trailing_return(rets, months=1)
        assert abs(val) < 1e-10

    def test_insufficient_data(self, model: SectorMomentumModel):
        rets = pd.Series([0.01] * 5)
        val = model._compute_trailing_return(rets, months=12)
        # Should still compute something with available data
        assert isinstance(val, float)

    def test_empty_series(self, model: SectorMomentumModel):
        rets = pd.Series([], dtype=float)
        val = model._compute_trailing_return(rets, months=1)
        assert val == 0.0

    def test_skip_last_month(self):
        model = SectorMomentumModel(SectorMomentumConfig(skip_last_month=True))
        # 63 days = 3 months; with skip=21 we need 63+21=84 days
        rets = pd.Series([0.01] * 84)
        val = model._compute_trailing_return(rets, months=3)
        # Should compute over days [0:63] not [21:84]
        expected = (1.01 ** 63) - 1
        assert abs(val - expected) < 1e-8


# ---------------------------------------------------------------------------
# TestCompositeScore
# ---------------------------------------------------------------------------
class TestCompositeScore:
    @pytest.fixture()
    def model(self) -> SectorMomentumModel:
        return SectorMomentumModel()

    def test_weighted_sum(self, model: SectorMomentumModel):
        lb_returns = {1: 0.05, 3: 0.10, 6: 0.20, 12: 0.30}
        score = model._compute_composite_score(lb_returns)
        expected = 0.4 * 0.05 + 0.3 * 0.10 + 0.2 * 0.20 + 0.1 * 0.30
        assert abs(score - expected) < 1e-10

    def test_all_zeros(self, model: SectorMomentumModel):
        lb_returns = {1: 0.0, 3: 0.0, 6: 0.0, 12: 0.0}
        assert model._compute_composite_score(lb_returns) == 0.0

    def test_negative_returns(self, model: SectorMomentumModel):
        lb_returns = {1: -0.05, 3: -0.10, 6: -0.15, 12: -0.20}
        score = model._compute_composite_score(lb_returns)
        assert score < 0.0


# ---------------------------------------------------------------------------
# TestRankSectors
# ---------------------------------------------------------------------------
class TestRankSectors:
    @pytest.fixture()
    def model(self) -> SectorMomentumModel:
        return SectorMomentumModel()

    def test_basic_ranking(self, model: SectorMomentumModel):
        scores = {"A": 0.3, "B": 0.1, "C": 0.2}
        ranks = model._rank_sectors(scores)
        assert ranks == {"A": 1, "C": 2, "B": 3}

    def test_single_sector(self, model: SectorMomentumModel):
        ranks = model._rank_sectors({"XLK": 0.05})
        assert ranks == {"XLK": 1}

    def test_negative_scores(self, model: SectorMomentumModel):
        scores = {"A": -0.1, "B": -0.3, "C": 0.0}
        ranks = model._rank_sectors(scores)
        assert ranks["C"] == 1
        assert ranks["A"] == 2
        assert ranks["B"] == 3


# ---------------------------------------------------------------------------
# TestZScore
# ---------------------------------------------------------------------------
class TestZScore:
    @pytest.fixture()
    def model(self) -> SectorMomentumModel:
        return SectorMomentumModel()

    def test_z_scores_sum_to_zero(self, model: SectorMomentumModel):
        scores = {"A": 0.1, "B": 0.2, "C": 0.3, "D": 0.4}
        z = model._compute_zscore(scores)
        assert abs(sum(z.values())) < 1e-10

    def test_z_scores_unit_std(self, model: SectorMomentumModel):
        scores = {"A": 0.1, "B": 0.2, "C": 0.3, "D": 0.4}
        z = model._compute_zscore(scores)
        z_vals = np.array(list(z.values()))
        assert abs(np.std(z_vals, ddof=0) - 1.0) < 1e-10

    def test_identical_scores(self, model: SectorMomentumModel):
        scores = {"A": 0.1, "B": 0.1, "C": 0.1}
        z = model._compute_zscore(scores)
        for v in z.values():
            assert v == 0.0

    def test_empty_scores(self, model: SectorMomentumModel):
        z = model._compute_zscore({})
        assert z == {}
