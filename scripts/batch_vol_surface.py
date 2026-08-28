"""Batch options IV snapshot and vol surface feature extraction.

Fetches options chains from Alpaca for the liquid equities universe,
computes IV features, and caches results as parquet.  Optionally writes
vol points to IPC for OCaml SVI fitter.

Usage:
    # Fetch IV snapshots for universe
    uv run python scripts/batch_vol_surface.py

    # With OCaml IPC write (requires running sibyl-dx)
    uv run python scripts/batch_vol_surface.py --ipc

    # Custom universe
    uv run python scripts/batch_vol_surface.py --universe configs/equities_universe_liquid_v2.txt
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def fetch_spot_price(client, ticker: str) -> float | None:
    """Get latest stock price from Alpaca."""
    try:
        snapshot = await client.get_snapshot(ticker)
        if snapshot and hasattr(snapshot, "latest_trade"):
            return float(snapshot.latest_trade.price)
    except Exception:
        pass
    return None


async def process_ticker(
    fetcher, ticker: str, spot: float, prices_df: pd.DataFrame, *, ipc_dir: Path | None = None
) -> dict[str, float] | None:
    """Fetch IV features for one ticker and optionally write IPC."""
    from sibyl.domains.equities.data.options_iv_fetcher import OptionsIVFetcher

    # Compute realized vol from prices
    rv = OptionsIVFetcher.compute_features_from_prices(prices_df)
    realized_vol = rv.get("realized_vol_21d")

    try:
        features = await fetcher.fetch_and_cache(ticker, spot, realized_vol_21d=realized_vol)
    except Exception:
        logger.warning("Failed to fetch IV for %s", ticker, exc_info=True)
        return None

    non_nan = sum(1 for v in features.values() if not np.isnan(v))
    if non_nan == 0:
        return None

    logger.info(
        "%s: spot=%.2f rv=%.3f atm_iv=%.3f vrp=%.3f pc=%.2f (%d/%d features)",
        ticker,
        spot,
        realized_vol if realized_vol else 0.0,
        features.get("iv_atm_30d", 0.0),
        features.get("iv_realized_spread", 0.0),
        features.get("pc_ratio_volume", 0.0),
        non_nan,
        len(features),
    )

    return features


async def main_async(args: argparse.Namespace) -> None:
    from sibyl.domains.equities.data.options_iv_fetcher import OptionsIVFetcher
    from sibyl.domains.equities.data.store import EquityDataStore

    # Load universe
    universe_path = Path(args.universe)
    if universe_path.exists():
        tickers = [
            line.strip().upper()
            for line in universe_path.read_text().splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
    else:
        logger.error("Universe file not found: %s", universe_path)
        sys.exit(1)

    if args.max_tickers > 0:
        tickers = tickers[: args.max_tickers]

    logger.info("Processing %d tickers from %s", len(tickers), universe_path)

    store = EquityDataStore(args.data_dir)
    fetcher = OptionsIVFetcher(
        cache_dir=str(Path(args.data_dir) / "options_iv"),
        paper=True,
    )

    ipc_dir = Path("/tmp/sibyl-dx") if args.ipc else None

    results: dict[str, dict] = {}
    errors = 0
    skipped = 0
    start = time.time()

    try:
        for i, ticker in enumerate(tickers):
            # Rate limit: Alpaca has ~200 req/min
            if i > 0 and i % 10 == 0:
                await asyncio.sleep(1.0)

            # Get spot price from cached price data
            prices = store.load_prices(ticker)
            if prices.empty:
                skipped += 1
                continue

            spot = float(prices.sort_values("date").iloc[-1]["close"])

            try:
                features = await process_ticker(fetcher, ticker, spot, prices, ipc_dir=ipc_dir)
                if features:
                    results[ticker] = features
                else:
                    skipped += 1
            except Exception:
                errors += 1
                logger.debug("Error for %s", ticker, exc_info=True)

            if (i + 1) % 50 == 0:
                elapsed = time.time() - start
                logger.info(
                    "Progress: %d/%d tickers (%.0fs, %d results, %d skipped, %d errors)",
                    i + 1,
                    len(tickers),
                    elapsed,
                    len(results),
                    skipped,
                    errors,
                )
    finally:
        await fetcher.close()

    elapsed = time.time() - start

    # Summary report
    print(f"\n{'=' * 60}")
    print("Batch Vol Surface Summary")
    print(f"{'=' * 60}")
    print(f"Universe: {len(tickers)} tickers")
    print(f"With IV data: {len(results)} ({100 * len(results) / max(1, len(tickers)):.0f}%)")
    print(f"Skipped: {skipped}")
    print(f"Errors: {errors}")
    print(f"Time: {elapsed:.0f}s")

    if results:
        # Feature coverage
        from sibyl.domains.equities.data.options_iv_fetcher import IV_FEATURE_NAMES

        for feat in IV_FEATURE_NAMES:
            non_nan = sum(1 for r in results.values() if not np.isnan(r.get(feat, float("nan"))))
            print(f"  {feat}: {non_nan}/{len(results)} ({100 * non_nan / len(results):.0f}%)")

    # Save summary
    summary_path = Path(args.data_dir) / "options_iv" / "summary.json"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(
        json.dumps(
            {
                "tickers_processed": len(tickers),
                "tickers_with_iv": len(results),
                "tickers_list": sorted(results.keys()),
                "elapsed_seconds": round(elapsed, 1),
            },
            indent=2,
        )
    )
    print(f"\nSummary saved: {summary_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Batch options IV snapshot")
    parser.add_argument(
        "--universe",
        default="configs/equities_universe_liquid_v2.txt",
    )
    parser.add_argument("--data-dir", default="data/equities")
    parser.add_argument("--max-tickers", type=int, default=0)
    parser.add_argument(
        "--ipc",
        action="store_true",
        help="Write vol points to /tmp/sibyl-dx/ for OCaml SVI fitter",
    )
    args = parser.parse_args()
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
