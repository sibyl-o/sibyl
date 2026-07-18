"""Event-level target extraction for the distributional forecaster.

ONE sample per anchor (not per-strike — per-strike sampling is what taught v17
strike-blindness). Target y = realized forward log-return log(close[a+h]/close[a]);
sigma_hat = causal EWMA volatility AT the anchor (no look-ahead)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast

import numpy as np
import pandas as pd

from sibyl.domains.crypto.training.bracket_sequences import generate_sample_points


def ewma_sigma(log_returns: np.ndarray, lam: float = 0.94) -> np.ndarray:
    # RiskMetrics EWMA variance, causal: var[k] uses returns[:k+1] only.
    r = np.asarray(log_returns, float)
    var = np.empty_like(r)
    prev = 0.0  # causal initialization
    for k in range(len(r)):
        rk = r[k] if np.isfinite(r[k]) else 0.0
        prev = lam * prev + (1.0 - lam) * rk * rk
        var[k] = prev
    return cast(np.ndarray, np.sqrt(var))


@dataclass(frozen=True)
class ReturnSamples:
    anchors: np.ndarray
    y: np.ndarray
    sigma_hat: np.ndarray
    spot: np.ndarray


def extract_return_targets(
    prices: pd.DataFrame,
    *,
    lookback: int,
    horizon_bars: int,
    lam: float = 0.94,
    close_col: str = "close",
) -> ReturnSamples:
    closes = prices[close_col].to_numpy(float)
    n = len(closes)
    log_returns = np.concatenate([[0.0], np.diff(np.log(closes))])
    sigma = ewma_sigma(log_returns, lam=lam)
    # one anchor per valid bar (strike_pcts=(1.0,) → a single point per anchor)
    pts = generate_sample_points(
        n, lookback=lookback, horizon_bars=horizon_bars, strike_pcts=(1.0,)
    )
    anchors = np.array(sorted({a for a, _ in pts}), int)
    y = np.log(closes[anchors + horizon_bars] / closes[anchors])
    return ReturnSamples(anchors=anchors, y=y, sigma_hat=sigma[anchors], spot=closes[anchors])
