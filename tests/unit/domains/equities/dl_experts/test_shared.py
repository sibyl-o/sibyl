"""Tests for shared utilities used by all equities DL expert trainers.

Torch-free — these run on any dev machine. Trainer integration tests with
torch live in ``test_patch_tst_trainer.py`` (and per-expert files in Slice B).
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.dl_experts._shared import (
    EquitiesDLExpertConfig,
    build_cross_sectional_sequences,
    compute_forward_return_labels,
    temporal_train_val_split,
)


def _make_panel(
    n_tickers: int = 5,
    n_days: int = 200,
    n_features: int = 8,
    *,
    rng: np.random.Generator | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Build a synthetic cross-sectional panel for tests.

    Returns ``(panel_df, feature_cols)``. Panel has columns
    ``['as_of', 'ticker', 'close', f0, f1, ..., f<n_features-1>]``.
    """
    rng = rng or np.random.default_rng(42)
    tickers = [f"T{i:02d}" for i in range(n_tickers)]
    base_dates = pd.date_range("2024-01-01", periods=n_days, freq="B")
    rows: list[dict[str, float | str | pd.Timestamp]] = []
    for ticker in tickers:
        prices = 100.0 * np.exp(np.cumsum(rng.standard_normal(n_days) * 0.01))
        feats = rng.standard_normal((n_days, n_features))
        for i, dt in enumerate(base_dates):
            row: dict[str, float | str | pd.Timestamp] = {
                "as_of": dt,
                "ticker": ticker,
                "close": float(prices[i]),
            }
            for j in range(n_features):
                row[f"f{j}"] = float(feats[i, j])
            rows.append(row)
    panel = pd.DataFrame(rows)
    feature_cols = [f"f{j}" for j in range(n_features)]
    return panel, feature_cols


# -- Config dataclass -------------------------------------------------------


class TestEquitiesDLExpertConfig:
    def test_defaults(self) -> None:
        cfg = EquitiesDLExpertConfig()
        assert cfg.lookback == 60
        assert cfg.horizon_days == 21
        assert cfg.n_epochs == 50
        assert cfg.patience == 8
        assert cfg.batch_size == 256
        assert cfg.lr == pytest.approx(1e-3)
        assert cfg.val_frac == pytest.approx(0.2)
        assert cfg.random_state == 42

    def test_frozen(self) -> None:
        cfg = EquitiesDLExpertConfig()
        with pytest.raises((AttributeError, TypeError)):
            cfg.lookback = 999  # type: ignore[misc]


# -- compute_forward_return_labels ------------------------------------------


class TestComputeForwardReturnLabels:
    def test_horizon_21d(self) -> None:
        panel, _ = _make_panel(n_tickers=2, n_days=80)
        labels = compute_forward_return_labels(panel, horizon_days=21)
        assert labels.name == "fwd_ret_21d"
        assert len(labels) == len(panel)
        per_ticker_nans = (
            panel.assign(_lbl=labels.to_numpy())
            .groupby("ticker")["_lbl"]
            .apply(lambda s: s.isna().sum())
        )
        assert (per_ticker_nans == 21).all(), per_ticker_nans.to_dict()

    def test_horizon_5d_value(self) -> None:
        panel, _ = _make_panel(n_tickers=1, n_days=30)
        sorted_panel = panel.sort_values(["ticker", "as_of"]).reset_index(drop=True)
        closes = sorted_panel["close"].to_numpy()
        labels_aligned = compute_forward_return_labels(sorted_panel, horizon_days=5).to_numpy()
        expected_at_0 = closes[5] / closes[0] - 1.0
        assert labels_aligned[0] == pytest.approx(expected_at_0)

    def test_missing_columns_raise(self) -> None:
        panel = pd.DataFrame({"a": [1, 2, 3]})
        with pytest.raises(ValueError, match="missing required columns"):
            compute_forward_return_labels(panel, horizon_days=5)


# -- build_cross_sectional_sequences ----------------------------------------


