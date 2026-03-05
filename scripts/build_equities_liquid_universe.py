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
    args = parser.parse_args()

    store = EquityDataStore(args.data_dir)
    universe = EquityUniverse()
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
    selected = eligible["ticker"].tolist()

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(selected) + ("\n" if selected else ""))

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report = (
        "# Equities Liquid Universe v1\n"
        f"- Min history: `{args.min_history}` trading days\n"
        f"- ADV lookback: `{args.lookback_days}` days\n"
        f"- Min ADV: `${args.min_adv_usd:,.0f}`\n"
        f"- Max tickers: `{args.max_tickers}`\n\n"
        f"- Tickers with any price data: `{len(df)}`\n"
        f"- Eligible tickers: `{len(df[df['passes_history'] & df['passes_adv']])}`\n"
        f"- Selected tickers: `{len(selected)}`\n\n"
        "## Top 30 by ADV\n\n"
        "```\n"
        + eligible[["ticker", "history_days", "adv_usd", "fund_rows"]]
        .head(30)
        .to_string(index=False)
        + "\n```\n"
    )
    report_path.write_text(report)

    print(f"Saved universe file: {output_path}")
    print(f"Saved report: {report_path}")
    print(f"Selected tickers: {len(selected)}")


if __name__ == "__main__":
    main()
