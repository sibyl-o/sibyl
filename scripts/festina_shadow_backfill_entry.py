#!/usr/bin/env python3
"""Fill entry price, benchmark return, turnover cost and net P&L on matured
``festina_shadow_pnl`` rows (2026-11-28).

WHY
---
The Festina run seeds its rows before its entry day's close exists, so
``entry_price_cents`` was NULL on every row, and the maturity sweep's
net-of-cost step skips a row with no entry price: ``net_pnl_cents`` and
``turnover_cost_cents`` stayed NULL everywhere. ``benchmark_return_pct`` was
hard-coded NULL. The sweep now fills all four at maturity through
``FestinaShadowPnL.price_row``. This tool fills the rows that matured before
that change, through the SAME ``price_row`` and the same price store.

WHAT IT WRITES
--------------
Only matured rows that carry a stored excess return. Each of the four columns
is written only when it is NULL (``COALESCE``), so a second run changes
nothing. Excess, weighted P&L, exit price, ``matured`` and ``updated_at`` are
never touched. ``updated_at`` is the maturity sweep's heartbeat for the
dashboard (``maturity_status``), and a backfill that bumped it would hide a dead
sweep. ``net_pnl_cents`` is the row's STORED weighted P&L minus the modeled
cost, so the net always reconciles with the gross the dashboard sums.

Each row is repriced through ``price_row`` and falls in one class:

- exact: today's store reproduces the stored excess (within
  ``EXCESS_TOLERANCE_PCT``) and weighted P&L. All four columns are the sweep's
  own values for the row.
- revised: the ticker's history was revised after the row matured (on gmk,
  2026-11-28, closes revised on 105 tickers, at most 0.13 pp of excess), so the
  stored excess is off by at most ``REVISION_MAX_PCT``. The benchmark return
  depends only on the row's window, ``(entry_date, horizon_days)``, so it is
  written only when an exact row in the same window shows the benchmark's bars
  are the ones the row was priced with. The entry price is the revised T close,
  and the cost follows from it.
- skipped, never written: no price today, a read error, a revision larger than
  ``REVISION_MAX_PCT``, or no exact row in the window.

USAGE (operator, on gmk, from the checkout the sweep runs in)
-------------------------------------------------------------
    set -a; . /etc/sibyl/env; set +a
    .venv/bin/python scripts/festina_shadow_backfill_entry.py           # dry run (read-only txn)
    .venv/bin/python scripts/festina_shadow_backfill_entry.py --apply   # one transaction

``--data-dir`` defaults to the sweep's own store (``data/equities`` under the
working directory), so run it from the checkout the timer runs in or pass it.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

# The stored excess is NUMERIC(12, 6) percent: a reproduced float may differ by
# the rounding (<= 5e-7 pp), never by more.
EXCESS_TOLERANCE_PCT = 1e-6

# A larger gap than this is not a price revision: the row's bars changed.
REVISION_MAX_PCT = 1.0

SELECT_SQL = """
SELECT run_id, ticker, cohort, horizon_days, entry_date, entry_price_cents, verdict,
       excess_return_pct, hypothetical_pnl_cents,
       benchmark_return_pct, turnover_cost_cents, net_pnl_cents
FROM festina_shadow_pnl
WHERE matured AND excess_return_pct IS NOT NULL
ORDER BY run_id, ticker, cohort, horizon_days
"""

UPDATE_SQL = """
UPDATE festina_shadow_pnl
SET entry_price_cents    = COALESCE(entry_price_cents, %s),
    benchmark_return_pct = COALESCE(benchmark_return_pct, %s),
    turnover_cost_cents  = COALESCE(turnover_cost_cents, %s),
    net_pnl_cents        = COALESCE(net_pnl_cents, %s)
WHERE run_id = %s AND ticker = %s AND cohort = %s AND horizon_days = %s
  AND matured AND excess_return_pct IS NOT NULL
