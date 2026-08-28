#!/usr/bin/env python3
"""Return funds from Sibyl hot wallet back to Ledger.

Sends all native USDC and remaining POL (minus gas) back to the Ledger
Polygon address.

Usage:
    uv run python scripts/return_funds_to_ledger.py              # Dry-run
    uv run python scripts/return_funds_to_ledger.py --execute     # Actually send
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

LEDGER_ADDRESS = "0x562A1968aE6f791898b767f561FE3fC527095D6E"
NATIVE_USDC = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"
POLYGON_RPC = "https://polygon-bor-rpc.publicnode.com"
CHAIN_ID = 137
USDC_DECIMALS = 6

# ERC-20 function selectors
BALANCE_OF_SELECTOR = "0x70a08231"  # balanceOf(address)
TRANSFER_SELECTOR = "0xa9059cbb"  # transfer(address,uint256)

WALLET_KEY_PATH = Path.home() / ".config" / "sibyl" / "polymarket_wallet.key"

# ── Helpers ────────────────────────────────────────────────────────────


def _green(s: str) -> str:
    return f"\033[32m{s}\033[0m"


def _red(s: str) -> str:
    return f"\033[31m{s}\033[0m"


def _yellow(s: str) -> str:
    return f"\033[33m{s}\033[0m"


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


async def _get_erc20_balance(http: httpx.AsyncClient, token: str, address: str) -> int:
    """Get ERC-20 token balance in atomic units."""
    calldata = BALANCE_OF_SELECTOR + encode(["address"], [address]).hex()
    result = await _rpc_call(http, "eth_call", [{"to": token, "data": calldata}, "latest"])
    return int(result, 16)


async def _get_pol_balance(http: httpx.AsyncClient, address: str) -> int:
    """Get native POL balance in wei."""
    result = await _rpc_call(http, "eth_getBalance", [address, "latest"])
    return int(result, 16)


async def _get_nonce(http: httpx.AsyncClient, address: str) -> int:
    result = await _rpc_call(http, "eth_getTransactionCount", [address, "latest"])
    return int(result, 16)


async def _get_gas_price(http: httpx.AsyncClient) -> int:
    result = await _rpc_call(http, "eth_gasPrice", [])
    return int(result, 16)


async def _send_raw_tx(http: httpx.AsyncClient, signed_raw: bytes) -> str:
    hex_str = "0x" + signed_raw.hex()
    result = await _rpc_call(http, "eth_sendRawTransaction", [hex_str])
    return result


async def _wait_for_receipt(
    http: httpx.AsyncClient, tx_hash: str, *, timeout: int = 120, poll: int = 3
) -> dict:
    start = time.time()
    while time.time() - start < timeout:
        result = await _rpc_call(http, "eth_getTransactionReceipt", [tx_hash])
        if result is not None:
            return result
        print(f"  Waiting for confirmation... ({int(time.time() - start)}s)")
        await asyncio.sleep(poll)
    raise TimeoutError(f"Transaction {tx_hash} not confirmed after {timeout}s")


def _fmt_usdc(atomic: int) -> str:
    return f"${atomic / 10**USDC_DECIMALS:.6f}"


def _fmt_pol(wei: int) -> str:
    return f"{wei / 10**18:.6f} POL"


# ── Main ───────────────────────────────────────────────────────────────


async def main() -> int:
    parser = argparse.ArgumentParser(description="Return funds from Sibyl wallet to Ledger")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually send (default: dry-run only)",
    )
    args = parser.parse_args()
    execute = args.execute

    print("=" * 60)
    print("  Return Funds: Sibyl Wallet → Ledger")
    print("=" * 60)
    if not execute:
        print(f"  {_yellow('DRY-RUN MODE')} — add --execute to actually send")
    else:
        print(f"  {_red('LIVE MODE')} — transactions will be broadcast!")
    print()

    # ── Load wallet ────────────────────────────────────────────────

    if not WALLET_KEY_PATH.exists():
        print(f"  {_red('FAIL')} Wallet key not found: {WALLET_KEY_PATH}")
        return 1

    private_key = WALLET_KEY_PATH.read_text().strip()
    account = Account.from_key(private_key)
    address = account.address

    print(f"  From (Sibyl):  {address}")
    print(f"  To (Ledger):   {LEDGER_ADDRESS}")
    print()

    async with httpx.AsyncClient() as http:
        # ── Check balances ─────────────────────────────────────────

        print("1. Current Balances (Sibyl wallet)")

        usdc_balance = await _get_erc20_balance(http, NATIVE_USDC, address)
        pol_balance = await _get_pol_balance(http, address)

        print(f"  Native USDC:  {_fmt_usdc(usdc_balance)}")
        print(f"  POL (gas):    {_fmt_pol(pol_balance)}")
        print()

        if usdc_balance == 0 and pol_balance == 0:
            print(f"  {_yellow('Nothing to send')} — wallet is empty")
            return 0

        # ── Estimate gas costs ─────────────────────────────────────

        gas_price = await _get_gas_price(http)
        nonce = await _get_nonce(http, address)

        # ERC-20 transfer: ~65,000 gas. Native POL transfer: 21,000 gas.
        usdc_transfer_gas = 65_000
        pol_transfer_gas = 21_000
        usdc_gas_cost = usdc_transfer_gas * gas_price
        pol_gas_cost = pol_transfer_gas * gas_price
        total_gas_cost = usdc_gas_cost + pol_gas_cost

        # POL to send back = balance - gas needed for both txs
        pol_to_send = pol_balance - total_gas_cost
        if pol_to_send < 0:
            # Not enough for both txs, just send USDC
            pol_to_send = 0
            total_gas_cost = usdc_gas_cost

        print("2. Transfer Plan")
        print(f"  Gas price:     {gas_price / 10**9:.2f} gwei")
        print(f"  USDC to send:  {_fmt_usdc(usdc_balance)}")
        if pol_to_send > 0:
            print(f"  POL to send:   {_fmt_pol(pol_to_send)}")
        else:
            print("  POL to send:   0 (keeping all for gas)")
        gas_usd = total_gas_cost / 10**18 * 0.25
        print(f"  Gas cost:      {_fmt_pol(total_gas_cost)} (~${gas_usd:.4f})")
        print()

        if not execute:
            print("=" * 60)
            print(f"  {_yellow('DRY-RUN COMPLETE')}")
            print(f"  Would send {_fmt_usdc(usdc_balance)} USDC", end="")
            if pol_to_send > 0:
                print(f" + {_fmt_pol(pol_to_send)} POL", end="")
            print(" to Ledger")
            print()
            print("  To execute for real:")
            print("    uv run python scripts/return_funds_to_ledger.py --execute")
            print("=" * 60)
            return 0

        # ── Step 1: Send USDC ──────────────────────────────────────

        if usdc_balance > 0:
            print("3. Sending USDC")

            transfer_data = (
                TRANSFER_SELECTOR
                + encode(
                    ["address", "uint256"],
                    [LEDGER_ADDRESS, usdc_balance],
                ).hex()
            )

            usdc_tx = {
                "to": NATIVE_USDC,
                "data": transfer_data,
                "value": 0,
                "gas": usdc_transfer_gas,
                "gasPrice": gas_price,
                "nonce": nonce,
                "chainId": CHAIN_ID,
            }

            signed = account.sign_transaction(usdc_tx)
            print(f"  Signed USDC transfer (nonce={nonce})")

            tx_hash = await _send_raw_tx(http, signed.raw_transaction)
            print(f"  Broadcast: {tx_hash}")

            receipt = await _wait_for_receipt(http, tx_hash, timeout=60)
            status = int(receipt.get("status", "0x0"), 16)
            if status != 1:
                print(f"  {_red('FAIL')} USDC transfer reverted!")
                print(f"  Receipt: {receipt}")
                return 1

            gas_used = int(receipt.get("gasUsed", "0x0"), 16)
            print(f"  {_green('OK')} USDC sent (gas used: {gas_used})")
            print()
            nonce += 1

        # ── Step 2: Send remaining POL ─────────────────────────────

        if pol_to_send > 0:
            print("4. Sending remaining POL")

            # Re-check POL balance after USDC tx gas
            current_pol = await _get_pol_balance(http, address)
            pol_to_send = current_pol - (pol_transfer_gas * gas_price)

            if pol_to_send > 0:
                pol_tx = {
                    "to": LEDGER_ADDRESS,
                    "value": pol_to_send,
                    "gas": pol_transfer_gas,
                    "gasPrice": gas_price,
                    "nonce": nonce,
                    "chainId": CHAIN_ID,
                    "data": "0x",
                }

                signed = account.sign_transaction(pol_tx)
                print(f"  Signed POL transfer: {_fmt_pol(pol_to_send)} (nonce={nonce})")

                tx_hash = await _send_raw_tx(http, signed.raw_transaction)
                print(f"  Broadcast: {tx_hash}")

                receipt = await _wait_for_receipt(http, tx_hash, timeout=60)
                status = int(receipt.get("status", "0x0"), 16)
                if status != 1:
                    print(f"  {_red('FAIL')} POL transfer reverted!")
                    return 1

                gas_used = int(receipt.get("gasUsed", "0x0"), 16)
                print(f"  {_green('OK')} POL sent (gas used: {gas_used})")
                print()
            else:
                print("  Skipping — not enough POL left after gas")
                print()

        # ── Final balances ─────────────────────────────────────────

        print("5. Final Balances")

        new_usdc = await _get_erc20_balance(http, NATIVE_USDC, address)
        new_pol = await _get_pol_balance(http, address)

        print("  Sibyl wallet:")
        print(f"    USDC: {_fmt_usdc(new_usdc)}")
        print(f"    POL:  {_fmt_pol(new_pol)}")

        ledger_usdc = await _get_erc20_balance(http, NATIVE_USDC, LEDGER_ADDRESS)
        ledger_pol = await _get_pol_balance(http, LEDGER_ADDRESS)

        print("  Ledger wallet:")
        print(f"    USDC: {_fmt_usdc(ledger_usdc)}")
        print(f"    POL:  {_fmt_pol(ledger_pol)}")
        print()

        print("=" * 60)
        print(f"  {_green('FUNDS RETURNED!')}")
        print("=" * 60)

    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
