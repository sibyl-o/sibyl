#!/usr/bin/env python3
"""IBKR ES options chain → /tmp/sibyl-dx/es_options_chain.json (FU2 substrate, PR-1).

The OCaml DX engine fits SVI surfaces from `options_chain.json` (Alpaca
equities, written by `scripts/options_chain_service.py`). FU2 needs the
same shape for the ES futures option chain so the surface fitter can be
mirrored — but Alpaca doesn't list ES futures options, so this fetcher
pulls from IBKR via `ib_async` and atomic-writes to the IPC dir.

Substrate scope (PR-1):
- Connect to IB Gateway (port 4001 live / 4002 paper, per CLAUDE.md)
- Resolve the ES front-month futures contract
- Enumerate options (FOP) chain via reqSecDefOptParamsAsync
- Sample top-of-book + Greeks for each strike via reqMktData
- Atomic-write to /tmp/sibyl-dx/es_options_chain.json mirroring the
  Alpaca-equities-chain shape so the OCaml side reuses one parser
  (PR-2 lands the ES-specific surface fitter)

Cannot test live on Mac (no IB Gateway). Unit tests cover the JSON
schema + the contract-resolution logic with mocked ib_async. Live
validation runs on gmk.

Usage:
    .venv/bin/python scripts/es_options_chain_fetcher.py             # loop, 5min tick
    .venv/bin/python scripts/es_options_chain_fetcher.py --once
    .venv/bin/python scripts/es_options_chain_fetcher.py --paper     # connect to port 4002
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

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
IPC_DIR = Path(os.environ.get("IPC_BASE_DIR", "/tmp/sibyl-dx"))
CHAIN_FILE = IPC_DIR / "es_options_chain.json"

# ES options are listed on CME GLOBEX; trading_class = "ES" or "EW{1..4}" for
# weeklies. The substrate fetches the front-month standard (trading_class="ES")
# only; weeklies and EW1-EW4 are wired in PR-2 once the surface fitter exists.
ES_SYMBOL = "ES"
ES_EXCHANGE = "CME"
ES_TRADING_CLASS = "ES"


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    """tmp + rename atomic-write — matches `Bridge.atomic_write` semantics."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, default=str))
    tmp.replace(path)


