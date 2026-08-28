#!/usr/bin/env python3
"""CLI driver: run the SPY put-write backtest against real yfinance data.

Usage:
    uv run python scripts/backtest_put_write.py
    uv run python scripts/backtest_put_write.py --start 2020-01-01 --end 2026-01-01
    uv run python scripts/backtest_put_write.py --bankroll 100000 --delta 0.10

Outputs a summary table + writes
``models/put_write_backtest/results.json`` with full per-trade details.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--start", default="2020-01-01")
    ap.add_argument("--end", default=None, help="YYYY-MM-DD (default today)")
    ap.add_argument("--bankroll", type=float, default=100_000.0)
    ap.add_argument("--delta", type=float, default=0.10, help="target |put delta|")
    ap.add_argument("--vix-max", type=float, default=30.0)
    ap.add_argument(
        "--output",
        default="models/put_write_backtest/results.json",
        help="JSON output path.",
    )
    args = ap.parse_args()

    from sibyl.backtesting.put_write_backtest import (
        BacktestConfig,
        load_yfinance_data,
        simulate,
    )

    print(f"Loading SPY + VIX data: {args.start} → {args.end or 'today'}", flush=True)
    try:
        prices, vix = load_yfinance_data(start=args.start, end=args.end)
    except Exception as exc:
        print(f"[backtest] data load failed: {exc}", file=sys.stderr)
        return 1

    print(
        f"  SPY: {len(prices)} rows, {prices['date'].min().date()} → {prices['date'].max().date()}"
    )
    print(f"  VIX: {len(vix)} rows")

    cfg = BacktestConfig(
        bankroll_usd=args.bankroll,
        target_delta=args.delta,
        vix_max=args.vix_max,
    )
    result = simulate(prices, vix, config=cfg)

    summary = result.summary(bankroll_usd=args.bankroll)
    print("\n=== BACKTEST SUMMARY ===")
    print(f"  trades:            {int(summary['n_trades'])}")
    print(f"  hit rate:          {summary['hit_rate']:.1%}")
    print(f"  assignment rate:   {summary['assignment_rate']:.1%}")
    print(f"  total PnL:         ${summary['total_pnl_usd']:,.0f}")
    print(f"  total premium:     ${summary['total_premium_usd']:,.0f}")
    print(f"  avg PnL/trade:     ${summary['avg_pnl_per_trade']:,.2f}")
    print(f"  annualized Sharpe: {summary['sharpe_annualized']:.2f}")
    print(f"  max drawdown:      {summary['max_drawdown_pct']:.1%}")
    years = summary["n_trades"] / 52.0
    if years > 0:
        annret = (summary["total_pnl_usd"] / args.bankroll) / years
        print(f"  ann. return on bankroll: {annret:.1%}")

    # Per-trade journal for future analysis.
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "config": asdict(cfg),
        "summary": summary,
        "trades": [asdict(t) for t in result.trades],
    }
    # asdict stores dates as date objects — convert to ISO.
    for t in payload["trades"]:
        for k in ("entry_date", "expiry_date"):
            t[k] = t[k].isoformat() if hasattr(t[k], "isoformat") else t[k]
    out.write_text(json.dumps(payload, indent=2, default=str))
    print(f"\nWrote {out} ({len(payload['trades'])} trades)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
