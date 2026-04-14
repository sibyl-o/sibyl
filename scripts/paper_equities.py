#!/usr/bin/env python3
"""Equities paper trading via Alpaca API.

Scores the universe with the value model, selects top-N tickers,
and submits equal-weight market orders to Alpaca's paper trading API.

Usage:
    uv run python scripts/paper_equities.py
    uv run python scripts/paper_equities.py --top 20 --model models/equities_v7
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

import httpx
import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

PAPER_URL = "https://paper-api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"


def get_headers() -> dict[str, str]:
    return {
        "APCA-API-KEY-ID": os.environ["ALPACA_API_KEY"],
        "APCA-API-SECRET-KEY": os.environ["ALPACA_API_SECRET"],
    }


async def get_account(client: httpx.AsyncClient) -> dict:
    resp = await client.get(f"{PAPER_URL}/v2/account", headers=get_headers())
    resp.raise_for_status()
    return resp.json()


async def get_positions(client: httpx.AsyncClient) -> list[dict]:
    resp = await client.get(f"{PAPER_URL}/v2/positions", headers=get_headers())
    resp.raise_for_status()
    return resp.json()


async def submit_order(
    client: httpx.AsyncClient,
    symbol: str,
    notional: float,
    side: str = "buy",
) -> dict:
    """Submit a notional (dollar-amount) market order."""
    body = {
        "symbol": symbol,
        "notional": str(round(notional, 2)),
        "side": side,
        "type": "market",
        "time_in_force": "day",
    }
    resp = await client.post(
        f"{PAPER_URL}/v2/orders", headers=get_headers(), json=body
    )
    resp.raise_for_status()
    return resp.json()


def score_universe(model_dir: str, top_n: int) -> list[tuple[str, float]]:
    """Score all tickers and return top-N by model score."""
    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.domains.equities.data.universe import EquityUniverse
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

    model_path = Path(model_dir)

    # Detect model type from metadata (XGBoost vs LightGBM)
    meta_path = model_path / "metadata.json"
    model_type = "xgboost"
    if meta_path.exists():
        model_type = json.loads(meta_path.read_text()).get("model_type", "xgboost")

    if model_type == "lambdarank":
        import lightgbm as lgb
        mdl = lgb.Booster(model_file=str(model_path / "model.json"))
    else:
        import xgboost as xgb
        mdl = xgb.XGBRegressor()
        mdl.load_model(str(model_path / "model.json"))
    with open(model_path / "feature_names.json") as f:
        feat_names = json.load(f)

    store = EquityDataStore()
    universe = EquityUniverse()
    extractor = EquitiesFeatureExtractor()

    scores: dict[str, float] = {}
    for ticker in universe.get_tickers():
        prices = store.load_prices(ticker)
        if prices.empty or len(prices) < 30:
            continue
        fundamentals = store.load_fundamentals(ticker)
        fund_dict = None
        if not fundamentals.empty:
            fund_dict = fundamentals.sort_values("date").iloc[-1].to_dict()

        # Load all available UW/FMP data for this ticker
        def _load_signals(method_name):
            try:
                df = getattr(store, method_name)(ticker)
                if not df.empty:
                    return df.iloc[-1].to_dict()
            except Exception:
                pass
            return None

        try:
            features = extractor.extract(
                prices=prices,
                fundamentals=fund_dict,
                dark_pool_signals=_load_signals("load_dark_pool"),
                uw_flow_signals=_load_signals("load_uw_flow"),
                uw_insider_signals=_load_signals("load_uw_insider"),
                uw_greeks_signals=_load_signals("load_uw_greeks"),
                uw_volatility_signals=_load_signals("load_uw_volatility"),
                uw_shorts_signals=_load_signals("load_uw_shorts"),
            )
            fv = pd.DataFrame([{fn: features.get(fn, float("nan")) for fn in feat_names}])
            scores[ticker] = float(mdl.predict(fv)[0])
        except Exception:
            continue

    ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)[:top_n]
    return ranked


async def rebalance(
    model_dir: str = "models/equities_v7",
    top_n: int = 20,
    dry_run: bool = False,
) -> None:
    """Score universe, compute target portfolio, execute trades."""
    logger.info("Scoring universe...")
    ranked = score_universe(model_dir, top_n)
    target_tickers = {t for t, _ in ranked}

    logger.info("Top %d picks:", top_n)
    for i, (ticker, score) in enumerate(ranked, 1):
        logger.info("  %2d. %s (score=%.3f)", i, ticker, score)

    async with httpx.AsyncClient(timeout=30.0) as client:
        # Get account
        account = await get_account(client)
        portfolio_value = float(account["portfolio_value"])
        cash = float(account["cash"])
        logger.info("Account: portfolio=$%.2f cash=$%.2f", portfolio_value, cash)

        # Get current positions
        positions = await get_positions(client)
        current_tickers = {p["symbol"] for p in positions}
        current_values = {p["symbol"]: float(p["market_value"]) for p in positions}

        logger.info("Current positions: %d tickers", len(positions))
        for p in positions:
            logger.info(
                "  %s: %s shares @ $%s = $%s (P&L: $%s)",
                p["symbol"], p["qty"], p["avg_entry_price"],
                p["market_value"], p["unrealized_pl"],
            )

        # Compute target allocation (equal weight)
        target_weight = 1.0 / top_n
        target_value_per_stock = portfolio_value * target_weight

        # Sells: close positions not in target
        to_sell = current_tickers - target_tickers
        # Buys: new positions to open
        to_buy = target_tickers - current_tickers

        logger.info("Rebalance: sell %d, buy %d, hold %d",
                     len(to_sell), len(to_buy),
                     len(current_tickers & target_tickers))

        if dry_run:
            logger.info("[DRY RUN] Would sell: %s", sorted(to_sell))
            logger.info("[DRY RUN] Would buy: %s", sorted(to_buy))
            for t in sorted(to_buy):
                logger.info("[DRY RUN]   %s: $%.2f", t, target_value_per_stock)
            return

        # Execute sells first (free up cash)
        for ticker in sorted(to_sell):
            try:
                order = await submit_order(client, ticker, current_values[ticker], side="sell")
                logger.info("SELL %s: order %s", ticker, order.get("id", "?"))
            except Exception as e:
                logger.error("SELL %s failed: %s", ticker, e)
            await asyncio.sleep(0.5)

        # Execute buys
        for ticker in sorted(to_buy):
            try:
                order = await submit_order(client, ticker, target_value_per_stock)
                logger.info("BUY %s: $%.2f order %s", ticker, target_value_per_stock, order.get("id", "?"))
            except Exception as e:
                logger.error("BUY %s failed: %s", ticker, e)
            await asyncio.sleep(0.5)

        logger.info("Rebalance complete.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Equities paper trading via Alpaca")
    parser.add_argument("--model", default="models/equities_v7", help="Model directory")
    parser.add_argument("--top", type=int, default=20, help="Number of stocks")
    parser.add_argument("--dry-run", action="store_true", help="Show trades without executing")
    args = parser.parse_args()

    if not os.environ.get("ALPACA_API_KEY"):
        print("ALPACA_API_KEY not set")
        sys.exit(1)

    asyncio.run(rebalance(model_dir=args.model, top_n=args.top, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
