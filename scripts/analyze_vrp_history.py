#!/usr/bin/env python3
"""Historical VRP analysis from local VIX + SPY parquet data.

Computes historical Variance Risk Premium, identifies regime patterns,
and estimates signal frequency for VRP harvesting strategies.

Data sources (local parquets):
    - VIX: data/crypto/macro_VIXCLS.parquet (2020-01-02 to 2026-03-05)
    - SPY: data/equities/prices/SPY.parquet (2020-07-27 to 2026-03-02)

Usage:
    uv run python scripts/analyze_vrp_history.py
    uv run python scripts/analyze_vrp_history.py --lookback 63 --threshold 5
    uv run python scripts/analyze_vrp_history.py --csv vrp_output.csv
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VIX_PATH = PROJECT_ROOT / "data" / "crypto" / "macro_VIXCLS.parquet"
SPY_PATH = PROJECT_ROOT / "data" / "equities" / "prices" / "SPY.parquet"


def load_data() -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load VIX and SPY parquet files."""
    if not VIX_PATH.exists():
        print(f"VIX data not found: {VIX_PATH}", file=sys.stderr)
        sys.exit(1)
    if not SPY_PATH.exists():
        print(f"SPY data not found: {SPY_PATH}", file=sys.stderr)
        sys.exit(1)

    vix_df = pd.read_parquet(VIX_PATH)
    spy_df = pd.read_parquet(SPY_PATH)
    return vix_df, spy_df


def compute_vrp_history(
    vix_df: pd.DataFrame,
    spy_df: pd.DataFrame,
    lookback: int,
) -> pd.DataFrame:
    """Compute daily VRP series using VRPCalculator."""
    from sibyl.domains.equities.vrp_calculator import VRPCalculator

    # Prepare VIX as a time-indexed Series
    vix_ts = vix_df.set_index("timestamp")["value"].sort_index()
    vix_ts.index = pd.to_datetime(vix_ts.index, utc=True)

    # Prepare SPY with date index
    spy = spy_df.copy()
    spy["date"] = pd.to_datetime(spy["date"], utc=True)
    spy = spy.set_index("date").sort_index()

    calc = VRPCalculator(lookback_days=lookback)
    vrp_hist = calc.compute_vrp_history(vix_ts, spy)

    if vrp_hist.empty:
        print("No VRP data computed — insufficient overlap between VIX and SPY.", file=sys.stderr)
        sys.exit(1)

    # Add month column for seasonal analysis
    vrp_hist["date"] = pd.to_datetime(vrp_hist["date"], utc=True)
    vrp_hist["month"] = vrp_hist["date"].dt.month
    vrp_hist["year"] = vrp_hist["date"].dt.year
    return vrp_hist


