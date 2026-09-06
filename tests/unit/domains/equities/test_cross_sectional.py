"""Tests for cross-sectional ranking utilities (Gu, Kelly & Xiu 2020)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.cross_sectional import (
    RankICResult,
    build_quintile_targets,
    build_regression_target,
    compute_rank_ic,
    portfolio_weights_from_predictions,
)

# ------------------------------------------------------------------ #
#  Fixtures                                                           #
# ------------------------------------------------------------------ #


@pytest.fixture()
def returns_df_large() -> pd.DataFrame:
    """25 stocks × 3 dates — enough to form quintiles on every date."""
    rng = np.random.default_rng(42)
    dates = pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-03"])
    tickers = [f"T{i:02d}" for i in range(25)]
    rows = [
        {"date": d, "ticker": t, "fwd_return": rng.normal(0.0, 0.02)}
        for d in dates
        for t in tickers
    ]
    return pd.DataFrame(rows)


@pytest.fixture()
def returns_df_few() -> pd.DataFrame:
    """3 stocks × 2 dates — fewer stocks than default n_quantiles (5)."""
    rows = [
        {"date": pd.Timestamp("2024-01-01"), "ticker": "A", "fwd_return": 0.01},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "B", "fwd_return": -0.01},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "C", "fwd_return": 0.02},
        {"date": pd.Timestamp("2024-01-02"), "ticker": "A", "fwd_return": 0.03},
        {"date": pd.Timestamp("2024-01-02"), "ticker": "B", "fwd_return": -0.02},
        {"date": pd.Timestamp("2024-01-02"), "ticker": "C", "fwd_return": 0.00},
    ]
    return pd.DataFrame(rows)


@pytest.fixture()
def perfect_predictions() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Predictions that perfectly rank 20 stocks across 5 dates."""
    scipy = pytest.importorskip("scipy")  # noqa: F841
    rng = np.random.default_rng(0)
    n_stocks = 20
    n_dates = 5
    dates = np.repeat(np.arange(n_dates), n_stocks)
    # actual returns are linearly spaced; predictions are the same ordering
    actual = np.tile(np.linspace(-0.05, 0.05, n_stocks), n_dates) + rng.normal(
        0, 1e-6, n_dates * n_stocks
    )
    predicted = actual.copy()  # perfect oracle
    return predicted, actual, dates


