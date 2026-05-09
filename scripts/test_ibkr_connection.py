#!/usr/bin/env python3
"""Test IBKR (IB Gateway / TWS) connection and validate the local socket.

Usage:
    uv run python scripts/test_ibkr_connection.py

Tests (in order):
    1. ib_async installed
    2. IBKR env config resolved (host/port/client_id/paper)
    3. TCP socket reachable on host:port
    4. ib_async handshake + account list
    5. Sample equity contract qualification (AAPL via SMART)
"""

from __future__ import annotations

import asyncio
import os
import socket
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
    print("  IBKR Connection Test")
    print("=" * 60)
    print()
    failures = 0

    print("1. ib_async installed")
    try:
        import ib_async  # noqa: F401
    except ImportError as e:
        check("import ib_async", False, str(e))
        print("\nInstall with: uv pip install -e '.[ibkr]'")
        return 1
    check("import ib_async", True, f"v{ib_async.__version__}")
    print()

    print("2. IBKR config")
    from sibyl.exchanges.ibkr.auth import IBKRAuth

    auth = IBKRAuth.from_env()
    check("host", bool(auth.host), auth.host)
    check("port", auth.port > 0, str(auth.port))
    check("client_id", auth.client_id >= 0, str(auth.client_id))
    check("paper", True, str(auth.paper))
    print()

    print("3. TCP socket reachable")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(2.0)
    try:
        sock.connect((auth.host, auth.port))
        check(f"{auth.host}:{auth.port} accepts connections", True)
    except (TimeoutError, OSError) as e:
        check(f"{auth.host}:{auth.port} accepts connections", False, str(e))
        print(
            "\n→ IB Gateway / TWS is not listening. Open IB Gateway, log in, "
            "and ensure API → Settings → Socket port matches."
        )
        return 1
    finally:
        sock.close()
    print()

    print("4. ib_async handshake")
    from ib_async import IB

    ib = IB()
    try:
        await ib.connectAsync(auth.host, auth.port, clientId=auth.client_id, timeout=10)
    except Exception as e:
        check("connectAsync", False, str(e))
        print(
            "\n→ Socket opened but the API handshake failed. Check API → Settings: "
            "'Enable ActiveX and Socket Clients' must be on, 'Read-Only API' must be off, "
            "and 127.0.0.1 must be in 'Trusted IPs'."
        )
        return 1
    check("connectAsync", True)

    accounts = ib.managedAccounts()
    check("managedAccounts() non-empty", bool(accounts), ", ".join(accounts) or "<none>")
    if not accounts:
        failures += 1
    print()

    print("5. Sample contract qualification (AAPL)")
    from ib_async import Stock

    contract = Stock("AAPL", "SMART", "USD")
    try:
        qualified = await ib.qualifyContractsAsync(contract)
        ok = bool(qualified) and qualified[0].conId > 0
        detail = f"conId={qualified[0].conId}" if ok else "no conId returned"
        check("qualify AAPL via SMART", ok, detail)
        if not ok:
            failures += 1
    except Exception as e:
        check("qualify AAPL via SMART", False, str(e))
        failures += 1

    ib.disconnect()
    print()

    print("=" * 60)
    if failures:
        print(f"  RESULT: {failures} failure(s)")
        return 1
    print("  RESULT: all checks passed — Sibyl can talk to IBKR")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