def main() -> None:
    ap = argparse.ArgumentParser(description="Historical VRP analysis")
    ap.add_argument(
        "--lookback",
        type=int,
        default=21,
        help="Realized vol lookback in trading days (default: 21)",
    )
    ap.add_argument(
        "--threshold",
        type=float,
        default=4.0,
        help="VRP threshold for 'fat premium' signal (default: 4.0)",
    )
    ap.add_argument("--csv", type=str, default=None, help="Export full VRP history to CSV file")
    args = ap.parse_args()

    try:
        from rich.console import Console
        from rich.table import Table
    except ImportError:
        print("pip install rich", file=sys.stderr)
        sys.exit(1)

    console = Console()

    console.print(
        f"\n[bold]VRP Historical Analysis[/bold]"
        f" — lookback={args.lookback}d,"
        f" threshold={args.threshold}"
    )
    console.print(f"  VIX: {VIX_PATH}")
    console.print(f"  SPY: {SPY_PATH}\n")

    vix_df, spy_df = load_data()
    vrp = compute_vrp_history(vix_df, spy_df, args.lookback)

    console.print(
        f"  Computed {len(vrp)} VRP observations "
        f"({vrp['date'].min():%Y-%m-%d} to {vrp['date'].max():%Y-%m-%d})\n"
    )

    # ── Table 1: Summary Statistics ──
    t1 = Table(title="VRP Summary Statistics", header_style="bold cyan", title_style="bold")
    t1.add_column("Statistic", style="bold")
    t1.add_column("Value", justify="right")

    v = vrp["vrp"]
    stats = [
        ("Mean", f"{v.mean():.2f}"),
        ("Median", f"{v.median():.2f}"),
        ("Std Dev", f"{v.std():.2f}"),
        ("Min", f"{v.min():.2f}"),
        ("Max", f"{v.max():.2f}"),
        ("P10", f"{np.percentile(v, 10):.2f}"),
        ("P25", f"{np.percentile(v, 25):.2f}"),
        ("P75", f"{np.percentile(v, 75):.2f}"),
        ("P90", f"{np.percentile(v, 90):.2f}"),
        ("% Positive", f"{(v > 0).mean():.1%}"),
        (f"% > {args.threshold}", f"{(v > args.threshold).mean():.1%}"),
    ]
    for label, val in stats:
        t1.add_row(label, val)
    console.print(t1)
    console.print()

    # ── Table 2: VRP by VIX Regime ──
    t2 = Table(title="VRP by VIX Regime", header_style="bold cyan", title_style="bold")
    t2.add_column("VIX Regime", style="bold")
    t2.add_column("Days", justify="right")
    t2.add_column("Mean VRP", justify="right")
    t2.add_column("Median VRP", justify="right")
    t2.add_column("Std VRP", justify="right")
    t2.add_column(f"% Fat (>{args.threshold})", justify="right")

    bins = [
        (0, 15, "<15"),
        (15, 20, "15-20"),
        (20, 25, "20-25"),
        (25, 35, "25-35"),
        (35, 200, ">35"),
    ]
    for lo, hi, label in bins:
        mask = (vrp["vix"] >= lo) & (vrp["vix"] < hi)
        subset = vrp.loc[mask, "vrp"]
        if len(subset) == 0:
            t2.add_row(label, "0", "—", "—", "—", "—")
            continue
        t2.add_row(
            label,
            str(len(subset)),
            f"{subset.mean():.2f}",
            f"{subset.median():.2f}",
            f"{subset.std():.2f}",
            f"{(subset > args.threshold).mean():.1%}",
        )
    console.print(t2)
    console.print()

    # ── Table 3: VRP by Month (Seasonality) ──
    t3 = Table(title="VRP by Month (Seasonality)", header_style="bold cyan", title_style="bold")
    t3.add_column("Month", style="bold")
    t3.add_column("Days", justify="right")
    t3.add_column("Mean VRP", justify="right")
    t3.add_column("Median VRP", justify="right")
    t3.add_column(f"% Fat (>{args.threshold})", justify="right")

    month_names = [
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sep",
        "Oct",
        "Nov",
        "Dec",
    ]
    for m in range(1, 13):
        subset = vrp.loc[vrp["month"] == m, "vrp"]
        if len(subset) == 0:
            t3.add_row(month_names[m - 1], "0", "—", "—", "—")
            continue
        t3.add_row(
            month_names[m - 1],
            str(len(subset)),
            f"{subset.mean():.2f}",
            f"{subset.median():.2f}",
            f"{(subset > args.threshold).mean():.1%}",
        )
    console.print(t3)
    console.print()

    # ── Table 4: Signal Frequency ──
    t4 = Table(title="Signal Frequency & Run Lengths", header_style="bold cyan", title_style="bold")
    t4.add_column("Signal", style="bold")
    t4.add_column("Threshold", justify="right")
    t4.add_column("% Days Active", justify="right")
    t4.add_column("Avg Run (days)", justify="right")
    t4.add_column("Max Run (days)", justify="right")

    for label, thresh in [("Sell Put", args.threshold), ("Sell Spread", args.threshold + 2)]:
        active = (v > thresh).astype(int)
        pct = active.mean()

        # Run lengths of consecutive active days
        runs = []
        current_run = 0
        for val in active:
            if val:
                current_run += 1
            elif current_run > 0:
                runs.append(current_run)
                current_run = 0
        if current_run > 0:
            runs.append(current_run)

        avg_run = np.mean(runs) if runs else 0
        max_run = max(runs) if runs else 0

        t4.add_row(
            label,
            f">{thresh:.1f}",
            f"{pct:.1%}",
            f"{avg_run:.1f}",
            str(max_run),
        )
    console.print(t4)
    console.print()

    # Export if requested
    if args.csv:
        out_path = Path(args.csv)
        vrp.to_csv(out_path, index=False)
        console.print(f"  Exported {len(vrp)} rows to [bold]{out_path}[/bold]\n")


if __name__ == "__main__":
    main()
