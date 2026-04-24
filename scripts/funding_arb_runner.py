"""Funding-rate cross-venue arb runner (persistent).

Long-running process that periodically:

  1. Runs one ``funding_orchestrator.run_once`` cycle (fetches Bybit
     funding + Kraken spot snapshots, emits Slack recommendations
     when the pure planner says OPEN/CLOSE).
  2. In parallel, computes a cross-venue funding spread and — when
     ``abs(spread) > 2 × taker_fee`` — appends an alert to
     ``data/funding_arb/alerts.jsonl``.

Meant to run under systemd with ``Restart=on-failure``. Nothing is
persisted besides the alert log and whatever the orchestrator itself
writes (``data/funding_harvest_state.json``).

Usage::

    uv run python scripts/funding_arb_runner.py run

Kill with SIGINT/SIGTERM. On any uncaught exception the process exits
non-zero so systemd restarts it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer

logger = logging.getLogger(__name__)

app = typer.Typer(help="Funding-rate cross-venue arb persistent runner", no_args_is_help=True)


@app.callback()
def _root() -> None:
    """Funding-rate cross-venue arb persistent runner — see module docstring."""


def _data_dir() -> Path:
    return Path(os.environ.get("SIBYL_DATA_DIR", "data"))


# Default taker fees (per-side) — conservative defaults across Bybit/Kraken.
# A full round-trip (open+close) is 4× this. For the alert we compare the
# observed funding edge to ``2 × taker_fee`` (a single-side pair) as specified.
DEFAULT_TAKER_FEE_PCT = 0.00055  # 5.5 bps per side
# How often to poll. Funding rates update at most every 8h; checking every
# 5 min gives us prompt alerts when a large divergence opens up during
# normal market hours. Orchestrator cycles are rate-limited separately.
DEFAULT_POLL_SECONDS = 300


@dataclass
class ArbAlert:
    """Shape of a row appended to data/funding_arb/alerts.jsonl."""

    ts: str
    symbol: str
    venue_a: str
    venue_b: str
    rate_a_8h: float
    rate_b_8h: float
    spread_8h: float
    taker_fee_threshold: float
    direction: str  # "long_a_short_b" or "short_a_long_b"


async def _fetch_bybit_rates(symbols: list[str]) -> dict[str, float]:
    """Pull funding rates from Bybit. Returns {symbol: 8h rate}."""
    out: dict[str, float] = {}
    try:
        from sibyl.exchanges.bybit.client import BybitClient
    except ImportError as exc:
        logger.warning("bybit client import failed: %s", exc)
        return out
    try:
        client = BybitClient()
    except Exception as exc:  # noqa: BLE001 — missing creds shouldn't kill loop
        logger.warning("bybit client init failed: %s", exc)
        return out
    for sym in symbols:
        try:
            ticker = await client.get_ticker(sym)
            out[sym] = float(ticker.funding_rate)
        except Exception as exc:  # noqa: BLE001
            logger.warning("bybit %s ticker failed: %s", sym, exc)
    return out


async def _fetch_alt_rates(symbols: list[str]) -> dict[str, float]:
    """Pull funding rates from an alternative venue for comparison.

    We try the derivatives fetcher (which is the shared cross-exchange
    derivatives reader). If the fetcher doesn't ship a funding-rate
    method, this returns empty (→ no alerts this cycle, orchestrator
    cycle still runs).
    """
    out: dict[str, float] = {}
    try:
        from sibyl.domains.crypto.data import derivatives_fetcher  # type: ignore
    except ImportError as exc:
        logger.debug("alt fetcher unavailable: %s", exc)
        return out

    fetch_fn = None
    for name in ("fetch_funding_rate", "get_funding_rate", "fetch_funding"):
        fetch_fn = getattr(derivatives_fetcher, name, None)
        if fetch_fn is not None:
            break
    if fetch_fn is None:
        return out
    for sym in symbols:
        try:
            result = fetch_fn(sym)
            if asyncio.iscoroutine(result):
                result = await result
            if isinstance(result, dict):
                rate = result.get("rate") or result.get("funding_rate")
            else:
                rate = result
            if rate is not None:
                out[sym] = float(rate)
        except Exception as exc:  # noqa: BLE001
            logger.debug("alt fetch %s failed: %s", sym, exc)
    return out


def _write_alert(path: Path, alert: ArbAlert) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(alert.__dict__) + "\n")


def _scan_alerts(
    rates_a: dict[str, float],
    rates_b: dict[str, float],
    *,
    venue_a: str,
    venue_b: str,
    taker_fee: float,
    now: datetime,
    alerts_path: Path,
) -> list[ArbAlert]:
    """Emit one alert per symbol whose spread exceeds the threshold."""
    threshold = 2.0 * taker_fee
    emitted: list[ArbAlert] = []
    for sym, rate_a in rates_a.items():
        rate_b = rates_b.get(sym)
        if rate_b is None:
            continue
        spread = rate_a - rate_b
        if abs(spread) <= threshold:
            continue
        direction = "long_b_short_a" if spread > 0 else "long_a_short_b"
        alert = ArbAlert(
            ts=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            symbol=sym,
            venue_a=venue_a,
            venue_b=venue_b,
            rate_a_8h=rate_a,
            rate_b_8h=rate_b,
            spread_8h=spread,
            taker_fee_threshold=threshold,
            direction=direction,
        )
        _write_alert(alerts_path, alert)
        emitted.append(alert)
        logger.info(
            "funding arb alert: %s %s=%.5f %s=%.5f spread=%.5f (thr=%.5f) dir=%s",
            sym,
            venue_a,
            rate_a,
            venue_b,
            rate_b,
            spread,
            threshold,
            direction,
        )
    return emitted


async def _cycle(
    *,
    data_dir: Path,
    taker_fee: float,
    run_orchestrator: bool,
) -> dict[str, Any]:
    """One poll cycle. Returns a small dict for tests/logging."""
    from sibyl.trading.funding_harvest import FundingHarvestConfig

    cfg = FundingHarvestConfig()
    symbols = list(cfg.eligible_symbols)
    alerts_path = data_dir / "funding_arb" / "alerts.jsonl"

    now = datetime.now(UTC)
    rates_bybit = await _fetch_bybit_rates(symbols)
    rates_alt = await _fetch_alt_rates(symbols)

    alerts = _scan_alerts(
        rates_bybit,
        rates_alt,
        venue_a="bybit",
        venue_b="alt",
        taker_fee=taker_fee,
        now=now,
        alerts_path=alerts_path,
    )

    orchestrator_result: dict[str, Any] | None = None
    if run_orchestrator:
        try:
            from sibyl.trading.funding_orchestrator import run_once

            orchestrator_result = await run_once(dry_run=True)
        except Exception as exc:  # noqa: BLE001 — never kill the loop
            logger.warning("orchestrator cycle failed: %s", exc)
            orchestrator_result = {"error": str(exc)}

    return {
        "alerts_emitted": len(alerts),
        "rates_bybit": rates_bybit,
        "rates_alt": rates_alt,
        "orchestrator": orchestrator_result,
    }


async def _main_loop(
    *,
    data_dir: Path,
    poll_seconds: int,
    taker_fee: float,
) -> None:
    stop = asyncio.Event()

    def _handle(signum: int, _frame: Any) -> None:
        logger.info("signal %d received; shutting down", signum)
        stop.set()

    # asyncio signal handlers aren't portable; fall back to signal.signal
    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    cycle_count = 0
    while not stop.is_set():
        try:
            await _cycle(
                data_dir=data_dir,
                taker_fee=taker_fee,
                run_orchestrator=True,
            )
        except Exception:  # noqa: BLE001
            logger.exception("cycle raised; sleeping before retry")
        cycle_count += 1
        try:
            await asyncio.wait_for(stop.wait(), timeout=poll_seconds)
        except asyncio.TimeoutError:
            pass
    logger.info("funding_arb_runner shutdown after %d cycles", cycle_count)


@app.command("run")
def run(
    poll_seconds: int = typer.Option(DEFAULT_POLL_SECONDS, help="Cycle period in seconds"),
    taker_fee: float = typer.Option(DEFAULT_TAKER_FEE_PCT, help="Per-side taker fee (fraction)"),
) -> None:
    """Enter the persistent polling loop."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    data_dir = _data_dir()
    try:
        asyncio.run(
            _main_loop(
                data_dir=data_dir,
                poll_seconds=poll_seconds,
                taker_fee=taker_fee,
            )
        )
    except KeyboardInterrupt:
        logger.info("interrupted")
    except Exception:
        logger.exception("funding_arb_runner crashed")
        sys.exit(1)


@app.command("once")
def once(
    taker_fee: float = typer.Option(DEFAULT_TAKER_FEE_PCT, help="Per-side taker fee (fraction)"),
) -> None:
    """Run a single cycle and exit (for ad-hoc + tests)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    data_dir = _data_dir()
    try:
        asyncio.run(_cycle(data_dir=data_dir, taker_fee=taker_fee, run_orchestrator=True))
    except Exception:
        logger.exception("cycle failed")
        sys.exit(1)


if __name__ == "__main__":
    app()
