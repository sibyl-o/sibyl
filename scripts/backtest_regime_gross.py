#!/usr/bin/env python3
"""Backtest the Festina regime gross-scaling lever → the real verdict.

festina_runs has no local realized-book history (it's a gmk paper soak), and the
FestinaIC backtest scores *composite Rank IC*, which is invariant to gross. So
this measures the lever the only honest local way: apply the regime gross
multiplier (lagged, PIT) to a long equal-weight market-index proxy of the book
and compare risk-adjusted realized returns vs flat gross, across a sweep of
sensitivities. Uses the real ``CausalRegimeAllocator`` regime signal over the
cached price panel.

Verdict rule (mirrors the γ=0 decision, #1024): keep the default (dark) unless a
positive sensitivity raises the Sharpe AND cuts max drawdown — diversification/
de-risking that only trims return is not alpha.
"""

from __future__ import annotations

import argparse
import logging

import numpy as np
import pandas as pd

from sibyl.domains.equities.causal_regime_portfolio import CausalRegimeAllocator
from sibyl.trading.festina.regime_gross import (
    market_return_panel_from_dir,
    regime_gross_multiplier,
)

logger = logging.getLogger(__name__)

TRADING_DAYS = 252


def rolling_regime_gross(
    returns_df: pd.DataFrame,
    *,
    sensitivity: float,
    train_window: int = 252,
    refit_every: int = 21,
    recent_window: int = 20,
    floor: float = 0.5,
) -> np.ndarray:
    """PIT gross multiplier per row: 1.0 until the first fit, then the regime
    multiplier from data strictly before each row."""
    n = len(returns_df)
    gross = np.ones(n)
    if sensitivity <= 0:
        return gross  # dark — exact no-op
    allocator = CausalRegimeAllocator()
    fitted = False
    for i in range(train_window, n):
        if (i - train_window) % refit_every == 0:
            try:
                allocator.fit(returns_df.iloc[i - train_window : i])
                fitted = True
            except Exception:  # noqa: BLE001 — a degenerate window just reuses the prior fit
                pass
        if not fitted:
            continue
        recent = returns_df["target"].to_numpy()[i - recent_window : i]
        try:
            _, probs = allocator.detect_regime(recent)
        except Exception:  # noqa: BLE001
            continue
        gross[i] = regime_gross_multiplier(probs, sensitivity=sensitivity, floor=floor)
    return gross


def _metrics(daily: np.ndarray) -> dict[str, float]:
    daily = daily[np.isfinite(daily)]
    if len(daily) < 2:
        return {"ann_return": 0.0, "ann_vol": 0.0, "sharpe": 0.0, "max_dd": 0.0}
    ann_return = float(np.mean(daily) * TRADING_DAYS)
    ann_vol = float(np.std(daily, ddof=0) * np.sqrt(TRADING_DAYS))
    sharpe = ann_return / ann_vol if ann_vol > 0 else 0.0
    curve = np.cumprod(1 + daily)
    max_dd = float(np.min(curve / np.maximum.accumulate(curve) - 1.0))
    return {"ann_return": ann_return, "ann_vol": ann_vol, "sharpe": sharpe, "max_dd": max_dd}


def backtest(returns_df: pd.DataFrame, sensitivities: list[float]) -> dict[float, dict[str, float]]:
    """For each sensitivity, realized metrics of the regime-scaled long-book proxy.
    sensitivity 0.0 is the flat (dark default) baseline."""
    target = returns_df["target"].to_numpy()
    out: dict[float, dict[str, float]] = {}
    for s in sensitivities:
        gross = rolling_regime_gross(returns_df, sensitivity=s)
        # Lag the gross by one day (decided on yesterday's regime).
        realized = np.concatenate([[np.nan], gross[:-1] * target[1:]])
        out[s] = _metrics(realized)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default="data/equities/prices")
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--n-assets", type=int, default=40)
    parser.add_argument("--sensitivities", default="0,0.5,1.0,1.5,2.0")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    sens = [float(x) for x in args.sensitivities.split(",")]
    mat = market_return_panel_from_dir(args.data_dir, n_assets=args.n_assets, as_of=args.as_of)
    if mat is None:
        logger.error("no usable price panel under %s", args.data_dir)
        return 1
    logger.info("panel: %d days × %d assets", len(mat), mat.shape[1] - 1)
    results = backtest(mat, sens)

    base = results[0.0]
    logger.info("\n  sens   ann_ret   ann_vol   sharpe    max_dd    verdict")
    for s in sens:
        m = results[s]
        better = s > 0 and m["sharpe"] > base["sharpe"] and m["max_dd"] > base["max_dd"]
        tag = "baseline" if s == 0 else ("BETTER (Sharpe↑ & DD↓)" if better else "no improvement")
        logger.info(
            "  %4.1f   %7.3f   %7.3f   %6.3f   %7.3f   %s",
            s,
            m["ann_return"],
            m["ann_vol"],
            m["sharpe"],
            m["max_dd"],
            tag,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
