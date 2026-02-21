#!/usr/bin/env python3
"""Diagnostic script to trace why paper trading produces zero signals.

Simulates the prediction + pricing pipeline for one cycle and reports
exactly what each component produces.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# Add src to path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


async def main() -> None:
    from sibyl.domains.crypto.data.fetcher import CryptoDataFetcher
    from sibyl.domains.crypto.data.price_service import CryptoPriceService
    from sibyl.domains.crypto.data.store import CryptoDataStore
    from sibyl.domains.crypto.model import CryptoPredictionModel
    from sibyl.domains.crypto.parser import CryptoContractParser
    from sibyl.domains.crypto.contract_generator import generate_paper_contracts
    from sibyl.execution.price_feed import PaperPriceFeed, _bs_prob, _DEFAULT_VOL, _DEFAULT_RISK_FREE
    from sibyl.markets.paper_client import PaperMarketClient
    from datetime import UTC, datetime
    import math

    print("=" * 70)
    print("SIBYL PAPER TRADING DIAGNOSTIC")
    print("=" * 70)

    # --- Step 1: Load price data ---
    print("\n[1] Loading price data...")
    store = CryptoDataStore("data/crypto")
    fetcher = CryptoDataFetcher()
    service = CryptoPriceService(store, fetcher, interval="1h")

    for asset in ("BTC", "ETH"):
        n = await service.refresh(asset)
        prices = service.get_prices(asset)
        if prices.empty:
            print(f"  {asset}: NO DATA - price service empty!")
        else:
            spot = float(prices["close"].iloc[-1])
            print(f"  {asset}: {len(prices)} bars, spot=${spot:,.0f}, "
                  f"range=[{prices['close'].min():,.0f} - {prices['close'].max():,.0f}]")
            print(f"        latest bar: {prices.index[-1]}")

    # --- Step 2: Generate paper contracts ---
    print("\n[2] Generating paper contracts...")
    btc_prices = service.get_prices("BTC")
    eth_prices = service.get_prices("ETH")
    btc_spot = float(btc_prices["close"].iloc[-1]) if not btc_prices.empty else 0
    eth_spot = float(eth_prices["close"].iloc[-1]) if not eth_prices.empty else 0

    contracts = generate_paper_contracts(
        spot_prices={"BTC": btc_spot, "ETH": eth_spot},
    )
    print(f"  Generated {len(contracts)} contracts")
    for c in contracts[:4]:
        print(f"    {c}")
    if len(contracts) > 4:
        print(f"    ... and {len(contracts) - 4} more")

    # --- Step 3: Parse contracts ---
    print("\n[3] Parsing contracts...")
    parser = CryptoContractParser()
    for c in contracts:
        meta = parser.parse(c)
        if meta is None:
            print(f"  {c}: PARSE FAILED!")
        else:
            print(f"  {c}: domain={meta.domain}, type={meta.contract_type}, "
                  f"asset={meta.extra.get('asset')}, strike={meta.extra.get('strike')}")

    # --- Step 4: Load ML model ---
    print("\n[4] Loading crypto model...")
    model = CryptoPredictionModel(model_dir="models/crypto_v6")
    model.load()
    print(f"  ML loaded: {model.is_ml}")
    if model.is_ml:
        print(f"  Features: {len(model._feature_names)}")
        print(f"  Platt: {model._platt}")

    # --- Step 5: Test via REGISTRY path (mimics actual live trader) ---
    print("\n[5] Testing via DomainRegistry path (mimics live trader)...")

    from sibyl.config.loader import load_config
    from sibyl.cli.factory import create_domain_registry

    config = load_config("configs/paper_crypto.toml")
    registry = create_domain_registry(config, ["crypto"], price_service=service)

    print(f"  Registry plugins: {list(registry._plugins.keys())}")
    print(f"  Registry parsers: {[(n, type(p).__name__) for n, p in registry._parsers]}")

    # Test each contract through the registry path
    print("\n[5b] Prediction vs Market Price (REGISTRY PATH):")
    print("-" * 70)
    print(f"  {'Contract':<35} {'Model':>8} {'Market':>8} {'Edge':>8} {'Type':>10}")
    print("-" * 70)

    for contract_id in contracts:
        # Step A: Parse via registry (like _get_prediction line 432)
        meta = registry.parse_contract(contract_id)
        if meta is None:
            print(f"  {contract_id}: REGISTRY PARSE FAILED!")
            continue

        # Step B: Get model via registry (like _get_prediction line 436)
        reg_model = registry.get_model_for_contract(contract_id)
        if reg_model is None:
            print(f"  {contract_id}: NO MODEL from registry!")
            continue

        # Step C: Get plugin context (like _get_prediction line 442-443)
        plugin = registry.get_plugin(contract_id)
        if plugin is None:
            print(f"  {contract_id}: NO PLUGIN from registry!")
            continue

        domain_ctx = plugin.get_prediction_context(meta)
        if not domain_ctx:
            print(f"  {contract_id}: EMPTY CONTEXT from plugin!")
            continue

        has_prices = "prices" in domain_ctx
        prices_len = len(domain_ctx["prices"]) if has_prices else 0

        # Step D: Predict via registry model (like _get_prediction line 445)
        try:
            result = reg_model.predict_full(contract_id, meta, **domain_ctx)
        except Exception as e:
            print(f"  {contract_id}: PREDICT FAILED: {e}")
            continue

        model_prob = result.get("probability", 0.5)
        model_conf = result.get("confidence", 0.0)
        model_type = result.get("model_type", "?")

        # Market price (BS from PaperPriceFeed)
        asset = meta.extra.get("asset", "BTC")
        strike = meta.extra.get("strike", 0)
        year = meta.extra.get("expiry_year", 2026)
        month = meta.extra.get("expiry_month", 6)
        day = meta.extra.get("expiry_day", 15)
        try:
            expiry = datetime(year, month, day, 23, 59, 59, tzinfo=UTC)
        except ValueError:
            print(f"  {contract_id}: SKIP (bad expiry)")
            continue

        now = datetime.now(UTC)
        tte = max(0.0, (expiry - now).total_seconds() / (86400.0 * 365.25))
        vol = _DEFAULT_VOL.get(asset, 0.65)
        market_prob = _bs_prob(spot, strike, tte, vol)
        if meta.contract_type == "price_below":
            market_prob = 1.0 - market_prob
        market_cents = max(1, min(99, round(market_prob * 100)))

        model_cents = round(model_prob * 100)
        edge = model_cents - market_cents

        flag = " <-- TRADEABLE" if abs(edge) >= 5 else ""
        extra = f" [prices={prices_len}]" if model_type == "crypto_baseline" else ""
        print(f"  {contract_id:<35} {model_cents:>5}¢  {market_cents:>5}¢  {edge:>+5}¢  {model_type:>10}{flag}{extra}")

    # --- Step 6: Summary ---
    print("\n" + "=" * 70)
    print("DIAGNOSIS SUMMARY:")
    print("  If you see 'crypto_ml' above → ML path is working.")
    print("  If you see 'crypto_baseline' → ML fell to BS fallback → edge ≈ 0.")
    print("  If you see PARSE/MODEL/PLUGIN/CONTEXT failures → wiring bug.")
    print("  If 'crypto_ml' but no TRADEABLE → XGBoost agrees with BS (rare).")


if __name__ == "__main__":
    asyncio.run(main())
