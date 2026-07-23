"""Fit Student-t distributional parameters per asset for v18 density forecaster.

Extracts forward log-returns at a given horizon, fits vol-scaled Student-t to each asset.
Writes params.json (loc, c, nu per asset) and metadata.json (fit date, sample counts, source).

Usage:
    python scripts/fit_crypto_v18_density.py \\
        --assets BTC,ETH \\
        --interval 1h \\
        --lookback 30 \\
        --horizon-bars 24 \\
        --data-dir data/crypto \\
        --out-dir models/crypto_v18 \\
        --price-lookback-bars 20000
"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)


def fit_params(prices: pd.DataFrame, *, lookback: int, horizon_bars: int) -> dict[str, Any]:
    """Fit vol-scaled Student-t parameters on forward returns at the given horizon.

    Args:
        prices: DataFrame with 'close' column and datetime index.
        lookback: Number of bars to use for EWMA vol estimation.
        horizon_bars: Forward horizon for return target (h-bar ahead).

    Returns:
        dict with keys: loc, c, nu, n (sample count).
    """
    from sibyl.domains.crypto.models.distributional.returns_target import (
        extract_return_targets,
    )
    from sibyl.domains.crypto.models.distributional.studentt import fit_vol_scaled_t

    # Extract targets: one anchor per valid bar (strike_pcts=(1.0,))
    targets = extract_return_targets(
        prices, lookback=lookback, horizon_bars=horizon_bars, close_col="close"
    )

    # Fit vol-scaled Student-t on the extracted returns
    loc, c, nu = fit_vol_scaled_t(targets.y, targets.sigma_hat)

    return {
        "loc": float(loc),
        "c": float(c),
        "nu": float(nu),
        "n": int(len(targets.y)),
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: fit params for multiple assets and write artifacts."""
    parser = argparse.ArgumentParser(
        description="Fit Student-t density parameters for crypto assets."
    )
    parser.add_argument(
        "--assets", required=True, help="Comma-separated asset list (e.g., BTC,ETH)"
    )
    parser.add_argument(
        "--interval", default="1h", help="Bar interval for price data (default: 1h)"
    )
    parser.add_argument(
        "--lookback", type=int, default=30, help="EWMA vol lookback bars (default: 30)"
    )
    parser.add_argument(
        "--horizon-bars",
        type=int,
        default=24,
        help="Forward horizon for return target in bars (default: 24)",
    )
    parser.add_argument(
        "--data-dir", default="data/crypto", help="Data directory (default: data/crypto)"
    )
    parser.add_argument(
        "--out-dir",
        default="models/crypto_v18",
        help="Output directory (default: models/crypto_v18)",
    )
    parser.add_argument(
        "--price-lookback-bars",
        type=int,
        default=20000,
        help="Historical bars to load per asset (default: 20000)",
    )

    args = parser.parse_args(argv)

    # Create output directory
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Initialize price service
    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore(args.data_dir)
    from sibyl.domains.crypto.data.price_service import CryptoPriceService

    service = CryptoPriceService(store, interval=args.interval)

    # Fit params for each asset
    assets = [a.strip().upper() for a in args.assets.split(",")]
    params_by_asset: dict[str, dict[str, Any]] = {}
    metadata_by_asset: dict[str, dict[str, Any]] = {}

    for asset in assets:
        try:
            logger.info(f"Fitting {asset}...")
            prices = service.get_prices(asset, lookback_bars=args.price_lookback_bars)

            if prices.empty:
                logger.warning(f"  No data for {asset}, skipping")
                continue

            params = fit_params(prices, lookback=args.lookback, horizon_bars=args.horizon_bars)

            # Store params: only loc, c, nu for density_v18 constructor
            params_by_asset[asset] = {
                "loc": params["loc"],
                "c": params["c"],
                "nu": params["nu"],
            }

            # Store metadata: n, fit timestamp, source
            metadata_by_asset[asset] = {
                "n": params["n"],
            }

            logger.info(
                f"  Fitted: loc={params['loc']:.6f}, c={params['c']:.6f}, "
                f"nu={params['nu']:.2f}, n={params['n']}"
            )

        except (ValueError, OSError, KeyError) as e:
            logger.error(f"Error fitting {asset}: {e}")
            continue

    # Write params.json (per-asset loc, c, nu only)
    params_json = {
        "assets": params_by_asset,
        "reference_horizon_bars": args.horizon_bars,
        "interval": args.interval,
    }
    params_file = out_dir / "params.json"
    with open(params_file, "w") as f:
        json.dump(params_json, f, indent=2)
    logger.info(f"Wrote {params_file}")

    # Write metadata.json (fit timestamp, sample counts, source)
    metadata_json = {
        "fit_at": datetime.now(UTC).isoformat(),
        "assets": metadata_by_asset,
        "source": f"script={Path(__file__).name} interval={args.interval}",
        "reference_horizon_bars": args.horizon_bars,
        "interval": args.interval,
    }
    metadata_file = out_dir / "metadata.json"
    with open(metadata_file, "w") as f:
        json.dump(metadata_json, f, indent=2)
    logger.info(f"Wrote {metadata_file}")

    return 0


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )
    exit(main())