"""

FILLED = ("entry_price_cents", "benchmark_return_pct", "turnover_cost_cents", "net_pnl_cents")


@dataclass(frozen=True)
class Row:
    run_id: int
    ticker: str
    cohort: str
    horizon_days: int
    entry_date: date
    entry_price_cents: int | None
    verdict: str | None
    excess_return_pct: float
    hypothetical_pnl_cents: int | None
    benchmark_return_pct: float | None
    turnover_cost_cents: int | None
    net_pnl_cents: int | None

    @classmethod
    def from_db(cls, r: tuple[Any, ...]) -> Row:
        return cls(
            run_id=int(r[0]),
            ticker=str(r[1]),
            cohort=str(r[2]),
            horizon_days=int(r[3]),
            entry_date=r[4],
            entry_price_cents=None if r[5] is None else int(r[5]),
            verdict=r[6],
            excess_return_pct=float(r[7]),
            hypothetical_pnl_cents=None if r[8] is None else int(r[8]),
            benchmark_return_pct=None if r[9] is None else float(r[9]),
            turnover_cost_cents=None if r[10] is None else int(r[10]),
            net_pnl_cents=None if r[11] is None else int(r[11]),
        )

    @property
    def key(self) -> tuple[int, str, str, int]:
        return (self.run_id, self.ticker, self.cohort, self.horizon_days)


@dataclass(frozen=True)
class Change:
    row: Row
    econ: Any  # shadow_pnl.RowEconomics
    revised: bool  # today's store reprices the ticker within REVISION_MAX_PCT, not exactly

    @property
    def drift_pct(self) -> float:
        return float(abs(self.econ.excess_return_pct - self.row.excess_return_pct))

    def values(self) -> dict[str, Any]:
        """The four columns, as this backfill would write them where NULL."""
        cost = self.econ.turnover_cost_cents
        gross = self.row.hypothetical_pnl_cents
        return {
            "entry_price_cents": self.econ.entry_price_cents,
            "benchmark_return_pct": self.econ.benchmark_return_pct,
            "turnover_cost_cents": cost,
            "net_pnl_cents": None if cost is None or gross is None else gross - cost,
        }

    @property
    def columns(self) -> tuple[str, ...]:
        """The NULL columns this fills."""
        v = self.values()
        return tuple(c for c in FILLED if getattr(self.row, c) is None and v[c] is not None)

    def params(self) -> tuple[Any, ...]:
        v = self.values()
        return (*(v[c] for c in FILLED), *self.row.key)


@dataclass
class Plan:
    n: int = 0
    changes: list[Change] = field(default_factory=list)
    complete: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    filled: Counter[str] = field(default_factory=Counter)

    @property
    def revised(self) -> list[Change]:
        return [c for c in self.changes if c.revised]


class _CachedStore:
    """Memoizes ``load_prices`` per ticker for one pass: each row re-reads its
    ticker and the benchmark, and the pricing only reads the frame."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._frames: dict[str, Any] = {}

    def load_prices(self, ticker: str) -> Any:
        if ticker not in self._frames:
            self._frames[ticker] = self._inner.load_prices(ticker)
        return self._frames[ticker]


def plan(rows: list[Row], shadow: Any) -> Plan:
    """What the backfill would write, through ``shadow.price_row`` (the classes
    are in the module docstring)."""
    out = Plan(n=len(rows))
    priced: list[Change] = []
    exact_windows: set[tuple[date, int]] = set()
    for row in rows:
        if all(getattr(row, c) is not None for c in FILLED):
            out.complete += 1
            continue
        try:
            econ = shadow.price_row(
                row.ticker, row.entry_date, row.horizon_days, row.verdict, row.entry_price_cents
            )
        except Exception:  # noqa: BLE001 - an unreadable file skips the row, never fails the pass
            out.skipped["read_error"] += 1
            continue
        if econ is None:
            out.skipped["no_price_now"] += 1
            continue
        exact = (
            abs(econ.excess_return_pct - row.excess_return_pct) <= EXCESS_TOLERANCE_PCT
            and econ.hypothetical_pnl_cents == row.hypothetical_pnl_cents
        )
        if exact:
            exact_windows.add((row.entry_date, row.horizon_days))
        priced.append(Change(row, econ, revised=not exact))
    for ch in priced:
        if ch.revised and ch.drift_pct > REVISION_MAX_PCT:
            out.skipped["revised_beyond_max"] += 1
            continue
        if ch.revised and (ch.row.entry_date, ch.row.horizon_days) not in exact_windows:
            out.skipped["benchmark_unverified"] += 1
            continue
        columns = ch.columns
        if not columns:
            out.skipped["nothing_computable"] += 1
            continue
        out.changes.append(ch)
        out.filled.update(columns)
    return out


def _of(x: int, n: int) -> str:
    return f"{x:,} of {n:,}"


def _usd(cents: int) -> str:
    return f"{'-' if cents < 0 else ''}${abs(cents) / 100:,.2f}"


