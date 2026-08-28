"""Build a deterministic liquid equities universe from local parquet data."""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.domains.equities.data.universe import EquityUniverse


def _median_dollar_volume(prices: pd.DataFrame, lookback: int) -> float:
    px = prices.sort_values("date").tail(lookback).copy()
    if px.empty:
        return 0.0
    return float((px["close"] * px["volume"]).median())


def main() -> None:
    parser = argparse.ArgumentParser(description="Build liquid equities universe")
    parser.add_argument("--data-dir", default="data/equities")
    parser.add_argument("--output", default="configs/equities_universe_liquid_v1.txt")
    parser.add_argument("--report", default="reports/equities_universe_liquid_v1.md")
    parser.add_argument("--min-history", type=int, default=252)
    parser.add_argument("--lookback-days", type=int, default=63)
    parser.add_argument("--min-adv-usd", type=float, default=10_000_000.0)
    parser.add_argument("--max-tickers", type=int, default=150)
    parser.add_argument(
        "--min-per-sector", type=int, default=0,
        help="Minimum tickers per GICS sector (adds lower-ADV names if needed)",
    )
    args = parser.parse_args()

    store = EquityDataStore(args.data_dir)
    universe = EquityUniverse()
    sector_map = universe.sector_map
    rows: list[dict[str, float | int | str]] = []

    for ticker in universe.get_tickers():
        prices = store.load_prices(ticker)
        if prices.empty:
            continue
        prices = prices.sort_values("date")
        n_hist = int(len(prices))
        adv = _median_dollar_volume(prices, args.lookback_days)
        fundamentals = store.load_fundamentals(ticker)
        n_fund = int(len(fundamentals)) if not fundamentals.empty else 0

        rows.append(
            {
                "ticker": ticker,
                "sector": sector_map.get(ticker, "Unknown"),
                "history_days": n_hist,
                "adv_usd": adv,
                "fund_rows": n_fund,
                "passes_history": n_hist >= args.min_history,
                "passes_adv": adv >= args.min_adv_usd,
            }
        )

    if not rows:
        raise RuntimeError("No tickers with price data found.")

    df = pd.DataFrame(rows)
    eligible = df[df["passes_history"] & df["passes_adv"]].copy()
    eligible = eligible.sort_values("adv_usd", ascending=False).head(args.max_tickers)
    selected_set = set(eligible["ticker"].tolist())

    # Sector floor: ensure min_per_sector names per GICS sector
    if args.min_per_sector > 0:
        # Count sector coverage in current selection
        sector_counts: dict[str, int] = {}
        for t in selected_set:
            s = sector_map.get(t, "Unknown")
            sector_counts[s] = sector_counts.get(s, 0) + 1

        # Find sectors below floor
        all_sectors = set(sector_map.values())
        for sector in sorted(all_sectors):
            current = sector_counts.get(sector, 0)
            if current >= args.min_per_sector:
                continue
            need = args.min_per_sector - current
            # Get candidates from this sector, sorted by ADV, with min history
            candidates = df[
                (df["sector"] == sector)
                & df["passes_history"]
                & (~df["ticker"].isin(selected_set))
            ].sort_values("adv_usd", ascending=False)
            added = 0
            for _, row in candidates.iterrows():
                if added >= need:
                    break
                selected_set.add(row["ticker"])
                added += 1
            if added > 0:
                print(
                    f"  Sector floor: added {added} from {sector} "
                    f"({current} -> {current + added})"
                )

    # Preserve ADV ordering in output
    selected_df = df[df["ticker"].isin(selected_set)].sort_values(
        "adv_usd", ascending=False
    )
    selected = selected_df["ticker"].tolist()

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(selected) + ("\n" if selected else ""))

    # Sector breakdown
    sector_summary = selected_df.groupby("sector").size().sort_values(ascending=False)

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    version = output_path.stem.split("_")[-1]  # e.g. "v2"
    report = (
        f"# Equities Liquid Universe {version}\n"
        f"- Min history: `{args.min_history}` trading days\n"
        f"- ADV lookback: `{args.lookback_days}` days\n"
        f"- Min ADV: `${args.min_adv_usd:,.0f}`\n"
        f"- Max tickers: `{args.max_tickers}`\n"
        f"- Min per sector: `{args.min_per_sector}`\n\n"
        f"- Tickers with any price data: `{len(df)}`\n"
        f"- Eligible by ADV+history: `{len(df[df['passes_history'] & df['passes_adv']])}`\n"
        f"- Selected tickers: `{len(selected)}`\n\n"
        "## Sector Breakdown\n\n"
        "```\n"
        + sector_summary.to_string()
        + "\n```\n\n"
        "## Top 30 by ADV\n\n"
        "```\n"
        + selected_df[["ticker", "sector", "history_days", "adv_usd", "fund_rows"]]
        .head(30)
        .to_string(index=False)
        + "\n```\n"
    )
    report_path.write_text(report)

    print(f"Saved universe file: {output_path}")
    print(f"Saved report: {report_path}")
    print(f"Selected tickers: {len(selected)}")
    print(f"Sectors: {dict(sector_summary)}")


if __name__ == "__main__":
    main()
