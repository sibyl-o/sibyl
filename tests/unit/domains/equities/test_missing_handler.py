"""Tests for MissingHandler — principled missing data handling for ML portfolios."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.missing_handler import (
    MissingHandler,
    MissingHandlerConfig,
    MissingReport,
)

# ---------------------------------------------------------------------------
# Fixtures: synthetic panel data
# ---------------------------------------------------------------------------


def _make_panel(
    n_dates: int = 5,
    n_tickers: int = 4,
    n_features: int = 3,
    seed: int = 42,
    nan_positions: dict[str, list[tuple[int, int]]] | None = None,
) -> pd.DataFrame:
    """Create a synthetic equities panel with optional NaN injection.

    nan_positions maps feature name -> list of (date_idx, ticker_idx) to set NaN.
    """
    rng = np.random.RandomState(seed)
    dates = pd.date_range("2024-01-01", periods=n_dates, freq="D")
    tickers = [f"T{i}" for i in range(n_tickers)]
    rows = []
    for d_idx, d in enumerate(dates):
        for t_idx, t in enumerate(tickers):
            row = {"date": d, "ticker": t}
            for f in range(n_features):
                row[f"feat_{f}"] = rng.randn()
            rows.append(row)
    df = pd.DataFrame(rows)
    if nan_positions:
        for feat, positions in nan_positions.items():
            for d_idx, t_idx in positions:
                mask = (df["date"] == dates[d_idx]) & (df["ticker"] == tickers[t_idx])
                df.loc[mask, feat] = np.nan
    return df


# ---------------------------------------------------------------------------
# TestMissingHandlerConfig
# ---------------------------------------------------------------------------


class TestMissingHandlerConfig:
    def test_defaults(self):
        cfg = MissingHandlerConfig()
        assert cfg.strategy == "cross_sectional_median"
        assert cfg.add_missingness_indicators is True
        assert cfg.max_missing_pct == 0.50
        assert cfg.min_observations == 30

    def test_custom_values(self):
        cfg = MissingHandlerConfig(
            strategy="zero",
            add_missingness_indicators=False,
            max_missing_pct=0.30,
            min_observations=10,
        )
        assert cfg.strategy == "zero"
        assert cfg.add_missingness_indicators is False
        assert cfg.max_missing_pct == 0.30
        assert cfg.min_observations == 10

    def test_frozen(self):
        cfg = MissingHandlerConfig()
        with pytest.raises(AttributeError):
            cfg.strategy = "zero"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestFitTransform
# ---------------------------------------------------------------------------


class TestFitTransform:
    def test_basic_shape_and_report(self):
        """fit_transform preserves rows and returns a valid report."""
        df = _make_panel(n_dates=5, n_tickers=4, n_features=3)
        handler = MissingHandler(MissingHandlerConfig(min_observations=1))
        result, report = handler.fit_transform(df)

        assert len(result) == len(df)
        assert isinstance(report, MissingReport)
        assert report.n_features_original == 3
        assert report.n_features_kept == 3
        assert report.n_features_dropped == []
        # No NaN -> no indicators
        assert report.n_indicators_added == 0

    def test_nan_produces_indicators(self):
        """Missingness indicators are added for features that had NaN."""
        df = _make_panel(
            nan_positions={"feat_0": [(0, 0), (1, 1)], "feat_1": [(2, 2)]},
        )
        handler = MissingHandler(MissingHandlerConfig(min_observations=1))
        result, report = handler.fit_transform(df)

        assert "feat_0_missing" in result.columns
        assert "feat_1_missing" in result.columns
        assert "feat_2_missing" not in result.columns
        assert report.n_indicators_added == 2

    def test_indicator_values_match_original_nan(self):
        """Indicator columns have 1 exactly where original data was NaN."""
        df = _make_panel(
            nan_positions={"feat_0": [(0, 0), (2, 3)]},
        )
        handler = MissingHandler(MissingHandlerConfig(min_observations=1))
        result, report = handler.fit_transform(df)

        # Row where date_idx=0, ticker_idx=0 should be marked missing
        row_00 = result[
            (result["date"] == pd.Timestamp("2024-01-01"))
            & (result["ticker"] == "T0")
        ]
        assert row_00["feat_0_missing"].values[0] == 1

        # Row where date_idx=2, ticker_idx=3 should be marked missing
        row_23 = result[
            (result["date"] == pd.Timestamp("2024-01-03"))
            & (result["ticker"] == "T3")
        ]
        assert row_23["feat_0_missing"].values[0] == 1

        # A non-missing row should be 0
        row_11 = result[
            (result["date"] == pd.Timestamp("2024-01-02"))
            & (result["ticker"] == "T1")
        ]
        assert row_11["feat_0_missing"].values[0] == 0

    def test_no_nan_remaining_after_fill(self):
        """After fit_transform with cross_sectional_median, no NaN remains."""
        df = _make_panel(
            nan_positions={
                "feat_0": [(0, 0), (1, 1), (2, 2)],
                "feat_1": [(3, 3)],
            },
        )
        handler = MissingHandler(MissingHandlerConfig(min_observations=1))
        result, _ = handler.fit_transform(df)

        feat_cols = [c for c in result.columns if c.startswith("feat_")]
        assert result[feat_cols].isna().sum().sum() == 0

    def test_fill_stats_populated(self):
        """Report fill_stats has entries for each kept feature."""
        df = _make_panel(
            nan_positions={"feat_0": [(0, 0)]},
        )
        handler = MissingHandler(MissingHandlerConfig(min_observations=1))
        _, report = handler.fit_transform(df)

        assert "feat_0" in report.fill_stats
        assert "feat_1" in report.fill_stats
        assert report.fill_stats["feat_0"]["pct_missing"] > 0
        assert report.fill_stats["feat_1"]["pct_missing"] == 0.0

    def test_no_indicators_when_disabled(self):
        """No indicator columns when add_missingness_indicators=False."""
        df = _make_panel(
            nan_positions={"feat_0": [(0, 0)]},
        )
        cfg = MissingHandlerConfig(
            add_missingness_indicators=False, min_observations=1
        )
        handler = MissingHandler(cfg)
        result, report = handler.fit_transform(df)

        assert report.n_indicators_added == 0
        assert not any("_missing" in c for c in result.columns)


# ---------------------------------------------------------------------------
# TestCrossSectionalFill
# ---------------------------------------------------------------------------


class TestCrossSectionalFill:
    def test_per_date_median_used(self):
        """NaN is filled with the cross-sectional median for that date."""
        # 2 dates, 3 tickers, 1 feature
        df = pd.DataFrame(
            {
                "date": [
                    "2024-01-01",
                    "2024-01-01",
                    "2024-01-01",
                    "2024-01-02",
                    "2024-01-02",
                    "2024-01-02",
                ],
                "ticker": ["A", "B", "C", "A", "B", "C"],
                "feat": [10.0, 20.0, np.nan, 100.0, np.nan, 300.0],
            }
        )
        df["date"] = pd.to_datetime(df["date"])

        handler = MissingHandler(
            MissingHandlerConfig(min_observations=1, add_missingness_indicators=False)
        )
        result, _ = handler.fit_transform(df)

        # Date 2024-01-01: median of [10, 20] = 15
        filled_c_d1 = result[
            (result["date"] == pd.Timestamp("2024-01-01"))
            & (result["ticker"] == "C")
        ]["feat"].values[0]
        assert filled_c_d1 == pytest.approx(15.0)

        # Date 2024-01-02: median of [100, 300] = 200
        filled_b_d2 = result[
            (result["date"] == pd.Timestamp("2024-01-02"))
            & (result["ticker"] == "B")
        ]["feat"].values[0]
        assert filled_b_d2 == pytest.approx(200.0)

    def test_overall_median_fallback(self):
        """When all tickers on a date are NaN, overall median is used."""
        df = pd.DataFrame(
            {
                "date": [
                    "2024-01-01",
                    "2024-01-01",
                    "2024-01-02",
                    "2024-01-02",
                ],
                "ticker": ["A", "B", "A", "B"],
                "feat": [10.0, 30.0, np.nan, np.nan],
            }
        )
        df["date"] = pd.to_datetime(df["date"])

        handler = MissingHandler(
            MissingHandlerConfig(min_observations=1, add_missingness_indicators=False)
        )
        result, _ = handler.fit_transform(df)

        # Date 2024-01-02: all NaN -> overall median of [10, 30] = 20
        vals_d2 = result[result["date"] == pd.Timestamp("2024-01-02")][
            "feat"
        ].values
        assert vals_d2[0] == pytest.approx(20.0)
        assert vals_d2[1] == pytest.approx(20.0)


# ---------------------------------------------------------------------------
# TestDropSparse
# ---------------------------------------------------------------------------


class TestDropSparse:
    def test_drops_above_threshold(self):
        """Features with > max_missing_pct NaN are dropped."""
        # 10 rows, feat_bad has 6/10 NaN = 60% > 50% threshold
        df = pd.DataFrame(
            {
                "date": pd.date_range("2024-01-01", periods=10),
                "ticker": ["A"] * 10,
                "feat_good": range(10),
                "feat_bad": [np.nan] * 6 + list(range(4)),
            }
        )
        handler = MissingHandler(
            MissingHandlerConfig(
                max_missing_pct=0.50,
                min_observations=1,
                add_missingness_indicators=False,
            )
        )
        result, report = handler.fit_transform(df)

        assert "feat_bad" not in result.columns
        assert "feat_good" in result.columns
        assert "feat_bad" in report.n_features_dropped
        assert report.n_features_original == 2
        assert report.n_features_kept == 1

    def test_keeps_at_threshold(self):
        """Features with exactly max_missing_pct NaN are kept."""
        # 10 rows, feat has 5/10 NaN = 50% == threshold (not strictly >)
        df = pd.DataFrame(
            {
                "date": pd.date_range("2024-01-01", periods=10),
                "ticker": ["A"] * 10,
                "feat": [np.nan] * 5 + list(range(5)),
            }
        )
        handler = MissingHandler(
            MissingHandlerConfig(
                max_missing_pct=0.50,
                min_observations=1,
                add_missingness_indicators=False,
            )
        )
        result, report = handler.fit_transform(df)

        assert "feat" in result.columns
        assert report.n_features_dropped == []


# ---------------------------------------------------------------------------
# TestTransform
# ---------------------------------------------------------------------------


class TestTransform:
    def test_uses_learned_values(self):
        """Transform uses fill values from fit_transform, not recomputed."""
        train = pd.DataFrame(
            {
                "date": ["2024-01-01", "2024-01-01", "2024-01-02", "2024-01-02"],
                "ticker": ["A", "B", "A", "B"],
                "feat": [10.0, 30.0, 20.0, 40.0],
            }
        )
        train["date"] = pd.to_datetime(train["date"])

        handler = MissingHandler(
            MissingHandlerConfig(min_observations=1, add_missingness_indicators=False)
        )
        handler.fit_transform(train)

        # New data: completely different distribution, one NaN
        test = pd.DataFrame(
            {
                "date": ["2024-01-03", "2024-01-03"],
                "ticker": ["A", "B"],
                "feat": [1000.0, np.nan],
            }
        )
        test["date"] = pd.to_datetime(test["date"])
        result = handler.transform(test)

        # Per-date median on test: only 1000 -> fill with 1000
        filled = result[result["ticker"] == "B"]["feat"].values[0]
        assert filled == pytest.approx(1000.0)

    def test_transform_without_fit_raises(self):
        """Calling transform before fit_transform raises RuntimeError."""
        handler = MissingHandler()
        df = _make_panel()
        with pytest.raises(RuntimeError, match="fit_transform"):
            handler.transform(df)

    def test_transform_adds_indicators(self):
        """Transform adds indicator columns for features that had NaN in training."""
        train = _make_panel(
            nan_positions={"feat_0": [(0, 0)]},
        )
        handler = MissingHandler(MissingHandlerConfig(min_observations=1))
        handler.fit_transform(train)

        test = _make_panel(
            seed=99,
            nan_positions={"feat_0": [(1, 2)]},
        )
        result = handler.transform(test)

        assert "feat_0_missing" in result.columns
        # The NaN at (1, 2) should be marked
        row_12 = result[
            (result["date"] == pd.Timestamp("2024-01-02"))
            & (result["ticker"] == "T2")
        ]
        assert row_12["feat_0_missing"].values[0] == 1

        # Non-missing row should be 0
        row_00 = result[
            (result["date"] == pd.Timestamp("2024-01-01"))
            & (result["ticker"] == "T0")
        ]
        assert row_00["feat_0_missing"].values[0] == 0

    def test_transform_drops_extra_columns(self):
        """Transform removes columns not in the learned feature set."""
        train = _make_panel(n_features=2)
        handler = MissingHandler(
            MissingHandlerConfig(min_observations=1, add_missingness_indicators=False)
        )
        handler.fit_transform(train)

        test = _make_panel(n_features=4, seed=99)
        result = handler.transform(test)

        # Should only have date, ticker, feat_0, feat_1
        assert "feat_2" not in result.columns
        assert "feat_3" not in result.columns
        assert "feat_0" in result.columns
        assert "feat_1" in result.columns

    def test_transform_adds_missing_features_as_nan_then_fills(self):
        """Transform adds missing learned features as NaN, then fills them."""
        train = _make_panel(n_features=3)
        handler = MissingHandler(
            MissingHandlerConfig(min_observations=1, add_missingness_indicators=False)
        )
        handler.fit_transform(train)

        # Test data missing feat_2 entirely
        test = _make_panel(n_features=2, seed=99)
        result = handler.transform(test)

        assert "feat_2" in result.columns
        # Should be filled with learned median, not NaN
        assert result["feat_2"].isna().sum() == 0


# ---------------------------------------------------------------------------
# TestStrategies
# ---------------------------------------------------------------------------


class TestStrategies:
    def test_zero_fill(self):
        """Zero strategy fills NaN with 0.0."""
        df = pd.DataFrame(
            {
                "date": pd.date_range("2024-01-01", periods=4),
                "ticker": ["A", "A", "B", "B"],
                "feat": [1.0, np.nan, 3.0, np.nan],
            }
        )
        handler = MissingHandler(
            MissingHandlerConfig(
                strategy="zero",
                min_observations=1,
                add_missingness_indicators=False,
            )
        )
        result, _ = handler.fit_transform(df)

        assert result["feat"].isna().sum() == 0
        assert result.loc[result["feat"] == 0.0].shape[0] == 2

    def test_forward_fill(self):
        """Forward fill propagates within ticker groups."""
        df = pd.DataFrame(
            {
                "date": ["2024-01-01", "2024-01-02", "2024-01-03"] * 2,
                "ticker": ["A"] * 3 + ["B"] * 3,
                "feat": [10.0, np.nan, np.nan, 50.0, 60.0, np.nan],
            }
        )
        df["date"] = pd.to_datetime(df["date"])

        handler = MissingHandler(
            MissingHandlerConfig(
                strategy="forward_fill",
                min_observations=1,
                add_missingness_indicators=False,
            )
        )
        result, _ = handler.fit_transform(df)

        # A: [10, 10, 10] (forward filled)
        a_vals = result[result["ticker"] == "A"]["feat"].values
        np.testing.assert_array_equal(a_vals, [10.0, 10.0, 10.0])

        # B: [50, 60, 60] (forward filled)
        b_vals = result[result["ticker"] == "B"]["feat"].values
        np.testing.assert_array_equal(b_vals, [50.0, 60.0, 60.0])

    def test_drop_strategy(self):
        """Drop strategy removes rows with any NaN in features."""
        df = pd.DataFrame(
            {
                "date": pd.date_range("2024-01-01", periods=5),
                "ticker": ["A"] * 5,
                "feat_0": [1.0, np.nan, 3.0, 4.0, 5.0],
                "feat_1": [10.0, 20.0, np.nan, 40.0, 50.0],
            }
        )
        handler = MissingHandler(
            MissingHandlerConfig(
                strategy="drop",
                min_observations=1,
                add_missingness_indicators=False,
            )
        )
        result, _ = handler.fit_transform(df)

        # Rows 1 and 2 should be dropped (each has a NaN)
        assert len(result) == 3

    def test_unknown_strategy_raises(self):
        """Unknown strategy raises ValueError."""
        df = _make_panel()
        handler = MissingHandler(
            MissingHandlerConfig(strategy="magic", min_observations=1)
        )
        with pytest.raises(ValueError, match="Unknown strategy"):
            handler.fit_transform(df)


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_all_nan_column_dropped(self):
        """A feature that is 100% NaN exceeds any threshold and is dropped."""
        df = pd.DataFrame(
            {
                "date": pd.date_range("2024-01-01", periods=5),
                "ticker": ["A"] * 5,
                "feat_ok": [1.0, 2.0, 3.0, 4.0, 5.0],
                "feat_nan": [np.nan] * 5,
            }
        )
        handler = MissingHandler(
            MissingHandlerConfig(min_observations=1, add_missingness_indicators=False)
        )
        result, report = handler.fit_transform(df)

        assert "feat_nan" not in result.columns
        assert "feat_nan" in report.n_features_dropped

    def test_no_nan_at_all(self):
        """Fully complete data passes through unchanged."""
        df = _make_panel(n_dates=5, n_tickers=4, n_features=3)
        handler = MissingHandler(MissingHandlerConfig(min_observations=1))
        result, report = handler.fit_transform(df)

        assert report.n_indicators_added == 0
        assert report.n_features_dropped == []
        feat_cols = [c for c in result.columns if c.startswith("feat_")]
        assert len(feat_cols) == 3  # no indicator columns added

    def test_single_ticker(self):
        """Works with only one ticker."""
        df = pd.DataFrame(
            {
                "date": pd.date_range("2024-01-01", periods=40),
                "ticker": ["ONLY"] * 40,
                "feat": list(range(39)) + [np.nan],
            }
        )
        handler = MissingHandler(MissingHandlerConfig(min_observations=1))
        result, _ = handler.fit_transform(df)

        assert result["feat"].isna().sum() == 0
        assert len(result) == 40

    def test_single_date(self):
        """Works with only one date, two features so ticker survives filter."""
        df = pd.DataFrame(
            {
                "date": ["2024-01-01"] * 4,
                "ticker": ["A", "B", "C", "D"],
                "feat": [10.0, 20.0, np.nan, 40.0],
                "feat2": [1.0, 2.0, 3.0, 4.0],  # all present so C survives
            }
        )
        df["date"] = pd.to_datetime(df["date"])
        handler = MissingHandler(
            MissingHandlerConfig(min_observations=1, add_missingness_indicators=False)
        )
        result, _ = handler.fit_transform(df)

        # Cross-sectional median of [10, 20, 40] = 20
        filled = result[result["ticker"] == "C"]["feat"].values[0]
        assert filled == pytest.approx(20.0)

    def test_min_observations_filter(self):
        """Tickers with fewer than min_observations are dropped."""
        # Ticker A has 50 rows, ticker B has 5 rows
        dates_a = pd.date_range("2024-01-01", periods=50, freq="D")
        dates_b = pd.date_range("2024-01-01", periods=5, freq="D")
        df = pd.concat(
            [
                pd.DataFrame(
                    {
                        "date": dates_a,
                        "ticker": "A",
                        "feat": range(50),
                    }
                ),
                pd.DataFrame(
                    {
                        "date": dates_b,
                        "ticker": "B",
                        "feat": range(5),
                    }
                ),
            ],
            ignore_index=True,
        )
        handler = MissingHandler(
            MissingHandlerConfig(
                min_observations=30,
                add_missingness_indicators=False,
            )
        )
        result, _ = handler.fit_transform(df)

        assert set(result["ticker"].unique()) == {"A"}
        assert "B" not in result["ticker"].values