def _spread(k: int, n: int) -> list[int]:
    """``n`` indices spread evenly over ``range(k)``, first and last included."""
    if k <= 0 or n <= 0:
        return []
    if k <= n:
        return list(range(k))
    if n == 1:
        return [0]
    return sorted({i * (k - 1) // (n - 1) for i in range(n)})


def report(p: Plan, *, apply: bool, samples: int) -> list[str]:
    head = "APPLIED" if apply else "DRY RUN (read-only transaction, nothing written)"
    lines = [
        f"festina_shadow_pnl entry/benchmark/net backfill: {head}",
        f"rows in scope (matured with a stored excess): {p.n:,}",
        f"{'changed' if apply else 'would change'}: {_of(len(p.changes), p.n)}",
    ]
    for c in FILLED:
        lines.append(f"  {c:<21} filled on {_of(p.filled[c], p.n)}")
    revised = p.revised
    if revised:
        worst = max(c.drift_pct for c in revised)
        lines.append(
            f"  of which revised: {_of(len(revised), p.n)} (ticker history revised since "
            f"maturity, |excess drift| <= {worst:.6f} pp; net = stored weighted P&L - cost)"
        )
    lines.append(f"already complete: {_of(p.complete, p.n)}")
    skipped = sum(p.skipped.values())
    detail = ", ".join(f"{k} {v:,}" for k, v in sorted(p.skipped.items()))
    lines.append(f"skipped: {_of(skipped, p.n)}{f' ({detail})' if detail else ''}")

    by_scope: dict[tuple[str, int], list[int]] = {}
    for ch in p.changes:
        v = ch.values()
        if v["net_pnl_cents"] is None:
            continue
        acc = by_scope.setdefault((ch.row.cohort, ch.row.horizon_days), [0, 0, 0, 0])
        acc[0] += 1
        acc[1] += ch.row.hypothetical_pnl_cents or 0
        acc[2] += v["turnover_cost_cents"]
        acc[3] += v["net_pnl_cents"]
    if by_scope:
        lines.append("net of modeled cost over the rows this fills (cohort, horizon):")
        for (cohort, h), (n, gross, cost, net) in sorted(by_scope.items()):
            lines.append(
                f"  {cohort} {h}d: n={n:,} weighted gross {_usd(gross)} "
                f"cost {_usd(cost)} net {_usd(net)}"
            )

    picks = _samples(p.changes, samples)
    if picks:
        lines.append(f"sample recomputations ({len(picks)}):")
        for ch in picks:
            r, e, v = ch.row, ch.econ, ch.values()
            lines.append(
                f"  {'revised' if ch.revised else 'exact'} run {r.run_id} {r.ticker} {r.cohort} "
                f"{r.horizon_days}d {r.verdict} entry {r.entry_date}: entry_price_cents "
                f"{r.entry_price_cents} -> {v['entry_price_cents']}; benchmark_return_pct "
                f"{r.benchmark_return_pct} -> {v['benchmark_return_pct']:.6f}; excess stored "
                f"{r.excess_return_pct:.6f} recomputed {e.excess_return_pct:.6f}; weighted "
                f"{r.hypothetical_pnl_cents} - cost {v['turnover_cost_cents']} = net "
                f"{v['net_pnl_cents']}"
            )
    return lines


def _samples(changes: list[Change], n: int) -> list[Change]:
    """``n`` changes spread over the exact ones, the last slot a revised one
    when there is any."""
    revised = [c for c in changes if c.revised]
    exact = [c for c in changes if not c.revised]
    if not revised or n < 2:
        return [changes[i] for i in _spread(len(changes), n)]
    return [exact[i] for i in _spread(len(exact), n - 1)] + [revised[0]]


def run(db: Any, shadow: Any, *, apply: bool, samples: int = 3) -> tuple[Plan, list[str]]:
    """One pass. Dry run: a READ ONLY transaction, rolled back. Apply: one
    transaction, committed on success."""
    if apply:
        with db.transaction() as conn, conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute(SELECT_SQL)
            p = plan([Row.from_db(r) for r in cur.fetchall()], shadow)
            if p.changes:
                cur.executemany(UPDATE_SQL, [c.params() for c in p.changes])
    else:
        with db.get_connection() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute(SELECT_SQL)
                    p = plan([Row.from_db(r) for r in cur.fetchall()], shadow)
            finally:
                conn.rollback()
    return p, report(p, apply=apply, samples=samples)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--apply", action="store_true", help="write, in one transaction")
    ap.add_argument(
        "--data-dir",
        default="data/equities",
        help="equity price store the sweep reads (default: data/equities, the sweep's)",
    )
    ap.add_argument("--benchmark", default="SPY")
    ap.add_argument("--samples", type=int, default=3)
    args = ap.parse_args(argv)

    prices = Path(args.data_dir) / "prices"
    if not prices.is_dir():
        print(f"BROKEN: no price store at {prices}", file=sys.stderr)
        return 1

    from sibyl.db import SibylDatabase
    from sibyl.domains.equities.data.store import EquityDataStore
    from sibyl.trading.festina.shadow_pnl import FestinaShadowPnL

    try:
        db = SibylDatabase.from_env()
    except Exception as exc:  # noqa: BLE001 - a backfill that cannot read is broken
        print(f"BROKEN: cannot open the database: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    store = _CachedStore(EquityDataStore(args.data_dir))
    shadow = FestinaShadowPnL(db=db, store=store, benchmark=args.benchmark)
    _, lines = run(db, shadow, apply=args.apply, samples=args.samples)
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
