#!/usr/bin/env python3
"""Options chain service — fetches Alpaca options chains and writes to IPC for OCaml.

Fetches options contracts for portfolio tickers + liquid ETFs (SPY, QQQ, IWM),
filters to 21-45 DTE liquid strikes, fetches snapshots with greeks,
and writes structured JSON to /tmp/sibyl-dx/options_chain.json.

The OCaml DX reads this file to evaluate CSP, iron condor, VRP, and
other options strategies.

Usage:
    uv run python scripts/options_chain_service.py
    uv run python scripts/options_chain_service.py --interval 300 --once
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import signal
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


# OCC option symbol format: up to 6 letters (underlying) + 6 digits
# (YYMMDD expiration) + C|P + 8 digits (strike × 1000). E.g.
# "CDW260515P00125000" = CDW 2026-05-15 $125 put. These can appear as
# position keys in paper_equities_state.json; they are NOT equity
# tickers and must not be passed to Alpaca's underlying-symbol APIs
# (which return 422).
_OCC_OPTION_PATTERN = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")


def _is_occ_option_symbol(symbol: str) -> bool:
    """Return True if `symbol` matches the OCC option contract format."""
    return bool(_OCC_OPTION_PATTERN.match(symbol))


PROJECT_ROOT = Path(__file__).resolve().parent.parent
IPC_DIR = Path("/tmp/sibyl-dx")
CHAIN_FILE = IPC_DIR / "options_chain.json"
FESTINA_UNIVERSE_FILE = PROJECT_ROOT / "configs" / "festina_universe.txt"

# Tickers to fetch chains for: portfolio + liquid ETFs. Used as fallback
# when --universe-file isn't provided or the file is empty. The OCaml
# covered-call / cash-secured-put strategies score against whatever
# tickers are in the IPC file, so widening this list (or pointing at
# configs/festina_universe.txt via --universe-file) directly widens the
# OCaml strategy's tradable universe.
DEFAULT_TICKERS = [
    "SPY",
    "QQQ",
    "IWM",  # ETFs (most liquid options)
    "AAPL",
    "MSFT",
    "NVDA",
    "GOOGL",
    "AMZN",
    "META",
    "TSLA",  # Mega-cap
]


def _load_universe_file(path: Path) -> list[str]:
    """Read newline-separated tickers from `path`, ignoring blanks + comments."""
    if not path.exists():
        return []
    tickers: list[str] = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        tickers.append(line.upper())
    return tickers


async def fetch_chain_for_ticker(
    client: Any,
    ticker: str,
    min_dte: int = 21,
    max_dte: int = 45,
) -> dict[str, Any]:
    """Fetch options chain + snapshots for a single ticker."""
    from datetime import date

    today = date.today()
    min_expiry = (today + timedelta(days=min_dte)).isoformat()
    max_expiry = (today + timedelta(days=max_dte)).isoformat()

    # Get available contracts
    try:
        # Fetch puts and calls separately to avoid limit=100 returning only one type
        contracts = []
        for opt_type in ("put", "call"):
            batch = await client.get_options_chain(
                ticker,
                expiration_date_gte=min_expiry,
                expiration_date_lte=max_expiry,
                option_type=opt_type,
                limit=50,
            )
            contracts.extend(batch)
    except Exception as e:
        logger.warning("Failed to fetch chain for %s: %s", ticker, e)
        return {"underlying": ticker, "contracts": []}

    if not contracts:
        return {"underlying": ticker, "contracts": []}

    # Get snapshots for all contract symbols (batched)
    occ_symbols = [c.symbol for c in contracts if c.status == "active"]
    if not occ_symbols:
        return {"underlying": ticker, "contracts": []}

    snapshots = {}
    # Alpaca limits snapshot requests — batch in groups of 20
    for i in range(0, len(occ_symbols), 20):
        batch = occ_symbols[i : i + 20]
        try:
            batch_snaps = await client.get_options_snapshot(batch)
            snapshots.update(batch_snaps)
        except Exception as e:
            msg = str(e).lower()
            if "429" in msg or "rate" in msg:
                logger.warning("Rate limited on %s, backing off 5s", ticker)
                await asyncio.sleep(5.0)
            else:
                logger.warning("Snapshot batch failed for %s: %s", ticker, e)
        await asyncio.sleep(0.3)  # Rate limit

    # Combine contracts + snapshots
    result_contracts = []
    for c in contracts:
        if c.status != "active":
            continue
        snap = snapshots.get(c.symbol)
        entry: dict[str, Any] = {
            "occ_symbol": c.symbol,
            "underlying": c.underlying_symbol,
            "strike": c.strike_price,
            "expiry": c.expiration_date,
            "type": c.option_type,
        }
        if snap:
            entry.update(
                {
                    "bid": snap.bid_price,
                    "ask": snap.ask_price,
                    "last": snap.last_price,
                    "volume": snap.volume,
                    "oi": snap.open_interest,
                    "iv": snap.implied_volatility,
                    "delta": snap.delta,
                    "gamma": snap.gamma,
                    "theta": snap.theta,
                    "vega": snap.vega,
                }
            )
            # Filter: must have a bid (liquid)
            if snap.bid_price <= 0:
                continue
        else:
            # No snapshot = skip (illiquid)
            continue

        result_contracts.append(entry)

    # Coverage check — alert when most contracts are filtered out (e.g.
    # snapshots empty because free-tier Greeks unavailable, API issue).
    n_total = len(contracts)
    coverage = len(result_contracts) / n_total if n_total > 0 else 0.0
    if n_total > 0 and coverage < 0.10:
        logger.warning(
            "%s: chain coverage degraded — %d/%d contracts have snapshots (%.0f%%). "
            "Check Alpaca snapshot feed and indicative-data subscription.",
            ticker,
            len(result_contracts),
            n_total,
            coverage * 100,
        )
    logger.info(
        "%s: %d contracts (from %d available)", ticker, len(result_contracts), len(contracts)
    )
    return {"underlying": ticker, "contracts": result_contracts}


async def fetch_all_chains(
    tickers: list[str] | None = None,
    min_dte: int = 21,
    max_dte: int = 45,
    universe_file: Path | None = None,
) -> None:
    """Fetch chains for all tickers and write to IPC.

    Resolution order for the ticker universe (deduplicated, preserves order):
      1. Explicit ``tickers`` arg (--tickers CLI flag, comma-separated)
      2. ``universe_file`` contents (--universe-file CLI flag,
         default configs/festina_universe.txt if present)
      3. DEFAULT_TICKERS (10 ETFs + mega-cap fallback)
      4. Augment with paper portfolio positions from
         data/paper_equities_state.json
    """
    from sibyl.exchanges.alpaca.auth import AlpacaAuth
    from sibyl.exchanges.alpaca.client import AlpacaClient

    auth = AlpacaAuth.from_env()
    client = AlpacaClient(auth=auth)

    if tickers:
        resolved = list(tickers)
        source = "--tickers CLI"
    else:
        universe_path = universe_file if universe_file is not None else FESTINA_UNIVERSE_FILE
        universe_tickers = _load_universe_file(universe_path)
        if universe_tickers:
            resolved = list(universe_tickers)
            source = f"universe file {universe_path}"
        else:
            resolved = list(DEFAULT_TICKERS)
            source = "DEFAULT_TICKERS fallback"
    logger.info("universe source: %s (%d tickers before portfolio merge)", source, len(resolved))

    # Also add portfolio tickers from state file
    state_path = PROJECT_ROOT / "data" / "paper_equities_state.json"
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text())
            portfolio_tickers = list(state.get("positions", {}).keys())
            for t in portfolio_tickers:
                # Skip OCC option contract symbols — the state file keys
                # options positions by their OCC symbol (e.g.
                # CDW260515P00125000). Feeding those to Alpaca's
                # /v2/options/contracts?underlying_symbols= gives 422
                # every time. Only pass plain equity tickers through.
                if _is_occ_option_symbol(t):
                    continue
                if t not in resolved:
                    resolved.append(t)
        except Exception:
            pass

    tickers = resolved
    logger.info("Fetching options chains for %d tickers...", len(tickers))

    results = []
    for ticker in tickers:
        chain = await fetch_chain_for_ticker(client, ticker, min_dte, max_dte)
        if chain["contracts"]:
            results.append(chain)
        await asyncio.sleep(0.3)  # Rate limit between tickers

    await client.close()

    # Write to IPC
    IPC_DIR.mkdir(parents=True, exist_ok=True)
    output = {
        "updated_at": datetime.now(UTC).isoformat(),
        "tickers": results,
        "total_contracts": sum(len(t["contracts"]) for t in results),
    }
    tmp = CHAIN_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(output, indent=2, default=str))
    tmp.rename(CHAIN_FILE)

    total = output["total_contracts"]
    logger.info("Wrote %d contracts across %d tickers to %s", total, len(results), CHAIN_FILE)


async def run_loop(
    interval: float,
    tickers: list[str] | None = None,
    universe_file: Path | None = None,
) -> None:
    """Periodic loop."""
    running = True

    def stop(*_: Any) -> None:
        nonlocal running
        running = False

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)

    while running:
        try:
            await fetch_all_chains(tickers, universe_file=universe_file)
        except Exception:
            logger.error("Chain fetch failed", exc_info=True)
        await asyncio.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Options chain service (→ IPC for OCaml)")
    parser.add_argument("--interval", type=float, default=300.0, help="Fetch interval (seconds)")
    parser.add_argument("--once", action="store_true", help="Fetch once and exit")
    parser.add_argument(
        "--tickers",
        type=str,
        default="",
        help="Comma-separated tickers — overrides --universe-file when set.",
    )
    parser.add_argument(
        "--universe-file",
        type=str,
        default="",
        help=(
            "Path to newline-separated ticker file (# comments allowed). "
            f"Defaults to {FESTINA_UNIVERSE_FILE} when present; falls back "
            "to DEFAULT_TICKERS otherwise."
        ),
    )
    args = parser.parse_args()

    for var in ("ALPACA_API_KEY", "ALPACA_API_SECRET"):
        if not os.environ.get(var):
            print(f"{var} not set")
            sys.exit(1)

    tickers = [t.strip() for t in args.tickers.split(",") if t.strip()] or None
    universe_file = Path(args.universe_file) if args.universe_file else None

    if args.once:
        asyncio.run(fetch_all_chains(tickers, universe_file=universe_file))
    else:
        asyncio.run(run_loop(args.interval, tickers, universe_file=universe_file))


if __name__ == "__main__":
    main()
