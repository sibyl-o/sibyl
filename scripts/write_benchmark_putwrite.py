#!/usr/bin/env python3
"""Oneshot: SPY put-write benchmark -> options_sleeve_returns/benchmark_putwrite_v2.jsonl.

⚠️ IDENTITY: `benchmark_putwrite_v2`, NOT `benchmark_putwrite`. The v1 series
(587 rows, retired 2026-08-19) was produced by an engine with three forms of
lookahead — expiry P&L credited to the bankroll at ENTRY (future money sized
the next overlapping trade), no collateral reservation across open trades
(weekly 70% cohorts stacked to multiples of the bankroll), and future-dated
loss events visible to the DD gate — found by panel audit of the Wave-3b
Decision-2 review and confirmed against source. Every v1 row rode a capital
path that could not have existed. The repaired, event-driven engine (settle
first, size from unreserved headroom, realize at expiry) publishes under THIS
name; the v1 file stays frozen on disk as history and is never extended,
because a yardstick whose history silently changes identity is not a
yardstick. Wave 3's Family-B look still points at v1 and will degrade to
non-evaluable via its own min_obs fallback as the file goes stale — re-pointing
it is a Wave-3 §9 decision, deliberately NOT made here.

Phase-5 W2-B. The benchmark the vrp_harvest / vrp_harvest_paper manifest rows
pre-registered ("put-write index proxy (Phase-5)"): the existing
sibyl.backtesting.put_write_backtest.simulate over the equities-store SPY
prices (data/equities/prices/SPY.parquet: date/close, tz-aware UTC) and the
FRED VIXCLS parquet (data/equities/macro/VIXCLS.parquet: date/value), with
BacktestConfig() defaults (10-delta, VIX<30, 12%/90d DD kill, $100k bankroll,
1.5% slippage, $0.65/contract, no DCA) and vvix=None (VVIX is not ingested;
simulate treats absence as permissive).

REALIZED-STEP CONVENTION (the honesty decision — pre-registered here): the
backtest realizes PnL ONLY at expiry (no intra-period mark-to-market exists in
simulate), so the daily series is a step function on the SPY trading-date grid
from the first entry date: nav(d) = bankroll + sum(realized_pnl of trades with
expiry_date <= d); return(d) = nav(d)/nav(prev) - 1. Zero between
realizations, a step at each expiry (holiday expiries land on the next trading
day). Chosen over expiry-dated rows because strategy_paired_daily pairs on
shared DATES: monthly rows would pair an accumulated ~30-45d benchmark return
against ONE daily sleeve return (scale mismatch, biased deltas), while the
step keeps mean-delta unbiased. The step understates intra-period vol — that
never reaches a published claim because this series is a BENCHMARK, not a
hypothesis: never a manifest row (RESERVED_NAMES), never in strategy_trials,
never a tournament challenger, no model_performance_series point.

Full-history recompute each run; idempotent by-date upsert (last write wins)
so a later parquet truncation can never silently delete accrued history.
Fail-soft: missing/unreadable parquet -> warn + exit 0 (a missing benchmark
day, never a red oneshot; the W2-E consumer is fail-soft on absence too).
"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import date
from pathlib import Path

logger = logging.getLogger("benchmark_putwrite")

BENCHMARK_MODEL_ID = "benchmark_putwrite_v2"
DEFAULT_SPY_PARQUET = "data/equities/prices/SPY.parquet"
DEFAULT_VIX_PARQUET = "data/equities/macro/VIXCLS.parquet"
DEFAULT_OUT = "data/research/options_sleeve_returns/benchmark_putwrite_v2.jsonl"


def realized_step_returns(trades, trading_dates: list[date], *, bankroll_usd: float) -> list[dict]:
    """Daily {date, return} rows under the realized-step convention (module docstring)."""
    if not trades:
        return []
    realized_by_expiry: dict[date, float] = {}
    for t in trades:
        realized_by_expiry[t.expiry_date] = realized_by_expiry.get(t.expiry_date, 0.0) + float(
            t.realized_pnl
        )
    start = min(t.entry_date for t in trades)
    grid = [d for d in trading_dates if d >= start]
    rows: list[dict] = []
    pending = sorted(realized_by_expiry.items())
    cum = 0.0
    prev_nav = bankroll_usd
    for d in grid:
        realized_here = False
        while pending and pending[0][0] <= d:
            cum += pending.pop(0)[1]
            realized_here = True
        nav = bankroll_usd + cum
        row: dict = {"date": d.isoformat(), "return": round(nav / prev_nav - 1.0, 8)}
        if realized_here:
            # Window edge for the Wave-3b expiry-to-expiry pairing. Stamped by
            # the PRODUCER because inferring edges from `return != 0` would
            # silently merge two windows whenever a settlement nets to zero —
            # the consumer must never have to guess where a window ends.
            row["realization"] = True
        rows.append(row)
        prev_nav = nav
    return rows


def derive_benchmark_rows(prices, vix, *, config=None) -> list[dict]:
    """simulate() -> realized-step daily rows on the prices frame's trading grid."""
    import pandas as pd  # local: keep module import light for the test grid

    from sibyl.backtesting.put_write_backtest import BacktestConfig, simulate

    cfg = config or BacktestConfig()
    result = simulate(prices, vix, None, config=cfg)
    trading_dates = sorted(pd.to_datetime(prices["date"]).dt.tz_localize(None).dt.date.unique())
    return realized_step_returns(result.trades, list(trading_dates), bankroll_usd=cfg.bankroll_usd)


def upsert_rows(path: Path, rows: list[dict]) -> None:
    """Idempotent by-date merge, ascending, atomic tmp+rename (mirrors
    write_python_strat_returns.upsert_return_row)."""
    merged: dict[str, dict] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                merged[str(r["date"])] = r
            except (ValueError, KeyError):
                logger.warning("benchmark ledger: corrupt line skipped in %s", path)
    for r in rows:
        merged[str(r["date"])] = r
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    tmp.write_text("\n".join(json.dumps(merged[d]) for d in sorted(merged)) + "\n")
    tmp.replace(path)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--spy-parquet", default=DEFAULT_SPY_PARQUET)
    p.add_argument("--vix-parquet", default=DEFAULT_VIX_PARQUET)
    p.add_argument("--out", default=DEFAULT_OUT)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    spy_path, vix_path = Path(args.spy_parquet), Path(args.vix_parquet)
    if not spy_path.exists() or not vix_path.exists():
        logger.warning(
            "benchmark_putwrite: parquet missing (spy=%s vix=%s) — benchmark withheld today",
            spy_path.exists(),
            vix_path.exists(),
        )
        return 0
    try:
        import pandas as pd

        prices = pd.read_parquet(spy_path)[["date", "close"]]
        vix = pd.read_parquet(vix_path).rename(columns={"value": "close"})[["date", "close"]]
        rows = derive_benchmark_rows(prices, vix)
    except Exception:  # noqa: BLE001 — benchmark writer is fail-soft off the hot path
        logger.warning("benchmark_putwrite: derivation failed — withheld today", exc_info=True)
        return 0
    if not rows:
        logger.warning("benchmark_putwrite: 0 trades over the history — nothing written")
        return 0
    upsert_rows(Path(args.out), rows)
    logger.info("benchmark_putwrite: %d rows upserted -> %s", len(rows), args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
