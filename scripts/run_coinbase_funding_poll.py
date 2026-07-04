#!/usr/bin/env python3
"""scripts/run_coinbase_funding_poll.py — Coinbase CFTC perp-style funding poller.

Measurement-only; no execution path exists.  Calls the public keyless endpoint:
  GET https://api.coinbase.com/api/v3/brokerage/market/products?product_type=FUTURE

On any fetch or parse failure the script exits 0 with a skip message — the timer
must never loop red.  Starvation surfaces via measurement-scoreboard skip counters.

Usage (oneshot; driven by sibyl-coinbase-funding.timer):
  python run_coinbase_funding_poll.py [--out-dir PATH]
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

# Absolute default derived from the repo root — avoids cwd-dependent deploy bugs.
_REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = _REPO_ROOT / "data" / "coinbase_funding"


async def main(out_dir: Path = DEFAULT_OUT_DIR) -> None:
    """Fetch, parse, and append Coinbase funding rows.

    Parameters
    ----------
    out_dir:
        Directory for per-date JSONL files.  Created on first run.
    """
    from sibyl.trading.basis.coinbase_series import (
        append_rows,
        fetch_products,
        parse_products,
    )

    now = datetime.now(tz=UTC)

    try:
        payload = await fetch_products()
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"status": "SKIP", "reason": f"fetch failed: {exc}"}))
        return

    try:
        rows = parse_products(payload, now=now)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"status": "SKIP", "reason": f"parse failed: {exc}"}))
        return

    if not rows:
        print(json.dumps({"status": "SKIP", "reason": "no matching CDE products parsed"}))
        return

    try:
        out_path = append_rows(rows, out_dir)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"status": "SKIP", "reason": f"append failed: {exc}"}))
        return

    print(json.dumps({"status": "OK", "rows": len(rows), "path": str(out_path)}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Coinbase funding series poller")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Output directory for JSONL files (default: {DEFAULT_OUT_DIR})",
    )
    args = parser.parse_args()
    asyncio.run(main(out_dir=args.out_dir))
