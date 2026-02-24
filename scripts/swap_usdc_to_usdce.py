#!/usr/bin/env python3
"""Swap native USDC → USDC.e on Polygon via ParaSwap.

Polymarket requires USDC.e (bridged USDC) but the wallet holds native USDC.
This script uses the ParaSwap aggregator API (no API key needed) to swap
through the best available DEX route.

Usage:
    uv run python scripts/swap_usdc_to_usdce.py              # Dry-run (shows plan)
    uv run python scripts/swap_usdc_to_usdce.py --execute     # Actually execute
    uv run python scripts/swap_usdc_to_usdce.py --amount 50   # Swap only 50 USDC
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from eth_abi import encode
from eth_account import Account

# ── Constants ──────────────────────────────────────────────────────────

NATIVE_USDC = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"
USDC_E = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
POLYGON_RPC = "https://polygon-bor-rpc.publicnode.com"
CHAIN_ID = 137
USDC_DECIMALS = 6

# ERC-20 function selectors
BALANCE_OF_SELECTOR = "0x70a08231"  # balanceOf(address)
APPROVE_SELECTOR = "0x095ea7b3"    # approve(address,uint256)

WALLET_KEY_PATH = Path.home() / ".config" / "sibyl" / "polymarket_wallet.key"

# ── Helpers ────────────────────────────────────────────────────────────


def _green(s: str) -> str:
    return f"\033[32m{s}\033[0m"


def _red(s: str) -> str:
    return f"\033[31m{s}\033[0m"


def _yellow(s: str) -> str:
    return f"\033[33m{s}\033[0m"


def _bold(s: str) -> str:
    return f"\033[1m{s}\033[0m"


async def _rpc_call(http: httpx.AsyncClient, method: str, params: list) -> Any:
    """Make a JSON-RPC call to the Polygon RPC."""
    resp = await http.post(
        POLYGON_RPC,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=30,
    )
    resp.raise_for_status()
    result = resp.json()
    if "error" in result:
        raise RuntimeError(f"RPC error: {result['error']}")
    return result["result"]


async def _get_erc20_balance(
    http: httpx.AsyncClient, token: str, address: str
) -> int:
    """Get ERC-20 token balance in atomic units."""
    # balanceOf(address) — pad address to 32 bytes
    calldata = BALANCE_OF_SELECTOR + encode(["address"], [address]).hex()
    result = await _rpc_call(
        http, "eth_call", [{"to": token, "data": calldata}, "latest"]
    )
    return int(result, 16)


async def _get_pol_balance(http: httpx.AsyncClient, address: str) -> int:
    """Get native POL balance in wei."""
    result = await _rpc_call(http, "eth_getBalance", [address, "latest"])
    return int(result, 16)


async def _get_nonce(http: httpx.AsyncClient, address: str) -> int:
    """Get the next transaction nonce."""
    result = await _rpc_call(
        http, "eth_getTransactionCount", [address, "latest"]
    )
    return int(result, 16)


async def _get_gas_price(http: httpx.AsyncClient) -> int:
    """Get current gas price in wei."""
    result = await _rpc_call(http, "eth_gasPrice", [])
    return int(result, 16)


async def _send_raw_tx(http: httpx.AsyncClient, signed_raw: bytes) -> str:
    """Broadcast a signed transaction. Returns tx hash."""
    # eth_sendRawTransaction expects 0x-prefixed hex
    hex_str = "0x" + signed_raw.hex()
    result = await _rpc_call(http, "eth_sendRawTransaction", [hex_str])
    return result


async def _wait_for_receipt(
    http: httpx.AsyncClient, tx_hash: str, *, timeout: int = 120, poll: int = 3
) -> dict:
    """Poll for transaction receipt until confirmed or timeout."""
    start = time.time()
    while time.time() - start < timeout:
        result = await _rpc_call(http, "eth_getTransactionReceipt", [tx_hash])
        if result is not None:
            return result
        print(f"  Waiting for confirmation... ({int(time.time() - start)}s)")
        await asyncio.sleep(poll)
    raise TimeoutError(f"Transaction {tx_hash} not confirmed after {timeout}s")


def _fmt_usdc(atomic: int) -> str:
    """Format atomic USDC (6 decimals) as human-readable."""
    return f"${atomic / 10**USDC_DECIMALS:.6f}"


def _fmt_pol(wei: int) -> str:
    """Format wei as POL."""
    return f"{wei / 10**18:.6f} POL"


# ── Main ───────────────────────────────────────────────────────────────


async def main() -> int:
    parser = argparse.ArgumentParser(
        description="Swap native USDC → USDC.e on Polygon via ParaSwap"
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually execute the swap (default: dry-run only)",
    )
    parser.add_argument(
        "--amount",
        type=float,
        default=0,
        help="Amount of USDC to swap (default: entire balance)",
    )
    args = parser.parse_args()

    execute = args.execute

    print("=" * 60)
    print("  USDC → USDC.e Swap (Polygon, via ParaSwap)")
    print("=" * 60)
    if not execute:
        print(f"  {_yellow('DRY-RUN MODE')} — add --execute to actually swap")
    else:
        print(f"  {_red('LIVE MODE')} — transactions will be broadcast!")
    print()

    # ── Step 0: Pre-flight ─────────────────────────────────────────

    print("0. Pre-flight Checks")

    # Load private key
    if not WALLET_KEY_PATH.exists():
        print(f"  {_red('FAIL')} Wallet key not found: {WALLET_KEY_PATH}")
        return 1

    private_key = WALLET_KEY_PATH.read_text().strip()
    account = Account.from_key(private_key)
    address = account.address
    print(f"  Wallet: {address}")

    async with httpx.AsyncClient() as http:
        # Check balances
        usdc_balance = await _get_erc20_balance(http, NATIVE_USDC, address)
        usdce_balance = await _get_erc20_balance(http, USDC_E, address)
        pol_balance = await _get_pol_balance(http, address)

        print(f"  Native USDC:  {_fmt_usdc(usdc_balance)}")
        print(f"  USDC.e:       {_fmt_usdc(usdce_balance)}")
        print(f"  POL (gas):    {_fmt_pol(pol_balance)}")
        print()

        if usdc_balance == 0:
            print(f"  {_red('FAIL')} No native USDC to swap")
            return 1

        min_gas_pol = 0.01 * 10**18  # 0.01 POL minimum for gas
        if pol_balance < min_gas_pol:
            print(f"  {_red('FAIL')} Insufficient POL for gas (need >= 0.01 POL)")
            return 1

        # Determine swap amount
        if args.amount > 0:
            swap_amount = int(args.amount * 10**USDC_DECIMALS)
            if swap_amount > usdc_balance:
                print(
                    f"  {_red('FAIL')} Requested {_fmt_usdc(swap_amount)} "
                    f"but only have {_fmt_usdc(usdc_balance)}"
                )
                return 1
        else:
            swap_amount = usdc_balance

        print(f"  Swap amount:  {_fmt_usdc(swap_amount)}")
        print()

        # ── Step 1: Get ParaSwap Quote ─────────────────────────────

        print("1. Getting ParaSwap Price Quote")

        quote_resp = await http.get(
            "https://api.paraswap.io/prices",
            params={
                "srcToken": NATIVE_USDC,
                "destToken": USDC_E,
                "amount": str(swap_amount),
                "srcDecimals": str(USDC_DECIMALS),
                "destDecimals": str(USDC_DECIMALS),
                "side": "SELL",
                "network": str(CHAIN_ID),
            },
            timeout=30,
        )
        if quote_resp.status_code != 200:
            print(f"  {_red('FAIL')} ParaSwap quote failed: {quote_resp.status_code}")
            print(f"  Response: {quote_resp.text[:500]}")
            return 1

        quote_data = quote_resp.json()
        price_route = quote_data.get("priceRoute")
        if not price_route:
            print(f"  {_red('FAIL')} No price route returned")
            print(f"  Response: {quote_data}")
            return 1

        dest_amount = int(price_route["destAmount"])
        slippage_pct = (1 - dest_amount / swap_amount) * 100

        # Read the spender address from API (not hardcoded)
        token_transfer_proxy = price_route.get("tokenTransferProxy", "")
        if not token_transfer_proxy:
            print(f"  {_red('FAIL')} ParaSwap did not return tokenTransferProxy")
            return 1
        print(f"  Approve spender: {token_transfer_proxy}")

        best_route = price_route.get("bestRoute", [{}])
        route_name = "unknown"
        if best_route and best_route[0].get("swaps"):
            first_swap = best_route[0]["swaps"][0]
            if first_swap.get("swapExchanges"):
                route_name = first_swap["swapExchanges"][0].get("exchange", "unknown")

        print(f"  Input:     {_fmt_usdc(swap_amount)} native USDC")
        print(f"  Output:    {_fmt_usdc(dest_amount)} USDC.e")
        print(f"  Slippage:  {slippage_pct:.4f}%")
        print(f"  Route:     {route_name}")

        # Safety: abort if slippage > 1% (stablecoin pair should be ~0.01%)
        if slippage_pct > 1.0:
            print(
                f"  {_red('ABORT')} Slippage {slippage_pct:.2f}% exceeds 1% safety limit!"
            )
            print("  This is unusual for a stablecoin pair. DO NOT proceed.")
            return 1

        print(f"  {_green('OK')} Quote looks good")
        print()

        if not execute:
            print("=" * 60)
            print(
                f"  {_yellow('DRY-RUN COMPLETE')} — "
                f"would swap {_fmt_usdc(swap_amount)} USDC → ~{_fmt_usdc(dest_amount)} USDC.e"
            )
            print()
            print("  To execute for real:")
            print("    uv run python scripts/swap_usdc_to_usdce.py --execute")
            print("=" * 60)
            return 0

        # ── From here on, we're in LIVE mode ───────────────────────

        nonce = await _get_nonce(http, address)
        gas_price = await _get_gas_price(http)
        print(f"  Nonce: {nonce}, Gas price: {gas_price / 10**9:.2f} gwei")
        print()

        # ── Step 2: ERC-20 Approve ─────────────────────────────────

        print("2. Approving ParaSwap to spend USDC")

        approve_data = APPROVE_SELECTOR + encode(
            ["address", "uint256"],
            [token_transfer_proxy, swap_amount],
        ).hex()

        approve_tx = {
            "to": NATIVE_USDC,
            "data": approve_data,
            "value": 0,
            "gas": 60_000,
            "gasPrice": gas_price,
            "nonce": nonce,
            "chainId": CHAIN_ID,
        }

        signed_approve = account.sign_transaction(approve_tx)
        print(f"  Signed approval tx (nonce={nonce})")

        approve_hash = await _send_raw_tx(
            http, signed_approve.raw_transaction
        )
        print(f"  Broadcast: {approve_hash}")

        receipt = await _wait_for_receipt(http, approve_hash, timeout=60)
        status = int(receipt.get("status", "0x0"), 16)
        if status != 1:
            print(f"  {_red('FAIL')} Approval transaction reverted!")
            print(f"  Receipt: {receipt}")
            return 1

        gas_used = int(receipt.get("gasUsed", "0x0"), 16)
        print(f"  {_green('OK')} Approved (gas used: {gas_used})")
        print()

        # ── Step 3: Build Swap Transaction ─────────────────────────

        print("3. Building Swap Transaction")

        build_resp = await http.post(
            f"https://api.paraswap.io/transactions/{CHAIN_ID}",
            params={"ignoreChecks": "true"},
            json={
                "srcToken": NATIVE_USDC,
                "destToken": USDC_E,
                "srcAmount": str(swap_amount),
                "srcDecimals": USDC_DECIMALS,
                "destDecimals": USDC_DECIMALS,
                "priceRoute": price_route,
                "userAddress": address,
                "slippage": 100,  # 1% max slippage in basis points
            },
            timeout=30,
        )
        if build_resp.status_code != 200:
            print(f"  {_red('FAIL')} ParaSwap build failed: {build_resp.status_code}")
            print(f"  Response: {build_resp.text[:500]}")
            return 1

        swap_tx_data = build_resp.json()
        print(f"  Swap to: {swap_tx_data.get('to')}")
        print(f"  Value:   {swap_tx_data.get('value', '0')} wei")
        print()

        # ── Step 4: Sign and Broadcast Swap ────────────────────────

        print("4. Executing Swap")

        swap_nonce = nonce + 1
        swap_tx = {
            "to": swap_tx_data["to"],
            "data": swap_tx_data["data"],
            "value": int(swap_tx_data.get("value", "0")),
            "gas": int(swap_tx_data.get("gas", 300_000)),
            "gasPrice": int(swap_tx_data.get("gasPrice", gas_price)),
            "nonce": swap_nonce,
            "chainId": CHAIN_ID,
        }

        signed_swap = account.sign_transaction(swap_tx)
        print(f"  Signed swap tx (nonce={swap_nonce})")

        swap_hash = await _send_raw_tx(http, signed_swap.raw_transaction)
        print(f"  Broadcast: {swap_hash}")

        receipt = await _wait_for_receipt(http, swap_hash, timeout=120)
        status = int(receipt.get("status", "0x0"), 16)
        if status != 1:
            print(f"  {_red('FAIL')} Swap transaction reverted!")
            print(f"  Receipt: {receipt}")
            return 1

        gas_used = int(receipt.get("gasUsed", "0x0"), 16)
        print(f"  {_green('OK')} Swap confirmed (gas used: {gas_used})")
        print()

        # ── Final: Check balances ──────────────────────────────────

        print("5. Final Balances")

        new_usdc = await _get_erc20_balance(http, NATIVE_USDC, address)
        new_usdce = await _get_erc20_balance(http, USDC_E, address)
        new_pol = await _get_pol_balance(http, address)

        print(f"  Native USDC:  {_fmt_usdc(new_usdc)} (was {_fmt_usdc(usdc_balance)})")
        print(f"  USDC.e:       {_fmt_usdc(new_usdce)} (was {_fmt_usdc(usdce_balance)})")
        print(f"  POL (gas):    {_fmt_pol(new_pol)}")
        print()

        print("=" * 60)
        print(f"  {_green('SWAP COMPLETE!')}")
        print(f"  Next: uv run python scripts/test_polymarket_connection.py")
        print("=" * 60)

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
