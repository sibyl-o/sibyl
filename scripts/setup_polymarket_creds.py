#!/usr/bin/env python3
"""Generate Polymarket API credentials from a Polygon wallet private key.

Usage:
    python scripts/setup_polymarket_creds.py

Prerequisites:
    - A Polygon wallet private key (from MetaMask, hardware wallet, etc.)
    - Your funder address (visible at polymarket.com/settings)
    - py-clob-client installed: pip install py-clob-client

This script:
    1. Prompts for your private key (not stored)
    2. Derives API credentials (apiKey, secret, passphrase) via L1 auth
    3. Prints the env vars you need to add to .env

After running, add these to your .env:
    POLYMARKET_API_KEY=...
    POLYMARKET_API_SECRET=...
    POLYMARKET_PASSPHRASE=...
    POLYMARKET_ADDRESS=...
"""

from __future__ import annotations

import getpass
import sys


def main() -> None:
    print("=" * 60)
    print("  Polymarket API Credential Generator")
    print("=" * 60)
    print()
    print("This will derive API credentials from your Polygon wallet.")
    print("Your private key is NOT stored anywhere.\n")

    # Get private key securely (hidden input)
    private_key = getpass.getpass("Enter your Polygon wallet private key (0x...): ").strip()
    if not private_key:
        print("ERROR: No private key provided.")
        sys.exit(1)
    if not private_key.startswith("0x"):
        private_key = "0x" + private_key

    # Get signature type
    print()
    print("Wallet type:")
    print("  0 = EOA (MetaMask, hardware wallet) — needs POL for gas")
    print("  1 = Proxy/Magic (Polymarket email login) — most common")
    sig_type_str = input("Signature type [0/1, default=0]: ").strip() or "0"
    sig_type = int(sig_type_str)

    # Get funder address (only needed for proxy wallets, but good to have)
    prompt = "Funder address (from polymarket.com/settings, or press Enter to skip): "
    funder = input(prompt).strip() or None

    print("\nDeriving credentials...")

    try:
        from py_clob_client.client import ClobClient

        kwargs: dict = {
            "host": "https://clob.polymarket.com",
            "key": private_key,
            "chain_id": 137,
            "signature_type": sig_type,
        }
        if funder:
            kwargs["funder"] = funder

        client = ClobClient(**kwargs)
        creds = client.create_or_derive_api_creds()
    except Exception as e:
        print(f"\nERROR: Failed to derive credentials: {e}")
        print("\nCommon issues:")
        print("  - Invalid private key format")
        print("  - Wrong signature type (try 1 instead of 0)")
        print("  - Network connectivity issue")
        sys.exit(1)

    # Extract the wallet address from the private key
    try:
        from eth_account import Account

        address = Account.from_key(private_key).address
    except ImportError:
        address = "<your-wallet-address>"

    api_key = creds.api_key if hasattr(creds, "api_key") else creds.get("apiKey", "")
    api_secret = creds.secret if hasattr(creds, "secret") else creds.get("secret", "")
    passphrase = creds.passphrase if hasattr(creds, "passphrase") else creds.get("passphrase", "")

    print()
    print("=" * 60)
    print("  SUCCESS! Add these to your .env file:")
    print("=" * 60)
    print()
    print(f'POLYMARKET_API_KEY="{api_key}"')
    print(f'POLYMARKET_API_SECRET="{api_secret}"')
    print(f'POLYMARKET_PASSPHRASE="{passphrase}"')
    print(f'POLYMARKET_ADDRESS="{address}"')
    print()
    print("Then test with: uv run python scripts/test_polymarket_connection.py")


if __name__ == "__main__":
    main()
