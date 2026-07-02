#!/usr/bin/env python3
"""Test the Tradier connection and exercise the TradierClient end-to-end.

Usage:
    uv run python scripts/test_tradier_connection.py

Reads TRADIER_ACCESS_TOKEN / TRADIER_ACCOUNT_ID / TRADIER_SANDBOX from the
environment (falling back to the repo-root .env). Every check goes through the
real ``TradierClient`` — so a PASS proves the adapter (not just the raw API)
works against the configured environment.

Tests (in order):
    1. TradierAuth.from_env() resolves token + account + host
    2. get_balance_cents()            -> account equity
    3. get_account_summary()          -> equity / buying power
    4. get_market_data("AAPL")        -> live quote (bid/ask/last)
    5. get_contract("AAPL")           -> instrument metadata
    6. get_option_expirations("AAPL") -> expiration ladder
    7. get_option_chain(...)          -> chain rows carry greeks
    8. get_positions()                -> parses (empty is OK on a fresh account)
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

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
    print("  Tradier Connection Test")
    print("=" * 60)
    print()
    failures = 0

    # 1. Auth from env
    print("1. TradierAuth.from_env()")
    try:
        from sibyl.exchanges.tradier.auth import TradierAuth

        auth = TradierAuth.from_env()
        failures += not check(
            "credentials resolved",
            bool(auth.access_token and auth.account_id),
            f"account={auth.account_id} sandbox={auth.sandbox} base={auth.base_url}",
        )
    except Exception as e:  # noqa: BLE001
        check("credentials resolved", False, str(e))
        print("\n  Cannot continue without credentials. Set TRADIER_ACCESS_TOKEN +")
        print("  TRADIER_ACCOUNT_ID (see .env.example).")
        return 1

    from sibyl.exchanges.tradier.client import TradierClient

    client = TradierClient(auth=auth)
    try:
        # 2. Balance
        print("2. get_balance_cents()")
        try:
            bal = await client.get_balance_cents()
            failures += not check("balance", bal > 0, f"${bal / 100:,.2f}")
        except Exception as e:  # noqa: BLE001
            failures += not check("balance", False, str(e))

        # 3. Account summary
        print("3. get_account_summary()")
        try:
            summ = await client.get_account_summary()
            failures += not check(
                "account summary",
                summ.total_equity_cents > 0,
                f"equity=${summ.total_equity_cents / 100:,.2f} "
                f"buying_power=${summ.available_cents / 100:,.2f}",
            )
        except Exception as e:  # noqa: BLE001
            failures += not check("account summary", False, str(e))

        # 4. Market data
        print("4. get_market_data('AAPL')")
        try:
            md = await client.get_market_data("AAPL")
            ok = md.yes_bid_cents > 0 and md.yes_ask_cents > 0
            failures += not check(
                "AAPL quote",
                ok,
                f"bid={md.yes_bid_cents / 100:.2f} ask={md.yes_ask_cents / 100:.2f} "
                f"last={md.last_price_cents / 100:.2f}",
            )
        except Exception as e:  # noqa: BLE001
            failures += not check("AAPL quote", False, str(e))

        # 5. Contract metadata
        print("5. get_contract('AAPL')")
        try:
            c = await client.get_contract("AAPL")
            failures += not check(
                "AAPL contract",
                c.asset_class in ("us_equity", "etf"),
                f"{c.title} type={c.contract_type} asset_class={c.asset_class}",
            )
        except Exception as e:  # noqa: BLE001
            failures += not check("AAPL contract", False, str(e))

        # 6. Option expirations
        print("6. get_option_expirations('AAPL')")
        expirations: list[str] = []
        try:
            expirations = await client.get_option_expirations("AAPL")
            detail = f"{len(expirations)} dates, first={expirations[:1]}"
            failures += not check("expirations", len(expirations) > 0, detail)
        except Exception as e:  # noqa: BLE001
            failures += not check("expirations", False, str(e))

        # 7. Option chain w/ greeks
        print("7. get_option_chain('AAPL', <first expiry>, greeks=True)")
        try:
            if expirations:
                chain = await client.get_option_chain("AAPL", expirations[0], greeks=True)
                has_greeks = any(row.greeks for row in chain)
                failures += not check(
                    "chain + greeks",
                    len(chain) > 0 and has_greeks,
                    f"{len(chain)} contracts, greeks_present={has_greeks}",
                )
            else:
                check("chain + greeks", False, "no expirations to query")
                failures += 1
        except Exception as e:  # noqa: BLE001
            failures += not check("chain + greeks", False, str(e))

        # 8. Positions (empty is fine)
        print("8. get_positions()")
        try:
            positions = await client.get_positions()
            failures += not check("positions parse", True, f"{len(positions)} open position(s)")
        except Exception as e:  # noqa: BLE001
            failures += not check("positions parse", False, str(e))

    finally:
        await client.close()

    print()
    print("=" * 60)
    if failures == 0:
        print("  \033[32mAll checks passed — Tradier is wired and working.\033[0m")
    else:
        print(f"  \033[31m{failures} check(s) failed.\033[0m")
    print("=" * 60)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
