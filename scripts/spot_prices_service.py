#!/usr/bin/env python3
"""Spot-price IPC feed — free Alpaca equity quotes → /tmp/sibyl-dx/spot_prices.json.

OCaml side consumes the artifact in `sibyl-dx festina-write` to build
SVI surfaces with real spot prices (replacing the median-strike
approximation in PR #162). Necessary regardless of how options Greeks
are eventually obtained (BS inversion, paid Alpaca OPRA, etc.) — both
paths need a real spot.

Schema (matches the OCaml `Bridge.read_spot_prices` reader):
    {
      "as_of": "2026-05-17T18:42:00.000Z",
      "source": "alpaca",
      "prices": {"AAPL": 248.50, "SPY": 654.32, ...}
    }

Universe: union of `configs/festina_universe.txt` and any tickers
present in `options_chain.json` at startup. Polls Alpaca's free
`/v2/stocks/quotes/latest` batch endpoint (200 symbols/request, well
under the 200 req/min rate limit even at 30s cadence).

Usage:
    uv run python scripts/spot_prices_service.py
    uv run python scripts/spot_prices_service.py --interval 60 --once
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)


PROJECT_ROOT = Path(__file__).resolve().parent.parent
IPC_DIR = Path(os.environ.get("IPC_BASE_DIR", "/tmp/sibyl-dx"))
SPOT_FILE = IPC_DIR / "spot_prices.json"
CHAIN_FILE = IPC_DIR / "options_chain.json"
HEALTH_FILE = IPC_DIR / "spot_prices_health.json"
UNIVERSE_FILE = PROJECT_ROOT / "configs" / "festina_universe.txt"

# Feed name surfaced in webhook alerts + the JSON health artifact.
FEED_NAME = "alpaca_spot"

# When the feed is in a sustained outage (RED), back off the poll cadence so we
# stop hammering a dead/entitlement-blocked endpoint every `--interval`
# seconds. Bounded so recovery is still detected within ~30 min.
OUTAGE_BACKOFF_MULTIPLIER = 3.0
MAX_OUTAGE_INTERVAL_S = 1800.0  # 30 min ceiling on the backed-off interval


def _load_universe() -> list[str]:
    """Festina universe ∪ tickers present in the current options chain."""
    tickers: set[str] = set()
    if UNIVERSE_FILE.exists():
        for line in UNIVERSE_FILE.read_text().splitlines():
            t = line.strip()
            if t and not t.startswith("#"):
                tickers.add(t)
    if CHAIN_FILE.exists():
        try:
            chain = json.loads(CHAIN_FILE.read_text())
            for entry in chain.get("tickers", []):
                u = entry.get("underlying")
                if u:
                    tickers.add(u)
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("options_chain.json read failed (continuing): %s", exc)
    return sorted(tickers)


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON to path via tmp + rename — matches the bridge.py
    atomic-write contract OCaml's `Bridge.atomic_write` expects."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(path)


async def _fetch_quotes(client: Any, tickers: list[str]) -> dict[str, float]:
    """Return mid-price in dollars for each ticker that Alpaca returns.

    Uses the existing `get_batch_quotes` method which chunks at 200
    symbols/request and returns `MarketData` (last_price_cents = mid of
    bid/ask).
    """
    data = await client.get_batch_quotes(tickers)
    prices: dict[str, float] = {}
    for symbol, md in data.items():
        cents = getattr(md, "last_price_cents", 0)
        if cents and cents > 0:
            prices[symbol] = round(cents / 100.0, 4)
    return prices


def build_payload(prices: dict[str, float]) -> dict[str, Any]:
    """Build the JSON payload OCaml's `Bridge.read_spot_prices` parses."""
    return {
        "as_of": datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
        "source": "alpaca",
        "prices": prices,
    }


def _build_monitor() -> Any:
    """Construct the feed-health monitor pointed at the IPC health artifact.

    Imported lazily so the script stays importable (and its pure helpers
    unit-testable) even if the monitoring extra is unavailable.
    """
    from sibyl.monitoring.feed_health import FeedHealthMonitor

    return FeedHealthMonitor(FEED_NAME, state_path=HEALTH_FILE)


async def run_once(client: Any, monitor: Any | None = None) -> int:
    """One poll-and-write cycle. Returns the number of prices written.

    On a total feed outage (Alpaca ``quotes/latest`` failing for ~every
    symbol — typically a data-plan entitlement issue), the writer is SKIPPED
    so the last-good ``spot_prices.json`` is preserved rather than clobbered
    with an empty payload that the OCaml options loop misreads as "no
    opportunities". The outage is recorded by `monitor`, which fires a
    structured webhook + writes a health artifact once the streak crosses the
    warning threshold.
    """
    tickers = _load_universe()
    if not tickers:
        logger.warning("Universe is empty — skipping write")
        return 0
    prices = await _fetch_quotes(client, tickers)

    monitor = monitor or _build_monitor()
    result = await monitor.record_cycle(requested=len(tickers), received=len(prices))

    if not result.should_write_data:
        # Full outage: do NOT overwrite the last-good file with empties.
        logger.warning(
            "spot-prices: feed OUTAGE — only %d/%d symbols returned a price "
            "(state=%s); SKIPPING write to preserve last-good %s",
            len(prices),
            len(tickers),
            monitor.state,
            SPOT_FILE,
        )
        return len(prices)

    payload = build_payload(prices)
    _atomic_write(SPOT_FILE, payload)
    log = logger.warning if result.classification == "partial" else logger.info
    log(
        "spot-prices: wrote %d prices (%d requested) to %s",
        len(prices),
        len(tickers),
        SPOT_FILE,
    )
    return len(prices)


async def run_loop(client: Any, interval_seconds: float) -> None:
    """Forever loop until SIGTERM.

    Owns a single FeedHealthMonitor so the outage streak persists across
    cycles. During a sustained outage (RED) the poll interval is backed off
    (bounded by ``MAX_OUTAGE_INTERVAL_S``) so we stop hammering a dead feed.
    """
    stop = asyncio.Event()

    def _handle_sig(*_: Any) -> None:
        logger.info("Signal received — shutting down")
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _handle_sig)

    monitor = _build_monitor()
    while not stop.is_set():
        try:
            await run_once(client, monitor)
        except Exception as exc:  # noqa: BLE001 — fail-soft, retry on next tick
            logger.warning("spot-prices cycle failed: %s", exc)
        # Graceful backoff: a dead feed is polled less often, not in a tight
        # loop. `monitor.state == "red"` only after the critical streak.
        sleep_for = interval_seconds
        if monitor.state == "red":
            sleep_for = min(interval_seconds * OUTAGE_BACKOFF_MULTIPLIER, MAX_OUTAGE_INTERVAL_S)
        try:
            await asyncio.wait_for(stop.wait(), timeout=sleep_for)
        except TimeoutError:
            pass


async def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--interval",
        type=float,
        default=300.0,
        help="Poll interval seconds (default: 300 = 5min)",
    )
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    args = parser.parse_args()

    from sibyl.exchanges.alpaca.auth import AlpacaAuth
    from sibyl.exchanges.alpaca.client import AlpacaClient

    auth = AlpacaAuth.from_env()
    client = AlpacaClient(auth=auth)
    try:
        if args.once:
            n = await run_once(client)
            return 0 if n > 0 else 1
        await run_loop(client, args.interval)
        return 0
    finally:
        await client.close()


def main() -> int:
    try:
        return asyncio.run(_main())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
