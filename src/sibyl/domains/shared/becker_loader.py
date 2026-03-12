"""Becker dataset loader for longshot bias analysis.

Optional module: loads the 33GB+ Kalshi historical trades parquet dataset
from Becker (2025). The dataset is NOT included in the repo — download
manually from the source and place in ``data/becker/``.

Provides:
    - ``load_becker_trades(path)`` — read parquet with essential columns
    - ``bucket_analysis(df)`` — reproduce Becker's price-bucket win rates
    - ``simulate_fading(df, threshold)`` — walk-forward fading simulation

Usage:
    from sibyl.domains.shared.becker_loader import load_becker_trades

    df = load_becker_trades(Path("data/becker/trades.parquet"))
    analysis = bucket_analysis(df)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pandas as pd

logger = logging.getLogger(__name__)

# Columns we need from the Becker parquet
_REQUIRED_COLS = [
    "ticker",
    "yes_price",
    "settled_yes",
    "trade_date",
    "event_ticker",
    "category",
]


@dataclass
class BucketResult:
    """Win rate statistics for a price bucket."""

    bucket_lo: int
    bucket_hi: int
    n_trades: int
    yes_win_rate: float
    implied_prob: float  # Mid-point of bucket / 100
    roi_yes: float  # ROI from always buying YES at this price
    roi_no: float  # ROI from always buying NO at this price


@dataclass
class FadingResult:
    """Results from a fading simulation."""

    n_trades: int
    total_profit_cents: int
    roi: float
    max_drawdown_cents: int
    sharpe_ratio: float


def load_becker_trades(path: Path) -> pd.DataFrame:
    """Load Becker parquet dataset.

    Args:
        path: Path to the parquet file or directory.

    Returns:
        DataFrame with essential columns.

    Raises:
        FileNotFoundError: If the parquet path doesn't exist.
        ImportError: If pandas/pyarrow is not installed.
    """
    import pandas as pd

    if not path.exists():
        raise FileNotFoundError(
            f"Becker dataset not found at {path}. "
            "Download the 33GB parquet manually and place it in data/becker/"
        )

    logger.info("Loading Becker trades from %s ...", path)
    df = pd.read_parquet(path, columns=_REQUIRED_COLS)
    logger.info("Loaded %d trades", len(df))
    return df


def bucket_analysis(
    df: pd.DataFrame,
    bucket_size: int = 5,
) -> list[BucketResult]:
    """Compute win rates and ROI by price bucket.

    Reproduces Becker's price-bucket analysis to validate the
    favorite-longshot bias.

    Args:
        df: DataFrame from load_becker_trades().
        bucket_size: Width of each bucket in cents.

    Returns:
        List of BucketResult, one per bucket.
    """
    results: list[BucketResult] = []

    for lo in range(1, 100, bucket_size):
        hi = min(lo + bucket_size - 1, 99)
        mask = (df["yes_price"] >= lo) & (df["yes_price"] <= hi)
        bucket_df = df[mask]

        n = len(bucket_df)
        if n == 0:
            results.append(
                BucketResult(
                    bucket_lo=lo,
                    bucket_hi=hi,
                    n_trades=0,
                    yes_win_rate=0.0,
                    implied_prob=(lo + hi) / 200.0,
                    roi_yes=0.0,
                    roi_no=0.0,
                )
            )
            continue

        win_rate = bucket_df["settled_yes"].mean()
        implied = (lo + hi) / 200.0

        # ROI from always buying YES: win_rate * (100 - price) - (1 - win_rate) * price
        avg_price = bucket_df["yes_price"].mean()
        roi_yes = win_rate * (100 - avg_price) - (1 - win_rate) * avg_price
        roi_yes_pct = roi_yes / avg_price if avg_price > 0 else 0

        # ROI from always buying NO
        avg_no_price = 100 - avg_price
        roi_no = (1 - win_rate) * (100 - avg_no_price) - win_rate * avg_no_price
        roi_no_pct = roi_no / avg_no_price if avg_no_price > 0 else 0

        results.append(
            BucketResult(
                bucket_lo=lo,
                bucket_hi=hi,
                n_trades=n,
                yes_win_rate=float(win_rate),
                implied_prob=implied,
                roi_yes=float(roi_yes_pct),
                roi_no=float(roi_no_pct),
            )
        )

    return results


def simulate_fading(
    df: pd.DataFrame,
    threshold: int = 15,
    bankroll_cents: int = 100_000,
    kelly_fraction: float = 0.125,
) -> FadingResult:
    """Walk-forward simulation of fading longshots.

    Sells YES (buys NO) when YES price < threshold.
    Buys YES when YES price > (100 - threshold).

    Args:
        df: DataFrame sorted by trade_date.
        threshold: Fade YES below this price.
        bankroll_cents: Starting bankroll in cents.
        kelly_fraction: Position sizing fraction.

    Returns:
        FadingResult with P&L statistics.
    """
    import math

    sorted_df = df.sort_values("trade_date")

    total_profit = 0
    running_pnl = 0
    peak = 0
    max_dd = 0
    n_trades = 0
    daily_returns: list[float] = []

    for _, row in sorted_df.iterrows():
        price = int(row["yes_price"])
        settled = bool(row["settled_yes"])

        if price < 1 or price > 99:
            continue

        if price <= threshold:
            # Fade longshot: buy NO at (100 - price)
            no_price = 100 - price
            qty = max(1, int(bankroll_cents * kelly_fraction / no_price))
            # NO wins if event does NOT happen
            if not settled:
                profit = qty * (100 - no_price)
            else:
                profit = -qty * no_price
        elif price >= (100 - threshold):
            # Fade favourite's mirror: buy YES
            qty = max(1, int(bankroll_cents * kelly_fraction / price))
            if settled:
                profit = qty * (100 - price)
            else:
                profit = -qty * price
        else:
            continue

        total_profit += profit
        running_pnl += profit
        peak = max(peak, running_pnl)
        max_dd = max(max_dd, peak - running_pnl)
        n_trades += 1
        daily_returns.append(profit / bankroll_cents)

    roi = total_profit / bankroll_cents if bankroll_cents > 0 else 0.0

    # Sharpe (annualized, assuming ~250 trading days)
    if len(daily_returns) >= 2:
        mean_r = sum(daily_returns) / len(daily_returns)
        var_r = sum((r - mean_r) ** 2 for r in daily_returns) / (len(daily_returns) - 1)
        std_r = math.sqrt(var_r) if var_r > 0 else 1e-9
        sharpe = (mean_r / std_r) * math.sqrt(min(len(daily_returns), 250))
    else:
        sharpe = 0.0

    return FadingResult(
        n_trades=n_trades,
        total_profit_cents=total_profit,
        roi=roi,
        max_drawdown_cents=max_dd,
        sharpe_ratio=round(sharpe, 2),
    )
