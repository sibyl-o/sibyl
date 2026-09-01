"""Cross-sectional ranking for equity alpha — Gu, Kelly & Xiu (2020).

Replaces the binary "beat median?" target with quintile-rank prediction
across the 445-ticker universe. XGBoost predicts which stocks will be
in the top quintile (Q5) vs bottom quintile (Q1) of forward returns.

Key components:
    - Quintile target construction from cross-sectional return ranks
    - Rank IC (information coefficient) evaluation
    - Portfolio weight construction from predicted ranks

Academic basis:
    Gu, Kelly & Xiu (2020) "Empirical Asset Pricing via Machine Learning" (RFS)
    Chen, Pelger & Zhu (2024) "Deep Learning in Asset Pricing" (Management Science)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RankICResult:
    """Result of rank information coefficient evaluation."""

    rank_ic: float
    rank_ic_std: float
    rank_ic_ir: float  # IC / std(IC) — "information ratio of IC"
    n_periods: int
    hit_rate: float  # fraction of periods with positive IC
    long_short_return: float  # mean Q5 - Q1 return per period
    long_return: float  # mean Q5 return per period
    short_return: float  # mean Q1 return per period
    monotonicity: float  # Spearman of quintile-rank vs mean-return (ideal: 1.0)
    # Per-period L/S returns surfaced for DSR computation downstream (#39).
    # Empty when n_periods=0 or no Q5/Q1 both-present periods.
    long_short_returns: tuple[float, ...] = ()
    # The per-period IC SERIES the aggregate above is the mean of, with its date keys
    # and per-date cohort sizes — three aligned tuples (``ics[i]`` is the Spearman IC on
    # ``period_keys[i]`` over ``n_per_period[i]`` names). ``compute_rank_ic`` built this
    # list all along and discarded it; a PAIRED comparison of two models scored on the
    # identical calendar (the VS-10 lever trial) is a statement about per-date
    # DIFFERENCES and cannot be recovered from two means. The trainer persists the
    # series as ``rank_ic_per_period.json``. Empty on a legacy or zero-period result;
    # ``rank_ic == mean(ics)`` up to the 6-dp rounding applied to each entry.
    ics: tuple[float, ...] = ()
    period_keys: tuple[str, ...] = ()
    n_per_period: tuple[int, ...] = ()


def build_quintile_targets(
    returns_df: pd.DataFrame,
    *,
    n_quantiles: int = 5,
) -> pd.Series:
    """Assign quintile labels to forward returns, cross-sectionally per date.

    For each trading day, ranks all stocks by their forward return and
    assigns quintile labels 0 (worst) through n_quantiles-1 (best).

    Args:
        returns_df: DataFrame with columns ['date', 'ticker', 'fwd_return'].
        n_quantiles: Number of quantile buckets (default 5 for quintiles).

    Returns:
        Series of integer quintile labels (0 = bottom, n_quantiles-1 = top),
        indexed to match returns_df.
    """
    if returns_df.empty:
        return pd.Series(dtype=int)

    def _rank_date(group: pd.DataFrame) -> pd.Series:
        n = len(group)
        if n < n_quantiles:
            # Too few stocks — assign middle quintile
            return pd.Series(
                n_quantiles // 2,
                index=group.index,
                dtype=int,
            )
        # Rank within date, then assign to quantile bins
        ranks = group["fwd_return"].rank(method="first", ascending=True)
        # pd.qcut on ranks gives equal-count bins
        labels = pd.qcut(ranks, n_quantiles, labels=False, duplicates="drop")
        return labels.astype(int)

    quintiles = returns_df.groupby("date", group_keys=False).apply(
        _rank_date,
        include_groups=False,
    )
    return quintiles


def build_regression_target(
    returns_df: pd.DataFrame,
    *,
    sector_map: dict[str, str] | None = None,
    vol_series: pd.Series | None = None,
    winsor_pct: float = 0.01,
) -> pd.Series:
    """Cross-sectional percentile rank as a continuous [0, 1] regression target.

    For each date, computes the percentile rank of each stock's forward
    return within the cross-section. This preserves more information than
    discrete quintiles and works better with XGBRegressor.

    Args:
        returns_df: DataFrame with columns ['date', 'ticker', 'fwd_return'].
        sector_map: Optional ticker → GICS sector mapping.  When provided,
            sector median return is subtracted before ranking (industry
            neutralization — Gu, Kelly & Xiu 2020).
        vol_series: Optional Series indexed like returns_df containing
            trailing realized volatility per sample.  When provided,
            forward returns are divided by vol before ranking
            (volatility-adjusted returns).

    winsor_pct: Symmetric winsorization percentage applied per date
        before ranking. Example: 0.01 clips to [1%, 99%] tails.

    Returns:
        Series of float values in [0, 1] representing cross-sectional
        percentile rank.
    """
    if returns_df.empty:
        return pd.Series(dtype=float)
    if winsor_pct < 0 or winsor_pct >= 0.5:
        raise ValueError("winsor_pct must be in [0, 0.5).")

    df = returns_df.copy()

    # Step 1: Volatility-adjust returns (normalize by trailing vol)
    if vol_series is not None:
        vol_aligned = vol_series.reindex(df.index).fillna(1.0)
        # Clamp vol floor to avoid division by near-zero
        vol_aligned = vol_aligned.clip(lower=1e-6)
        df["fwd_return"] = df["fwd_return"] / vol_aligned

    # Step 2: Industry-neutralize (subtract sector median per date)
    if sector_map is not None:
        df["_sector"] = df["ticker"].map(sector_map).fillna("Unknown")
        # Compute sector median return per (date, sector), then subtract
        sector_median = df.groupby(["date", "_sector"])["fwd_return"].transform("median")
        df["fwd_return"] = df["fwd_return"] - sector_median
        df.drop(columns=["_sector"], inplace=True)

    # Step 3: Per-date winsorization to limit outlier label noise
    if winsor_pct > 0:

        def _winsor(s: pd.Series) -> pd.Series:
            lo = s.quantile(winsor_pct)
            hi = s.quantile(1 - winsor_pct)
            return s.clip(lower=lo, upper=hi)

        df["fwd_return"] = df.groupby("date")["fwd_return"].transform(_winsor)

    # Step 4: Cross-sectional percentile rank per date
    # Use transform-based approach to avoid groupby.apply reshaping issues
    def _rank_within_date(s: pd.Series) -> pd.Series:
        n = len(s)
        if n < 2:
            return pd.Series(0.5, index=s.index, dtype=float)
        ranks = s.rank(method="average", ascending=True)
        return (ranks - 1) / (n - 1)

    pct_ranks = df.groupby("date")["fwd_return"].transform(_rank_within_date)
    return pct_ranks.astype(float)


def _period_key(value: Any) -> str:
    """ISO calendar date for a period label; a tz-aware stamp is keyed on its UTC date.

    Two arms scored on the same calendar must produce byte-identical keys, so the key
    is the date alone — never the raw ``Timestamp`` repr, whose tz suffix and
    nanosecond field vary with how the frame was built.
    """
    ts = pd.Timestamp(value)
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC")
    return str(ts.date().isoformat())


def compute_rank_ic(
    predicted: np.ndarray,
    actual_returns: np.ndarray,
    dates: np.ndarray,
) -> RankICResult:
    """Compute Rank IC (Spearman) and related portfolio analytics.

    For each unique date, computes the Spearman rank correlation between
    predicted scores and actual forward returns. The time-series average
    of these cross-sectional correlations is the Rank IC.

    Args:
        predicted: Model predictions (higher = better expected return).
        actual_returns: Realized forward returns.
        dates: Date labels for grouping into cross-sections.

    Returns:
        RankICResult with IC, IR, hit rate, and long-short returns.
    """
    from scipy.stats import spearmanr

    df = pd.DataFrame(
        {
            "pred": predicted,
            "actual": actual_returns,
            "date": dates,
        }
    )

    ic_per_period: list[float] = []
    period_keys: list[str] = []
    n_per_period: list[int] = []
    ls_returns: list[float] = []
    long_returns: list[float] = []
    short_returns: list[float] = []
    quintile_means: dict[int, list[float]] = {q: [] for q in range(5)}

    for date_val, group in df.groupby("date"):
        if len(group) < 10:
            continue

        corr, _ = spearmanr(group["pred"].values, group["actual"].values)
        if np.isnan(corr):
            continue
        ic_per_period.append(corr)
        period_keys.append(_period_key(date_val))
        n_per_period.append(int(len(group)))

        # Portfolio quintile returns
        ranks = group["pred"].rank(method="first", ascending=True, pct=True)
        quintile = pd.cut(ranks, bins=5, labels=False, include_lowest=True)

        for q in range(5):
            q_mask = quintile == q
            if q_mask.any():
                q_ret = group.loc[q_mask, "actual"].mean()
                quintile_means[q].append(q_ret)

        # Long-short: Q5 (top) - Q1 (bottom)
        q5_mask = quintile == 4
        q1_mask = quintile == 0
        if q5_mask.any() and q1_mask.any():
            long_ret = group.loc[q5_mask, "actual"].mean()
            short_ret = group.loc[q1_mask, "actual"].mean()
            long_returns.append(long_ret)
            short_returns.append(short_ret)
            ls_returns.append(long_ret - short_ret)

    if not ic_per_period:
        return RankICResult(
            rank_ic=0.0,
            rank_ic_std=0.0,
            rank_ic_ir=0.0,
            n_periods=0,
            hit_rate=0.0,
            long_short_return=0.0,
            long_return=0.0,
            short_return=0.0,
            monotonicity=0.0,
        )

    ic_arr = np.array(ic_per_period)
    ic_mean = float(np.mean(ic_arr))
    ic_std = float(np.std(ic_arr, ddof=1)) if len(ic_arr) > 1 else 0.0
    ic_ir = ic_mean / ic_std if ic_std > 0 else 0.0
    hit = float(np.mean(ic_arr > 0))

    # Monotonicity: do quintile returns increase monotonically?
    mean_by_q = [np.mean(quintile_means[q]) if quintile_means[q] else 0.0 for q in range(5)]
    mono_corr, _ = spearmanr(list(range(5)), mean_by_q)
    mono = float(mono_corr) if not np.isnan(mono_corr) else 0.0

    return RankICResult(
        rank_ic=round(ic_mean, 6),
        rank_ic_std=round(ic_std, 6),
        rank_ic_ir=round(ic_ir, 4),
        n_periods=len(ic_per_period),
        hit_rate=round(hit, 4),
        long_short_return=round(float(np.mean(ls_returns)), 6) if ls_returns else 0.0,
        long_return=round(float(np.mean(long_returns)), 6) if long_returns else 0.0,
        short_return=round(float(np.mean(short_returns)), 6) if short_returns else 0.0,
        monotonicity=round(mono, 4),
        long_short_returns=tuple(round(float(r), 6) for r in ls_returns),
        ics=tuple(round(float(c), 6) for c in ic_per_period),
        period_keys=tuple(period_keys),
        n_per_period=tuple(n_per_period),
    )


def portfolio_weights_from_predictions(
    predictions: dict[str, float],
    *,
    n_long: int = 10,
    total_capital: float = 25_000.0,
    min_position: float = 1_000.0,
) -> dict[str, float]:
    """Construct equal-weight portfolio from cross-sectional predictions.

    Selects the top-N tickers by predicted score and assigns equal
    dollar weights. Bottom quintile tickers are flagged for avoidance.

    Args:
        predictions: Dict of ticker -> predicted score (higher = better).
        n_long: Number of positions in the long portfolio.
        total_capital: Total dollar allocation.
        min_position: Minimum per-position dollar amount.

    Returns:
        Dict of ticker -> dollar allocation. Negative values indicate
        underweight/avoid signals (informational only, not short positions).
    """
    if not predictions:
        return {}

    sorted_tickers = sorted(predictions.items(), key=lambda x: x[1], reverse=True)
    n_stocks = len(sorted_tickers)

    # Top-N go into the long portfolio
    long_tickers = [t for t, _ in sorted_tickers[:n_long]]
    per_position = max(min_position, total_capital / n_long)

    weights: dict[str, float] = {}
    for ticker in long_tickers:
        weights[ticker] = per_position

    # Bottom quintile flagged as avoid (negative = avoid signal)
    n_avoid = max(1, n_stocks // 5)
    for ticker, _ in sorted_tickers[-n_avoid:]:
        if ticker not in weights:
            weights[ticker] = -1.0  # Sentinel: "avoid"

    return weights