class TestBuildCrossSectionalSequences:
    def test_shapes(self) -> None:
        panel, feature_cols = _make_panel(n_tickers=5, n_days=200, n_features=8)
        panel = panel.assign(label=compute_forward_return_labels(panel, horizon_days=21))
        X, y, groups = build_cross_sectional_sequences(
            panel,
            feature_cols=feature_cols,
            label_col="label",
            lookback=60,
        )
        # Per-ticker count = n_days - lookback - horizon (NaN labels skipped)
        # = 200 - 60 - 21 = 119; total = 5 * 119 = 595.
        assert X.shape == (5 * 119, 60, 8)
        assert y.shape == (5 * 119,)
        assert len(groups) == 5 * 119
        assert all(isinstance(g[0], str) for g in groups)
        assert np.isfinite(y).all()

    def test_skips_short_tickers(self) -> None:
        panel_full, feature_cols = _make_panel(n_tickers=2, n_days=100, n_features=4)
        short = panel_full[panel_full["ticker"] == "T00"].iloc[:30]
        rest = panel_full[panel_full["ticker"] != "T00"]
        panel = pd.concat([short, rest], ignore_index=True)
        panel["label"] = compute_forward_return_labels(panel, horizon_days=21)
        X, y, groups = build_cross_sectional_sequences(
            panel,
            feature_cols=feature_cols,
            label_col="label",
            lookback=60,
        )
        assert all(g[0] == "T01" for g in groups)

    def test_empty_panel(self) -> None:
        empty = pd.DataFrame(columns=["as_of", "ticker", "close", "f0", "label"])
        X, y, groups = build_cross_sectional_sequences(
            empty,
            feature_cols=["f0"],
            label_col="label",
            lookback=10,
        )
        assert X.shape == (0, 10, 1)
        assert y.shape == (0,)
        assert groups == []

    def test_empty_feature_cols_raise(self) -> None:
        panel, _ = _make_panel(n_tickers=1, n_days=20, n_features=4)
        panel["label"] = 0.0
        with pytest.raises(ValueError, match="feature_cols is empty"):
            build_cross_sectional_sequences(
                panel,
                feature_cols=[],
                label_col="label",
                lookback=5,
            )


# -- temporal_train_val_split -----------------------------------------------


class TestTemporalTrainValSplit:
    def test_chronological(self) -> None:
        rng = np.random.default_rng(0)
        dates = pd.date_range("2024-01-01", periods=50, freq="B")
        groups = [(t, d) for d in dates for t in ("AAA", "BBB")]
        X = rng.standard_normal((100, 4, 3)).astype(np.float32)
        y = rng.standard_normal(100).astype(np.float32)
        (X_tr, y_tr, g_tr), (X_val, y_val, g_val) = temporal_train_val_split(
            X,
            y,
            groups,
            val_frac=0.2,
        )
        assert len(g_val) == 20
        assert len(g_tr) == 80
        train_max_date = max(d for _, d in g_tr)
        val_min_date = min(d for _, d in g_val)
        assert train_max_date < val_min_date

    def test_single_date_panel_returns_all_train(self) -> None:
        dates = pd.date_range("2024-01-01", periods=1, freq="B")
        groups = [("AAA", dates[0])] * 5
        X = np.zeros((5, 4, 3), dtype=np.float32)
        y = np.zeros(5, dtype=np.float32)
        (_X_tr, _, g_tr), (_X_val, _, g_val) = temporal_train_val_split(
            X,
            y,
            groups,
            val_frac=0.2,
        )
        assert len(g_tr) == 5
        assert len(g_val) == 0

    def test_length_mismatch_raises(self) -> None:
        with pytest.raises(ValueError, match="length mismatch"):
            temporal_train_val_split(
                np.zeros((3, 2, 1), dtype=np.float32),
                np.zeros(2, dtype=np.float32),
                [("a", 0), ("b", 1), ("c", 2)],
                val_frac=0.2,
            )
