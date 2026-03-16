#!/usr/bin/env python3
"""Monthly factor portfolio rebalance using QualityScreen.

Loads fundamentals for the S&P 500 universe, screens by quality
(Piotroski F, ROIC, Altman Z, FCF yield, current ratio, P/E vs sector),
and outputs equal-weight target allocations for the top N tickers.

Usage:
    uv run python scripts/factor_portfolio_rebalance.py
    uv run python scripts/factor_portfolio_rebalance.py --top 30 --output data/factor_portfolio.json
    uv run python scripts/factor_portfolio_rebalance.py --min-score 4  # Relaxed: 4/6 criteria
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from datetime import UTC, datetime
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("factor_rebalance")


def _load_fundamentals(data_dir: Path) -> dict[str, dict]:
    """Load most recent fundamentals row for each ticker."""
    import pandas as pd

    fundamentals_dir = data_dir / "fundamentals"
    if not fundamentals_dir.exists():
        logger.error("Fundamentals directory not found: %s", fundamentals_dir)
        sys.exit(1)

    ticker_data: dict[str, dict] = {}
    for pq in sorted(fundamentals_dir.glob("*.parquet")):
        ticker = pq.stem
        try:
            df = pd.read_parquet(pq)
            if df.empty:
                continue
            # Take most recent row
            row = df.sort_values("date").iloc[-1].to_dict()
            # Clean NaN → None for JSON
            ticker_data[ticker] = {
                k: (None if isinstance(v, float) and math.isnan(v) else v)
                for k, v in row.items()
                if k != "date"
            }
        except Exception:
            logger.debug("Failed to load fundamentals for %s", ticker, exc_info=True)

    return ticker_data


def _load_sector_map() -> dict[str, str]:
    """Load GICS sector map from universe module."""
    from sibyl.domains.equities.data.universe import EquityUniverse

    return EquityUniverse().sector_map


def main() -> None:
    parser = argparse.ArgumentParser(description="Factor portfolio rebalance")
    parser.add_argument(
        "--data-dir",
        default="data/equities",
        help="Equities data directory",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=25,
        help="Number of top stocks to select",
    )
    parser.add_argument(
        "--min-score",
        type=int,
        default=6,
        help="Minimum quality score (0-6, default 6 = all criteria)",
    )
    parser.add_argument(
        "--output",
        default="data/factor_portfolio.json",
        help="Output file for target weights",
    )
    args = parser.parse_args()

    data_dir = Path(args.data_dir)
    output_path = Path(args.output)

    # Load data
    logger.info("Loading fundamentals from %s", data_dir)
    ticker_data = _load_fundamentals(data_dir)
    logger.info("Loaded fundamentals for %d tickers", len(ticker_data))

    sector_map = _load_sector_map()
    logger.info("Loaded sector map for %d tickers", len(sector_map))

    # Screen
    from sibyl.domains.equities.quality_screen import QualityScreen

    screen = QualityScreen()
    results = screen.screen_universe(ticker_data, sector_map=sector_map)

    # Filter by min score and sort by score descending
    qualified = [(ticker, r) for ticker, r in results if r.score >= args.min_score]
    qualified.sort(key=lambda x: (-x[1].score, x[0]))

    logger.info(
        "Screening: %d/%d pass score >= %d",
        len(qualified),
        len(ticker_data),
        args.min_score,
    )

    if not qualified:
        logger.warning("No tickers pass the quality screen. Try --min-score 4")
        sys.exit(0)

    # Select top N
    selected = qualified[: args.top]
    weight = 1.0 / len(selected)

    # Build portfolio
    portfolio = {
        "generated": datetime.now(UTC).isoformat(),
        "strategy": "quality_factor",
        "n_screened": len(ticker_data),
        "n_qualified": len(qualified),
        "n_selected": len(selected),
        "min_score": args.min_score,
        "weight_per_ticker": round(weight, 6),
        "holdings": {},
    }

    hdr = (
        f"\n{'Ticker':<8} {'Score':>5} {'ROIC':>7}"
        f" {'P/E':>7} {'FCF Yld':>8}"
        f" {'Alt-Z':>7} {'Sector'}"
    )
    print(hdr)
    print("-" * 65)

    for ticker, r in selected:
        portfolio["holdings"][ticker] = {
            "weight": round(weight, 6),
            "score": r.score,
            "criteria": r.criteria,
        }
        sector = sector_map.get(ticker, "?")[:15]
        roic = r.details.get("roic", float("nan"))
        pe = r.details.get("pe", float("nan"))
        fcf = r.details.get("fcf_yield", float("nan"))
        az = r.details.get("altman_z", float("nan"))
        print(
            f"{ticker:<8} {r.score:>5.0f} {roic:>7.1%} {pe:>7.1f} {fcf:>8.1%} {az:>7.1f} {sector}"
        )

    # Score distribution summary
    score_dist: dict[int, int] = {}
    for _, r in results:
        s = int(r.score)
        score_dist[s] = score_dist.get(s, 0) + 1

    print(f"\nScore distribution (all {len(results)} tickers):")
    for s in sorted(score_dist):
        print(f"  Score {s}: {score_dist[s]} tickers")

    # Save
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(portfolio, indent=2) + "\n")
    logger.info("Saved %d-stock portfolio to %s", len(selected), output_path)


if __name__ == "__main__":
    main()
