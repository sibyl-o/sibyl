#!/usr/bin/env python3
"""Test Polymarket connection and validate API credentials.

Usage:
    uv run python scripts/test_polymarket_connection.py

Tests (in order):
    1. Env vars present and valid format
    2. Gamma API connectivity (public, no auth)
    3. CLOB API connectivity (public orderbook)
    4. Authenticated balance check
    5. Authenticated positions check
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

# Load .env
env_path = Path(__file__).resolve().parent.parent / ".env"
if env_path.exists():
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, val = line.partition("=")
            val = val.strip().strip('"').strip("'")
            os.environ.setdefault(key.strip(), val)


def check(label: str, ok: bool, detail: str = "") -> bool:
    status = "\033[32mPASS\033[0m" if ok else "\033[31mFAIL\033[0m"
    msg = f"  [{status}] {label}"
    if detail:
        msg += f" — {detail}"
    print(msg)
    return ok


async def main() -> int:
    print("=" * 60)
    print("  Polymarket Connection Test")
    print("=" * 60)
    print()
    failures = 0

    # --- Step 1: Env vars ---
    print("1. Environment Variables")
    api_key = os.environ.get("POLYMARKET_API_KEY", "")
    api_secret = os.environ.get("POLYMARKET_API_SECRET", "")
    passphrase = os.environ.get("POLYMARKET_PASSPHRASE", "")
    address = os.environ.get("POLYMARKET_ADDRESS", "")

    if not check("POLYMARKET_API_KEY set", bool(api_key)):
        failures += 1
    if not check("POLYMARKET_API_SECRET set", bool(api_secret)):
        failures += 1
    if not check("POLYMARKET_PASSPHRASE set", bool(passphrase)):
        failures += 1
    if not check(
        "POLYMARKET_ADDRESS format",
        address.startswith("0x") and len(address) == 42,
        address[:10] + "..." if address else "not set",
    ):
        failures += 1

    if failures:
        print(f"\n  {failures} env var(s) missing. Run: python scripts/setup_polymarket_creds.py")
        return 1

    print()

    # --- Step 2: Gamma API (public) ---
    print("2. Gamma API (public, no auth)")
    import httpx

    try:
        async with httpx.AsyncClient(timeout=15) as http:
            resp = await http.get(
                "https://gamma-api.polymarket.com/markets",
                params={"active": "true", "closed": "false", "limit": "1"},
            )
            resp.raise_for_status()
            markets = resp.json()
            market_count = len(markets) if isinstance(markets, list) else 0
            check("Gamma API reachable", True, f"got {market_count} market(s)")
    except Exception as e:
        check("Gamma API reachable", False, str(e))
        failures += 1

    print()

    # --- Step 3: CLOB orderbook (public) ---
    print("3. CLOB API (public orderbook)")
    try:
        # Get a real token ID from Gamma first
        async with httpx.AsyncClient(timeout=15) as http:
            resp = await http.get(
                "https://gamma-api.polymarket.com/markets",
                params={"active": "true", "closed": "false", "limit": "1"},
            )
            resp.raise_for_status()
            markets = resp.json()
            token_ids = markets[0].get("clobTokenIds", "")
            if isinstance(token_ids, str):
                token_ids = token_ids.strip("[]").split(",")
            token_id = token_ids[0].strip().strip('"')

            # Fetch orderbook
            resp = await http.get(
                "https://clob.polymarket.com/book",
                params={"token_id": token_id},
            )
            resp.raise_for_status()
            book = resp.json()
            bids = len(book.get("bids", []))
            asks = len(book.get("asks", []))
            check("CLOB orderbook", True, f"token={token_id[:12]}... bids={bids} asks={asks}")
    except Exception as e:
        check("CLOB orderbook", False, str(e))
        failures += 1

    print()

    # --- Step 4: Authenticated — Sibyl client ---
    print("4. Authenticated Requests (Sibyl PolymarketClient)")
    try:
        from sibyl.exchanges.polymarket.auth import PolymarketAuth
        from sibyl.exchanges.polymarket.client import PolymarketClient

        auth = PolymarketAuth.from_env()
        check("Auth loaded", True, f"key={auth.api_key[:8]}...")
    except Exception as e:
        check("Auth loaded", False, str(e))
        failures += 1
        print(f"\n  Cannot proceed without auth. Total failures: {failures}")
        return 1

    client = PolymarketClient(auth=auth)
    try:
        balance = await client.get_balance_cents()
        check("Balance check", True, f"${balance / 100:.2f} USDC")
    except Exception as e:
        check("Balance check", False, str(e))
        failures += 1

    try:
        positions = await client.get_positions()
        check("Positions check", True, f"{len(positions)} open position(s)")
    except Exception as e:
        check("Positions check", False, str(e))
        failures += 1

    await client.close()

    print()

    # --- Step 5: Compare command (scanner test) ---
    print("5. Cross-Exchange Scanner (Gamma API)")
    try:
        from sibyl.domains.crypto.polymarket_scanner import PolymarketCryptoScanner

        async with httpx.AsyncClient(timeout=30) as http:
            scanner = PolymarketCryptoScanner(gamma_http=http)
            summary = await scanner.scan(active_only=True)
            msg = (
                f"found {summary.markets_found} crypto markets across "
                f"{summary.events_searched} events"
            )
            check("Polymarket scanner", True, msg)
    except Exception as e:
        check("Polymarket scanner", False, str(e))
        failures += 1

    # --- Summary ---
    print()
    print("=" * 60)
    if failures == 0:
        print("  \033[32mAll checks passed! Polymarket is ready.\033[0m")
        print()
        print("  Next steps:")
        print("    sibyl compare --asset BTC     # Cross-exchange comparison")
        print("    sibyl run --exchange polymarket --domain crypto --paper  # Paper trading")
    else:
        print(f"  \033[31m{failures} check(s) failed.\033[0m See above for details.")
    print("=" * 60)

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
