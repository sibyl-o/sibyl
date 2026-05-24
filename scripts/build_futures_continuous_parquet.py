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
    args = parser.parse_args(argv)

    output_dir = Path(args.output_dir)
    roots = [r.strip().upper() for r in args.roots.split(",") if r.strip()]
    unknown = [r for r in roots if r not in ROOT_TO_YF]
    if unknown:
        logger.error("unknown roots: %s (known: %s)", unknown, sorted(ROOT_TO_YF))
        return 2

    logger.info("building %d continuous-futures parquets to %s", len(roots), output_dir)

    n_built = 0
    n_failed = 0
    for root in roots:
        yf_symbol = ROOT_TO_YF[root]
        logger.info("  %s ← yfinance %s", root, yf_symbol)
        rows = _fetch_continuous_rows(yf_symbol, args.lookback_days)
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