def _safe_float(value: Any) -> float | None:
    """Coerce IBKR's NaN-sentinels to None for JSON serialization."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f:  # NaN
        return None
    if f <= 0:
        return None
    return f


async def resolve_front_month_es(ib: Any) -> Any:
    """Pick the front-month ES futures contract.

    Uses reqContractDetails on a Future() with no expiry — IBKR returns all
    listed contracts. We sort by last-trade-date and take the first one
    that's >= today. Matches the operator intuition of "front month is
    whatever expires next".
    """
    try:
        from ib_async import Future as IBFuture
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("ib_async not installed — `pip install sibyl[ibkr]`") from exc

    seed = IBFuture(symbol=ES_SYMBOL, exchange=ES_EXCHANGE, currency="USD")
    details = await ib.reqContractDetailsAsync(seed)
    today = datetime.now(UTC).date()

    candidates = []
    for d in details:
        contract = d.contract
        exp = getattr(contract, "lastTradeDateOrContractMonth", "")
        if not exp:
            continue
        try:
            exp_date = datetime.strptime(exp[:8], "%Y%m%d").date()
        except ValueError:
            continue
        if exp_date < today:
            continue
        candidates.append((exp_date, contract))

    if not candidates:
        raise RuntimeError(f"No ES futures contracts found after {today.isoformat()}")
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


async def fetch_chain(
    ib: Any,
    underlying: Any,
    *,
    max_strikes: int = 40,
    snapshot_timeout: float = 5.0,
) -> dict[str, Any]:
    """Enumerate ES options, fetch top-of-book + Greeks per strike.

    Filters: only the front-month expiry of the underlying (i.e. options
    on the same contract month as the underlying); call+put per strike;
    strikes ranked by closeness to underlying spot, top `max_strikes`.

    Mirrors scripts/options_chain_service.py's per-strike record shape so
    the OCaml live_surface.ml reader doesn't need a new parser.
    """
    try:
        from ib_async import FuturesOption as IBFuturesOption
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("ib_async not installed — `pip install sibyl[ibkr]`") from exc

    chains = await ib.reqSecDefOptParamsAsync(
        ES_SYMBOL,
        ES_EXCHANGE,
        "FUT",
        underlying.conId,
    )
    if not chains:
        return {"underlying": ES_SYMBOL, "contracts": []}

    # Pick the parameter set matching our front-month underlying
    chain = next((c for c in chains if c.tradingClass == ES_TRADING_CLASS), chains[0])
    expiry = underlying.lastTradeDateOrContractMonth[:8]
    strikes = sorted(float(s) for s in chain.strikes)

    # Front-month ES options expire same date as the future on the standard cycle
    if expiry not in chain.expirations:
        # Fall back to the closest matching expiration
        future_exps = sorted(
            e for e in chain.expirations if e >= datetime.now(UTC).strftime("%Y%m%d")
        )
        if not future_exps:
            return {"underlying": ES_SYMBOL, "contracts": []}
        expiry = future_exps[0]

    # Need spot to pick near-the-money strikes — pull from the underlying future
    spot_ticker = ib.reqMktData(underlying, "", True, False)
    deadline = asyncio.get_event_loop().time() + snapshot_timeout
    while asyncio.get_event_loop().time() < deadline:
        if spot_ticker.marketPrice() and spot_ticker.marketPrice() > 0:
            break
        await asyncio.sleep(0.05)
    spot = float(spot_ticker.marketPrice() or 0.0)
    if spot > 0:
        strikes = sorted(strikes, key=lambda k: abs(k - spot))[:max_strikes]
    else:
        strikes = strikes[: min(max_strikes, len(strikes))]

    contracts: list[dict[str, Any]] = []
    for strike in strikes:
        for right in ("C", "P"):
            opt = IBFuturesOption(
                symbol=ES_SYMBOL,
                lastTradeDateOrContractMonth=expiry,
                strike=strike,
                right=right,
                exchange=ES_EXCHANGE,
                tradingClass=ES_TRADING_CLASS,
            )
            qualified = await ib.qualifyContractsAsync(opt)
            if not qualified:
                continue
            q = qualified[0]
            ticker = ib.reqMktData(q, "", True, False)
            deadline = asyncio.get_event_loop().time() + snapshot_timeout
            while asyncio.get_event_loop().time() < deadline:
                if ticker.modelGreeks or (ticker.bid and ticker.ask):
                    break
                await asyncio.sleep(0.05)
            greeks = ticker.modelGreeks
            entry: dict[str, Any] = {
                "occ_symbol": f"ES_{expiry}_{right}_{strike:g}",
                "underlying": ES_SYMBOL,
                "strike": strike,
                "expiry": expiry,
                "type": "call" if right == "C" else "put",
                "bid": _safe_float(ticker.bid),
                "ask": _safe_float(ticker.ask),
                "last": _safe_float(ticker.last),
                "iv": _safe_float(getattr(greeks, "impliedVol", None)) if greeks else None,
                "delta": _safe_float(getattr(greeks, "delta", None)) if greeks else None,
                "gamma": _safe_float(getattr(greeks, "gamma", None)) if greeks else None,
                "theta": _safe_float(getattr(greeks, "theta", None)) if greeks else None,
                "vega": _safe_float(getattr(greeks, "vega", None)) if greeks else None,
            }
            contracts.append(entry)

    return {
        "underlying": ES_SYMBOL,
        "front_month": underlying.lastTradeDateOrContractMonth,
        "spot": spot if spot > 0 else None,
        "contracts": contracts,
    }


async def run_once(*, host: str, port: int, client_id: int) -> int:
    """Single fetch cycle. Returns count of contracts written, or 0 on failure."""
    from sibyl.exchanges.ibkr.auth import IBKRAuth
    from sibyl.exchanges.ibkr.gateway import GatewayConnection

    auth = IBKRAuth(host=host, port=port, client_id=client_id, paper=(port == 4002))
    conn = GatewayConnection(auth)
    await conn.connect()
    try:
        ib = conn.ib
        underlying = await resolve_front_month_es(ib)
        chain = await fetch_chain(ib, underlying)
    finally:
        await conn.disconnect()

    payload = {
        "as_of": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "source": "ibkr_es",
        "tickers": [chain],
        "total_contracts": len(chain["contracts"]),
    }
    _atomic_write(CHAIN_FILE, payload)
    logger.info(
        "es-options-chain: wrote %d contracts (front_month=%s) to %s",
        payload["total_contracts"],
        chain.get("front_month"),
        CHAIN_FILE,
    )
    return payload["total_contracts"]


async def run_loop(host: str, port: int, client_id: int, interval_seconds: float) -> None:
    stop = asyncio.Event()

    def _handle_sig(*_: Any) -> None:
        logger.info("Signal received — shutting down")
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _handle_sig)

    while not stop.is_set():
        try:
            await run_once(host=host, port=port, client_id=client_id)
        except Exception as exc:  # noqa: BLE001 — fail-soft, retry on next tick
            logger.warning("es-options-chain cycle failed: %s", exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except TimeoutError:
            pass


async def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.environ.get("IBKR_HOST", "127.0.0.1"))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("IBKR_PORT", "4001")),
        help="4001 live (default), 4002 paper",
    )
    parser.add_argument(
        "--paper",
        action="store_true",
        help="Shortcut for --port 4002 (paper Gateway)",
    )
    parser.add_argument(
        "--client-id",
        type=int,
        default=int(os.environ.get("IBKR_CLIENT_ID", "11")),
    )
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    parser.add_argument(
        "--interval",
        type=float,
        default=300.0,
        help="Poll interval seconds (default: 300 = 5min)",
    )
    args = parser.parse_args(argv)

    port = 4002 if args.paper else args.port
    if args.once:
        n = await run_once(host=args.host, port=port, client_id=args.client_id)
        return 0 if n > 0 else 1
    await run_loop(args.host, port, args.client_id, args.interval)
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(_main(argv))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
