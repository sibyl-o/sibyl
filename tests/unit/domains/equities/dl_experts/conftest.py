"""Shared fixtures for DL expert trainer tests."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest


def _make_panel(
    n_tickers: int = 5,
    n_days: int = 200,
    n_features: int = 8,
    *,
    rng: np.random.Generator | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Build a synthetic cross-sectional panel for trainer tests."""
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


@pytest.fixture
def make_panel():
    """Factory fixture that returns the ``_make_panel`` function."""
    return _make_panel
