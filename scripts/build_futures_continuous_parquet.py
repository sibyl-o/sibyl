#!/usr/bin/env python3
"""Continuous-futures parquet builder (#45.A, ADR-003 Phase 1).

Writes ``data/futures/<ROOT>_continuous.parquet`` per futures root so the
TSMOM strategy's parquet_series_fetcher has data to consume. Wired into
:mod:`sibyl.cli.factory` via ``configs/paper_futures.toml::series_source = "parquet"``.

Phase 1 shortcut: yfinance ``=F`` symbols return an already-roll-adjusted
front-month continuous series. We trust yfinance's adjustment and emit
one ContinuousPoint per trading day per root. A full implementation
would fetch per-contract observations and run
:func:`sibyl.markets.continuous_series.build_continuous_series` over
them — that requires a per-contract data source (IBKR historical bars,
CME settlement files, Polygon futures) which is out of scope for the
free-tier Phase 1.

Roots covered (TSMOM enabled-roots from ``configs/paper_futures.toml``):

    ES, NQ, RTY, YM        — equity index E-minis (have native =F symbol)
    ZN, ZB, ZF, ZT         — Treasury futures (have native =F symbol)
    VX                     — VIX future, falls back to ^VIX spot index
    MES, MNQ, M2K, MYM     — micro contracts, mirror parent series
                             (TSMOM signal-agnostic to contract size)

FU1 substrate expansion (2026-05-24, yfinance-covered tier):

    ZC, ZW, ZS, ZL, ZM     — grain complex (CBOT)
    6A, 6C, 6S             — FX cross majors (CME)
    PL, PA                 — platinum / palladium (NYMEX)
    HO, RB, BZ             — refined products + Brent (NYMEX)

The ~24 roots that are yfinance-uncovered (softs, livestock, SOFR, lumber,
BTC/ETH futures, AUD/NZD/MXN cross-pairs) are enumerated in
``docs/scoping/2026-05-24_fu1_root_list.md`` with proposed IBKR contract
IDs — they land in FU1 PR-2 alongside the operator-driven 252d backfill.

Usage::

    uv run python scripts/build_futures_continuous_parquet.py
    uv run python scripts/build_futures_continuous_parquet.py --roots ES,NQ --lookback-days 504
    uv run python scripts/build_futures_continuous_parquet.py --output-dir data/futures
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "data" / "futures"

# Maps Sibyl futures roots → yfinance ticker. Micro contracts mirror
# their parent's series since TSMOM signals are agnostic to contract
# multiplier — the strategy converts the signal to per-family contract
# count downstream via TSMOMConfig.max_contracts_per_family.
ROOT_TO_YF: dict[str, str] = {
    "ES": "ES=F",
    "MES": "ES=F",
    "NQ": "NQ=F",
    "MNQ": "NQ=F",
    "RTY": "RTY=F",
    "M2K": "RTY=F",
    "YM": "YM=F",
    "MYM": "YM=F",
    "ZN": "ZN=F",
    "ZB": "ZB=F",
    "ZF": "ZF=F",
    "ZT": "ZT=F",
    # VX (VIX future) doesn't have a clean yfinance =F symbol; ^VIX is
    # the spot index, which TSMOM treats as a vol-momentum proxy. Not
    # the same as front-month VX future but close enough for Phase 1
    # signal generation (substrate-only; live trade should use real
    # VX futures data once the IBKR ingest path lands).
    "VX": "^VIX",
    # FU1 substrate (2026-05-24): grains, FX cross majors, metals,
    # refined products. Per docs/scoping/2026-05-24_fu1_root_list.md.
    "ZC": "ZC=F",
    "ZW": "ZW=F",
    "ZS": "ZS=F",
    "ZL": "ZL=F",
    "ZM": "ZM=F",
    "6A": "6A=F",
    "6C": "6C=F",
    "6S": "6S=F",
    "PL": "PL=F",
    "PA": "PA=F",
    "HO": "HO=F",
    "RB": "RB=F",
    "BZ": "BZ=F",
    # FU1 PR-2 (2026-05-24): the remaining 9 roots in configs/futures_specs.json
    # that were spec'd but not yet mapped to yfinance. All standard CME/COMEX/
    # NYMEX/CBOT contracts with clean =F symbols.
    "6B": "6B=F",  # GBP/USD futures
    "6E": "6E=F",  # EUR/USD futures
    "6J": "6J=F",  # JPY/USD futures
    "CL": "CL=F",  # WTI crude oil
    "GC": "GC=F",  # COMEX gold
    "HG": "HG=F",  # COMEX copper
    "NG": "NG=F",  # NYMEX natural gas
    "SI": "SI=F",  # COMEX silver
    "VXM": "^VIX",  # Micro VIX shares the ^VIX spot index proxy with VX
}

# IBKR exchange + currency per root (FU1 PR-3, 2026-05-25).
# Used by ``--source ibkr`` to construct an ``ib_async.ContFuture`` —
# IBKR's "continuous front-month" contract type, which back-adjusts the
# OHLC series automatically (same shape as a yfinance ``=F`` symbol).
#
# Exchange routing:
#   CME    — E-minis (ES/NQ/RTY/YM) + micros + FX (6{A,B,C,E,J,S}) + VIX
#   CBOT   — Treasuries (Z{N,B,F,T}) + grains (ZC/ZW/ZS/ZL/ZM) + YM
#   NYMEX  — Energy (CL/NG/HO/RB/BZ)
#   COMEX  — Metals (GC/SI/HG/PA/PL)
#   CFE    — VX (VIX futures live here, NOT on CME; common gotcha)
#
# Currency is USD for everything in the current spec set. International
# futures (Nikkei, FX cross-pairs other than these) would need a
# currency override when added later.
ROOT_TO_IBKR_EXCHANGE: dict[str, tuple[str, str]] = {
    # E-mini equity indices (CME)
    "ES": ("CME", "USD"),
    "MES": ("CME", "USD"),
    "NQ": ("CME", "USD"),
    "MNQ": ("CME", "USD"),
    "RTY": ("CME", "USD"),
    "M2K": ("CME", "USD"),
    # YM trades on CBOT historically (Dow contract migrated long ago)
    "YM": ("CBOT", "USD"),
    "MYM": ("CBOT", "USD"),
    # Treasury futures (CBOT)
    "ZN": ("CBOT", "USD"),
    "ZB": ("CBOT", "USD"),
    "ZF": ("CBOT", "USD"),
    "ZT": ("CBOT", "USD"),
    # VIX futures (CFE — NOT CME)
    "VX": ("CFE", "USD"),
    "VXM": ("CFE", "USD"),
    # Grains (CBOT)
    "ZC": ("CBOT", "USD"),
    "ZW": ("CBOT", "USD"),
    "ZS": ("CBOT", "USD"),
    "ZL": ("CBOT", "USD"),
    "ZM": ("CBOT", "USD"),
    # FX cross majors (CME — GLOBEX)
    "6A": ("CME", "USD"),
    "6B": ("CME", "USD"),
    "6C": ("CME", "USD"),
    "6E": ("CME", "USD"),
    "6J": ("CME", "USD"),
    "6S": ("CME", "USD"),
    # Energy (NYMEX)
    "CL": ("NYMEX", "USD"),
    "NG": ("NYMEX", "USD"),
    "HO": ("NYMEX", "USD"),
    "RB": ("NYMEX", "USD"),
    "BZ": ("NYMEX", "USD"),
    # Metals (COMEX)
    "GC": ("COMEX", "USD"),
    "SI": ("COMEX", "USD"),
    "HG": ("COMEX", "USD"),
    "PA": ("NYMEX", "USD"),  # Palladium is technically NYMEX
    "PL": ("NYMEX", "USD"),  # Platinum is technically NYMEX
}


def _fetch_continuous_rows(yf_symbol: str, lookback_days: int) -> list[dict]:
    """Fetch yfinance OHLC for ``yf_symbol`` over ``lookback_days``.

    Returns a list of dicts shaped to match
    :class:`sibyl.markets.continuous_series.ContinuousPoint` so the
    consumer at parquet_series_fetcher.py:33 can read each row directly.

    Empty list on any fetch failure or empty response — the TSMOM
    strategy treats missing data as 'no signal' rather than failing
    the cycle (see parquet_series_fetcher.py:39 "no data, no signal").
    """
    try:
        import yfinance as yf
    except ImportError:
        logger.error("yfinance not installed; pip install yfinance")
        return []

    end = datetime.now(UTC)
    start = end - timedelta(days=lookback_days)
    try:
        df = yf.download(
            yf_symbol,
            start=start.date(),
            end=end.date(),
            progress=False,
            auto_adjust=False,
            multi_level_index=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("yfinance fetch failed for %s: %s", yf_symbol, exc)
        return []

    if df is None or df.empty or "Close" not in df.columns:
        logger.warning("yfinance returned empty data for %s", yf_symbol)
        return []

    rows: list[dict] = []
    for ts, close in df["Close"].items():
        if close != close:  # NaN guard — yfinance fills weekend gaps with NaN
            continue
        settle_cents = int(round(float(close) * 100))
        rows.append(
            {
                "observation_date": ts.date().isoformat(),
                "adjusted_settle_cents": settle_cents,
                # yfinance =F is already back-adjusted; raw_settle is the
                # adjusted value as a Phase 1 simplification. Per-contract
                # raw settle requires a per-contract data source.
                "raw_settle_cents": settle_cents,
                "front_month": "continuous",
            }
        )
    return rows


async def _fetch_continuous_rows_ibkr(
    root: str,
    lookback_days: int,
    *,
    host: str = "127.0.0.1",
    port: int = 4001,
    client_id: int = 21,
) -> list[dict]:
    """Fetch IBKR ContFuture historical OHLC for ``root`` over ``lookback_days``.

    ``ContFuture`` is IBKR's continuous-front-month contract type — a
    single back-adjusted price series spanning multiple underlying
    contracts (same shape as a yfinance ``=F`` symbol). This sidesteps
    the per-contract roll-stitching that
    :func:`sibyl.markets.continuous_series.build_continuous_series`
    would otherwise be needed for.

    Cannot test live on Mac (no IB Gateway). The unit test suite covers
    contract construction + OHLC-row mapping with a mocked ``ib_async``.
    Live validation runs on gmk via
    ``python scripts/build_futures_continuous_parquet.py --source ibkr``.
    """
    if root not in ROOT_TO_IBKR_EXCHANGE:
        logger.warning("ibkr: no exchange mapping for root %s; skipping", root)
        return []

    try:
        from ib_async import IB, ContFuture
    except ImportError:  # pragma: no cover
        logger.error("ib_async not installed - pip install sibyl[ibkr]")
        return []

    exchange, currency = ROOT_TO_IBKR_EXCHANGE[root]
    contract = ContFuture(symbol=root, exchange=exchange, currency=currency)

    ib = IB()
    try:
        await ib.connectAsync(host, port, clientId=client_id, timeout=10.0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("ibkr: connect to %s:%d failed for %s: %s", host, port, root, exc)
        return []

    bars: list = []
    try:
        # IBKR's durationStr accepts "<n> D" / "<n> W" / "<n> Y". Convert
        # lookback_days to the most compact form so long lookbacks don't
        # overflow the daily limit.
        if lookback_days >= 365:
            duration_str = f"{(lookback_days + 364) // 365} Y"
        else:
            duration_str = f"{lookback_days} D"
        bars = list(
            await ib.reqHistoricalDataAsync(
                contract,
                endDateTime="",  # empty = now
                durationStr=duration_str,
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=True,
                formatDate=1,
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("ibkr: reqHistoricalDataAsync failed for %s: %s", root, exc)
    finally:
        try:
            ib.disconnect()
        except Exception:  # noqa: BLE001
            pass

    if not bars:
        return []

    rows: list[dict] = []
    for bar in bars:
        try:
            close = float(bar.close)
        except (TypeError, ValueError, AttributeError):
            continue
        if close != close:  # NaN guard
            continue
        date_attr = getattr(bar, "date", None)
        if date_attr is None:
            continue
        if hasattr(date_attr, "isoformat"):
            obs_date = date_attr.isoformat()[:10]
        else:
            obs_date = str(date_attr)[:10]
        settle_cents = int(round(close * 100))
        rows.append(
            {
                "observation_date": obs_date,
                "adjusted_settle_cents": settle_cents,
                # ContFuture is back-adjusted; raw_settle equals adjusted
                # under the same Phase 1 simplification as the yfinance path.
                "raw_settle_cents": settle_cents,
                "front_month": "continuous",
            }
        )
    return rows


def _write_parquet(rows: list[dict], out_path: Path) -> int:
    """Write ``rows`` to a parquet file at ``out_path``. Returns row count.

    The consumer (parquet_series_fetcher.py:42) requires pyarrow; emits
    one row per trading day in ascending observation_date order (the
    fetcher re-sorts but emitting sorted is friendlier to downstream
    diff-views).
    """
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError:
        logger.error("pyarrow not installed")
        return 0

    rows = sorted(rows, key=lambda r: r["observation_date"])
    table = pa.Table.from_pylist(rows)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, out_path)
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--roots",
        type=str,
        default=",".join(sorted(ROOT_TO_YF)),
        help="Comma-separated futures roots to build (default: all 13)",
    )
    parser.add_argument(
        "--output-dir",
        type=str,
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Parquet output dir (default: {DEFAULT_OUTPUT_DIR.relative_to(PROJECT_ROOT)})",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=504,
        # 504 ≈ 2 years of trading days. TSMOMConfig.lookback_observations
        # defaults to 252 (1y), so 2y gives ample warm-up + room for the
        # strategy to compute lagged signals.
        help="Trading-day history per root (default: 504 ≈ 2 trading-years)",
    )
    parser.add_argument(
        "--source",
        choices=("yfinance", "ibkr"),
        default="yfinance",
        help=(
            "Data source: 'yfinance' (free, Mac+gmk) or 'ibkr' (requires IB "
            "Gateway, gmk-only). Default yfinance covers all 35 spec'd roots; "
            "ibkr is the substrate for adding roots yfinance doesn't carry."
        ),
    )
    parser.add_argument(
        "--ibkr-host",
        type=str,
        default="127.0.0.1",
        help="IBKR Gateway host (default 127.0.0.1; ignored unless --source ibkr)",
    )
    parser.add_argument(
        "--ibkr-port",
        type=int,
        default=4001,
        help="IBKR Gateway port (default 4001 live; use 4002 for paper)",
    )
    args = parser.parse_args(argv)

    output_dir = Path(args.output_dir)
    roots = [r.strip().upper() for r in args.roots.split(",") if r.strip()]

    # Per-source root validation. yfinance and ibkr have separate
    # known-root sets (ibkr is a strict subset today but the operator
    # may add ibkr-only entries that yfinance doesn't carry).
    known = ROOT_TO_YF if args.source == "yfinance" else ROOT_TO_IBKR_EXCHANGE
    unknown = [r for r in roots if r not in known]
    if unknown:
        logger.error(
            "unknown roots for --source=%s: %s (known: %s)",
            args.source,
            unknown,
            sorted(known),
        )
        return 2

    logger.info(
        "building %d continuous-futures parquets via %s to %s",
        len(roots),
        args.source,
        output_dir,
    )

    n_built = 0
    n_failed = 0
    for root in roots:
        if args.source == "yfinance":
            yf_symbol = ROOT_TO_YF[root]
            logger.info("  %s <- yfinance %s", root, yf_symbol)
            rows = _fetch_continuous_rows(yf_symbol, args.lookback_days)
        else:  # ibkr
            exchange, _ = ROOT_TO_IBKR_EXCHANGE[root]
            logger.info("  %s <- ibkr ContFuture %s@%s", root, root, exchange)
            rows = asyncio.run(
                _fetch_continuous_rows_ibkr(
                    root,
                    args.lookback_days,
                    host=args.ibkr_host,
                    port=args.ibkr_port,
                )
            )
        if not rows:
            logger.warning("  %s: no rows; skipping parquet write", root)
            n_failed += 1
            continue
        out_path = output_dir / f"{root}_continuous.parquet"
        n = _write_parquet(rows, out_path)
        logger.info("  %s: wrote %d rows to %s", root, n, out_path)
        n_built += 1

    logger.info("done: %d built, %d failed", n_built, n_failed)
    # Return success unless EVERY root failed — partial coverage still
    # gives TSMOM something to trade.
    return 0 if n_built > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