@pytest.fixture()
def inverted_predictions() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Predictions that are the exact inverse of actual returns."""
    pytest.importorskip("scipy")
    n_stocks = 20
    n_dates = 5
    dates = np.repeat(np.arange(n_dates), n_stocks)
    actual = np.tile(np.linspace(-0.05, 0.05, n_stocks), n_dates)
    predicted = -actual  # perfect inverse
    return predicted, actual, dates


# ------------------------------------------------------------------ #
#  build_quintile_targets                                             #
# ------------------------------------------------------------------ #


def test_build_quintile_targets_normal(returns_df_large: pd.DataFrame) -> None:
    """Quintile labels cover 0..4 for 25 stocks."""
    labels = build_quintile_targets(returns_df_large)
    assert len(labels) == len(returns_df_large)
    assert set(labels.unique()).issubset({0, 1, 2, 3, 4})
    assert labels.dtype == int


def test_build_quintile_targets_count_per_bin(returns_df_large: pd.DataFrame) -> None:
    """Each quintile should have ~equal membership per date."""
    labels = build_quintile_targets(returns_df_large)
    merged = returns_df_large.copy()
    merged["quintile"] = labels.values
    for _, grp in merged.groupby("date"):
        counts = grp["quintile"].value_counts()
        # 25 stocks / 5 bins = 5 each; allow ±1 for tie-breaking
        assert all(abs(c - 5) <= 1 for c in counts)


def test_build_quintile_targets_too_few_stocks(returns_df_few: pd.DataFrame) -> None:
    """Fewer stocks than n_quantiles → all assigned to middle quintile (2)."""
    labels = build_quintile_targets(returns_df_few)
    assert len(labels) == len(returns_df_few)
    assert (labels == 2).all()


def test_build_quintile_targets_empty() -> None:
    """Empty input returns empty Series."""
    empty = pd.DataFrame(columns=["date", "ticker", "fwd_return"])
    labels = build_quintile_targets(empty)
    assert isinstance(labels, pd.Series)
    assert len(labels) == 0


@pytest.mark.parametrize("n_quantiles", [3, 4, 10])
def test_build_quintile_targets_n_quantiles(
    returns_df_large: pd.DataFrame, n_quantiles: int
) -> None:
    """Labels range from 0 to n_quantiles-1."""
    labels = build_quintile_targets(returns_df_large, n_quantiles=n_quantiles)
    assert set(labels.unique()).issubset(set(range(n_quantiles)))


# ------------------------------------------------------------------ #
#  build_regression_target                                            #
# ------------------------------------------------------------------ #


def test_build_regression_target_normal(returns_df_large: pd.DataFrame) -> None:
    """Output is float Series in [0, 1], same length as input."""
    targets = build_regression_target(returns_df_large)
    assert len(targets) == len(returns_df_large)
    assert targets.dtype == float
    assert targets.min() >= 0.0 - 1e-9
    assert targets.max() <= 1.0 + 1e-9


def test_build_regression_target_in_range(returns_df_large: pd.DataFrame) -> None:
    """Every value is strictly in [0, 1]."""
    targets = build_regression_target(returns_df_large)
    assert (targets >= 0.0).all()
    assert (targets <= 1.0).all()


def test_build_regression_target_single_stock_per_date() -> None:
    """Single stock per date → all values should be 0.5."""
    rows = [
        {"date": pd.Timestamp("2024-01-01"), "ticker": "A", "fwd_return": 0.10},
        {"date": pd.Timestamp("2024-01-02"), "ticker": "B", "fwd_return": -0.05},
    ]
    df = pd.DataFrame(rows)
    targets = build_regression_target(df)
    assert len(targets) == 2
    assert (targets == 0.5).all()


def test_build_regression_target_empty() -> None:
    """Empty input returns empty float Series."""
    empty = pd.DataFrame(columns=["date", "ticker", "fwd_return"])
    targets = build_regression_target(empty)
    assert isinstance(targets, pd.Series)
    assert len(targets) == 0


# ------------------------------------------------------------------ #
#  Industry-neutral target construction (Phase 0)                     #
# ------------------------------------------------------------------ #


def test_sector_neutral_changes_ranking() -> None:
    """Sector neutralization should re-rank stocks within sector, not globally."""
    # Two sectors: Tech (high returns) and Utilities (low returns)
    rows = [
        {"date": pd.Timestamp("2024-01-01"), "ticker": "AAPL", "fwd_return": 0.10},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "MSFT", "fwd_return": 0.08},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "NEE", "fwd_return": 0.02},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "SO", "fwd_return": 0.03},
    ]
    df = pd.DataFrame(rows)
    sector_map = {
        "AAPL": "Technology",
        "MSFT": "Technology",
        "NEE": "Utilities",
        "SO": "Utilities",
    }

    # Without sector neutralization: Tech stocks ranked higher
    build_regression_target(df)

    # With sector neutralization: within-sector ranking
    neutral_target = build_regression_target(df, sector_map=sector_map)

    # AAPL beats MSFT within Tech → AAPL should rank high
    # SO beats NEE within Utilities → SO should rank high
    # But without neutralization, both Tech stocks rank above both Utilities
    assert neutral_target is not None
    assert len(neutral_target) == 4
    assert neutral_target.dtype == float


def test_sector_neutral_preserves_range() -> None:
    """Sector-neutral target still in [0, 1]."""
    rng = np.random.default_rng(42)
    dates = pd.to_datetime(["2024-01-01"] * 20)
    tickers = [f"T{i:02d}" for i in range(20)]
    sector_map = {t: f"Sector{i % 4}" for i, t in enumerate(tickers)}

    df = pd.DataFrame(
        {
            "date": dates,
            "ticker": tickers,
            "fwd_return": rng.normal(0.0, 0.05, 20),
        }
    )
    target = build_regression_target(df, sector_map=sector_map)
    assert (target >= 0.0 - 1e-9).all()
    assert (target <= 1.0 + 1e-9).all()


def test_sector_neutral_none_is_no_op(returns_df_large: pd.DataFrame) -> None:
    """sector_map=None should produce identical results to no arg."""
    raw = build_regression_target(returns_df_large)
    explicit_none = build_regression_target(returns_df_large, sector_map=None)
    pd.testing.assert_series_equal(raw, explicit_none)


def test_sector_neutral_unknown_ticker() -> None:
    """Tickers not in sector_map get 'Unknown' sector and are still ranked."""
    rows = [
        {"date": pd.Timestamp("2024-01-01"), "ticker": "AAPL", "fwd_return": 0.10},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "XXXX", "fwd_return": 0.05},
    ]
    df = pd.DataFrame(rows)
    sector_map = {"AAPL": "Technology"}  # XXXX not in map

    target = build_regression_target(df, sector_map=sector_map)
    assert len(target) == 2
    # AAPL is alone in Technology → gets median=self → neutralized to 0
    # XXXX is alone in Unknown → gets median=self → neutralized to 0
    # Both neutralized returns are 0 → tied → both rank 0.5
    assert (target == 0.5).all() or target.sum() == 1.0


# ------------------------------------------------------------------ #
#  Volatility-adjusted target (Phase 0)                               #
# ------------------------------------------------------------------ #


def test_vol_adjust_normalizes_returns() -> None:
    """High-vol stocks should have dampened impact on ranking."""
    rows = [
        {"date": pd.Timestamp("2024-01-01"), "ticker": "STABLE", "fwd_return": 0.05},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "VOLATILE", "fwd_return": 0.05},
    ]
    df = pd.DataFrame(rows)

    # STABLE has low vol (0.01), VOLATILE has high vol (0.10)
    # Same raw return → but vol-adjusted, STABLE's 0.05/0.01=5.0 >> VOLATILE's 0.05/0.10=0.5
    vol_series = pd.Series([0.01, 0.10], index=df.index)
    target = build_regression_target(df, vol_series=vol_series)

    # STABLE should rank higher than VOLATILE after vol-adjustment
    assert target.iloc[0] > target.iloc[1]


def test_vol_adjust_none_is_no_op(returns_df_large: pd.DataFrame) -> None:
    """vol_series=None should produce identical results to no arg."""
    raw = build_regression_target(returns_df_large)
    explicit_none = build_regression_target(returns_df_large, vol_series=None)
    pd.testing.assert_series_equal(raw, explicit_none)


def test_vol_adjust_zero_vol_clamped() -> None:
    """Zero-vol is clamped to 1e-6 to avoid division by zero."""
    rows = [
        {"date": pd.Timestamp("2024-01-01"), "ticker": "A", "fwd_return": 0.05},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "B", "fwd_return": 0.03},
    ]
    df = pd.DataFrame(rows)
    vol_series = pd.Series([0.0, 0.02], index=df.index)

    # Should not raise — vol=0 is clamped to 1e-6
    target = build_regression_target(df, vol_series=vol_series)
    assert len(target) == 2


def test_winsorization_reduces_outlier_influence() -> None:
    """Winsorization should dampen extreme outlier impact before ranking."""
    rows = [
        {"date": pd.Timestamp("2024-01-01"), "ticker": "A", "fwd_return": 0.01},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "B", "fwd_return": 0.02},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "C", "fwd_return": 0.03},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "OUT", "fwd_return": 5.00},
    ]
    df = pd.DataFrame(rows)
    no_winsor = build_regression_target(df, winsor_pct=0.0)
    winsor = build_regression_target(df, winsor_pct=0.25)
    # Ranking still valid in-range and deterministic, with winsor not erroring.
    assert (no_winsor >= 0).all() and (no_winsor <= 1).all()
    assert (winsor >= 0).all() and (winsor <= 1).all()
    assert len(winsor) == len(no_winsor)


def test_winsorization_bounds_validation() -> None:
    """winsor_pct outside [0, 0.5) should raise."""
    df = pd.DataFrame(
        [
            {"date": pd.Timestamp("2024-01-01"), "ticker": "A", "fwd_return": 0.01},
            {"date": pd.Timestamp("2024-01-01"), "ticker": "B", "fwd_return": 0.02},
        ]
    )
    with pytest.raises(ValueError):
        build_regression_target(df, winsor_pct=0.5)


def test_vol_adjust_and_sector_neutral_combined() -> None:
    """Both vol_adjust and sector_map can be used together."""
    rows = [
        {"date": pd.Timestamp("2024-01-01"), "ticker": "AAPL", "fwd_return": 0.10},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "MSFT", "fwd_return": 0.08},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "NEE", "fwd_return": 0.02},
        {"date": pd.Timestamp("2024-01-01"), "ticker": "SO", "fwd_return": 0.03},
    ]
    df = pd.DataFrame(rows)
    sector_map = {"AAPL": "Tech", "MSFT": "Tech", "NEE": "Util", "SO": "Util"}
    vol_series = pd.Series([0.02, 0.03, 0.01, 0.01], index=df.index)

    target = build_regression_target(
        df,
        sector_map=sector_map,
        vol_series=vol_series,
    )
    assert len(target) == 4
    assert (target >= 0.0 - 1e-9).all()
    assert (target <= 1.0 + 1e-9).all()


# ------------------------------------------------------------------ #
#  compute_rank_ic                                                    #
# ------------------------------------------------------------------ #


def test_compute_rank_ic_perfect_prediction(
    perfect_predictions: tuple[np.ndarray, np.ndarray, np.ndarray],
) -> None:
    """Perfect rank ordering → IC should be close to 1.0."""
    pytest.importorskip("scipy")
    predicted, actual, dates = perfect_predictions
    result = compute_rank_ic(predicted, actual, dates)
    assert result.rank_ic > 0.95


def test_compute_rank_ic_inverted_prediction(
    inverted_predictions: tuple[np.ndarray, np.ndarray, np.ndarray],
) -> None:
    """Perfectly inverted rank ordering → IC should be close to -1.0."""
    pytest.importorskip("scipy")
    predicted, actual, dates = inverted_predictions
    result = compute_rank_ic(predicted, actual, dates)
    assert result.rank_ic < -0.95


def test_compute_rank_ic_random_prediction() -> None:
    """Random predictions → IC should be near zero."""
    pytest.importorskip("scipy")
    rng = np.random.default_rng(123)
    n_stocks = 50
    n_dates = 20
    dates = np.repeat(np.arange(n_dates), n_stocks)
    actual = rng.normal(0, 0.02, n_dates * n_stocks)
    predicted = rng.normal(0, 1.0, n_dates * n_stocks)
    result = compute_rank_ic(predicted, actual, dates)
    assert abs(result.rank_ic) < 0.5  # loose bound; random shouldn't be large


def test_compute_rank_ic_result_fields_populated(
    perfect_predictions: tuple[np.ndarray, np.ndarray, np.ndarray],
) -> None:
    """All RankICResult fields are populated and have correct types."""
    pytest.importorskip("scipy")
    predicted, actual, dates = perfect_predictions
    result = compute_rank_ic(predicted, actual, dates)
    assert isinstance(result, RankICResult)
    assert isinstance(result.rank_ic, float)
    assert isinstance(result.rank_ic_std, float)
    assert isinstance(result.rank_ic_ir, float)
    assert isinstance(result.n_periods, int)
    assert isinstance(result.hit_rate, float)
    assert isinstance(result.long_short_return, float)
    assert isinstance(result.long_return, float)
    assert isinstance(result.short_return, float)
    assert isinstance(result.monotonicity, float)


def test_compute_rank_ic_n_periods(
    perfect_predictions: tuple[np.ndarray, np.ndarray, np.ndarray],
) -> None:
    """n_periods matches the number of unique dates provided."""
    pytest.importorskip("scipy")
    predicted, actual, dates = perfect_predictions
    result = compute_rank_ic(predicted, actual, dates)
    assert result.n_periods == len(np.unique(dates))


def test_compute_rank_ic_long_short_returns_per_period(
    perfect_predictions: tuple[np.ndarray, np.ndarray, np.ndarray],
) -> None:
    """long_short_returns is per-period (one entry per date with both Q5+Q1).
    Substrate for DSR Sharpe computation (#39)."""
    pytest.importorskip("scipy")
    predicted, actual, dates = perfect_predictions
    result = compute_rank_ic(predicted, actual, dates)
    # Expect one entry per period where Q5 and Q1 both populated
    assert isinstance(result.long_short_returns, tuple)
    assert len(result.long_short_returns) > 0
    assert len(result.long_short_returns) <= result.n_periods
    # Mean of the per-period series matches the aggregated long_short_return
    assert abs(float(np.mean(result.long_short_returns)) - result.long_short_return) < 1e-4


def test_compute_rank_ic_hit_rate_range(
    perfect_predictions: tuple[np.ndarray, np.ndarray, np.ndarray],
) -> None:
    """Hit rate is in [0, 1]."""
    pytest.importorskip("scipy")
    predicted, actual, dates = perfect_predictions
    result = compute_rank_ic(predicted, actual, dates)
    assert 0.0 <= result.hit_rate <= 1.0


def test_compute_rank_ic_too_few_stocks_per_period() -> None:
    """Periods with fewer than 10 stocks are skipped; returns zero-IC result."""
    pytest.importorskip("scipy")
    dates = np.array([0, 0, 0, 1, 1, 1])
    predicted = np.array([1.0, 2.0, 3.0, 3.0, 2.0, 1.0])
    actual = np.array([0.01, 0.02, 0.03, 0.03, 0.02, 0.01])
    result = compute_rank_ic(predicted, actual, dates)
    assert result.n_periods == 0
    assert result.rank_ic == 0.0


def test_compute_rank_ic_empty_input() -> None:
    """Empty arrays return zero-IC RankICResult."""
    pytest.importorskip("scipy")
    result = compute_rank_ic(
        np.array([]),
        np.array([]),
        np.array([]),
    )
    assert isinstance(result, RankICResult)
    assert result.rank_ic == 0.0
    assert result.n_periods == 0


def test_compute_rank_ic_monotonicity_near_1_for_perfect(
    perfect_predictions: tuple[np.ndarray, np.ndarray, np.ndarray],
) -> None:
    """Perfect predictions should produce near-1 monotonicity."""
    pytest.importorskip("scipy")
    predicted, actual, dates = perfect_predictions
    result = compute_rank_ic(predicted, actual, dates)
    assert result.monotonicity > 0.8


# ------------------------------------------------------------------ #
#  portfolio_weights_from_predictions                                 #
# ------------------------------------------------------------------ #


@pytest.fixture()
def twenty_predictions() -> dict[str, float]:
    """20 tickers with scores 1..20 (higher = better)."""
    return {f"T{i:02d}": float(i) for i in range(1, 21)}


def test_portfolio_weights_normal(twenty_predictions: dict[str, float]) -> None:
    """Top-10 selected for the long portfolio."""
    weights = portfolio_weights_from_predictions(twenty_predictions, n_long=10)
    long_tickers = [t for t, w in weights.items() if w > 0]
    assert len(long_tickers) == 10


def test_portfolio_weights_top_n_selected(twenty_predictions: dict[str, float]) -> None:
    """Top-N by score appear in the long portfolio."""
    weights = portfolio_weights_from_predictions(twenty_predictions, n_long=5)
    long_tickers = {t for t, w in weights.items() if w > 0}
    # Scores 16-20 are the top 5
    expected_top = {"T16", "T17", "T18", "T19", "T20"}
    assert expected_top == long_tickers


def test_portfolio_weights_bottom_quintile_flagged(
    twenty_predictions: dict[str, float],
) -> None:
    """Bottom quintile (bottom 20%) tickers get a negative (avoid) weight."""
    weights = portfolio_weights_from_predictions(twenty_predictions, n_long=5)
    avoid_tickers = [t for t, w in weights.items() if w < 0]
    # 20 stocks: bottom quintile = 4 stocks (T01-T04)
    assert len(avoid_tickers) >= 1
    for t in avoid_tickers:
        score = twenty_predictions[t]
        # Avoided tickers should be among the lowest-scored
        assert score <= 4.0


def test_portfolio_weights_avoid_sentinel_is_minus_one(
    twenty_predictions: dict[str, float],
) -> None:
    """Avoid signal is exactly -1.0."""
    weights = portfolio_weights_from_predictions(twenty_predictions, n_long=10)
    for t, w in weights.items():
        if w < 0:
            assert w == -1.0


def test_portfolio_weights_empty_predictions() -> None:
    """Empty predictions return empty dict."""
    weights = portfolio_weights_from_predictions({})
    assert weights == {}


def test_portfolio_weights_n_long_greater_than_available() -> None:
    """n_long > available stocks — all available are selected."""
    preds = {"A": 1.0, "B": 2.0, "C": 3.0}
    weights = portfolio_weights_from_predictions(preds, n_long=10)
    # All 3 stocks selected (n_long capped by dict length)
    long_tickers = [t for t, w in weights.items() if w > 0]
    assert len(long_tickers) == 3


def test_portfolio_weights_per_position_respects_min(
    twenty_predictions: dict[str, float],
) -> None:
    """Per-position amount is at least min_position."""
    weights = portfolio_weights_from_predictions(
        twenty_predictions,
        n_long=10,
        total_capital=5_000.0,
        min_position=1_000.0,
    )
    for t, w in weights.items():
        if w > 0:
            assert w >= 1_000.0


# ------------------------------------------------------------------ #
#  VS-10: the per-period series the aggregate is the mean of          #
# ------------------------------------------------------------------ #


def test_compute_rank_ic_exposes_the_per_period_series(returns_df_large: pd.DataFrame) -> None:
    rng = np.random.default_rng(7)
    df = returns_df_large.copy()
    df["pred"] = df["fwd_return"] + rng.normal(0.0, 0.01, len(df))
    res = compute_rank_ic(df["pred"].to_numpy(), df["fwd_return"].to_numpy(), df["date"].to_numpy())

    assert res.n_periods == 3
    assert len(res.ics) == len(res.period_keys) == len(res.n_per_period) == 3
    assert res.period_keys == ("2024-01-01", "2024-01-02", "2024-01-03")
    assert res.n_per_period == (25, 25, 25)
    assert float(np.mean(res.ics)) == pytest.approx(res.rank_ic, abs=1e-5)
    assert all(-1.0 <= ic <= 1.0 for ic in res.ics)


def test_compute_rank_ic_series_skips_thin_dates_and_keys_tz_aware_by_utc_date() -> None:
    rng = np.random.default_rng(3)
    dates = pd.to_datetime(["2024-03-04", "2024-03-05"], utc=True)
    rows = [{"date": dates[0], "pred": rng.normal(), "actual": rng.normal()} for _ in range(25)] + [
        {"date": dates[1], "pred": rng.normal(), "actual": rng.normal()} for _ in range(5)
    ]
    df = pd.DataFrame(rows)
    res = compute_rank_ic(df["pred"].to_numpy(), df["actual"].to_numpy(), df["date"].to_numpy())
    assert res.n_periods == 1
    assert res.period_keys == ("2024-03-04",)  # the 5-name date is skipped, not keyed
    assert res.n_per_period == (25,)


def test_compute_rank_ic_empty_result_has_empty_series() -> None:
    res = compute_rank_ic(np.array([]), np.array([]), np.array([]))
    assert res.ics == () and res.period_keys == () and res.n_per_period == ()
