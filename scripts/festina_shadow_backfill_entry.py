#!/usr/bin/env python3
"""Fill entry price, benchmark return, turnover cost and net P&L on matured
``festina_shadow_pnl`` rows, and correct exit prices taken from the wrong bar
(2026-11-28).

WHY
---
The Festina run seeds its rows before its entry day's close exists, so
``entry_price_cents`` was NULL on every row, and the maturity sweep's
net-of-cost step skips a row with no entry price: ``net_pnl_cents`` and
``turnover_cost_cents`` stayed NULL everywhere. ``benchmark_return_pct`` was
hard-coded NULL. And on a weekend or holiday entry date (runs 86, 87, 89) the old
sweep took ``exit_price_cents`` from a different bar than the excess return. The
sweep now writes all of these from one ``ForwardLegs`` (``FestinaShadowPnL
.price_row``). This tool brings the rows that matured before that change to the
same state, through the same ``legs`` / ``row_economics`` and the same store.

WHAT IT WRITES
--------------
Only matured rows that carry a stored excess return. Excess, weighted P&L,
``matured`` and ``updated_at`` are never touched (``updated_at`` is the sweep's
heartbeat for the dashboard, ``maturity_status``, and bumping it would hide a
dead sweep). Every row is repriced from today's store:

- ``turnover_cost_cents``: the modeled cost, ``shadow_pnl.modeled_cost_cents``
  (5 bp of the position a side, the equities paper book's). It depends on the
  verdict only, so every row gets it.
- ``net_pnl_cents``: the STORED weighted P&L minus the cost (the stored cost when
  there is one), so it always reconciles with the gross the dashboard sums.
- ``benchmark_return_pct``: it depends only on the row's window,
  ``(entry_date, horizon_days)``. It is written when a row of the same window
  REPRODUCES (today's store gives its stored excess within
  ``EXCESS_TOLERANCE_PCT`` and its weighted P&L exactly), which shows the
  benchmark's bars are the ones the window was priced with.
- ``entry_price_cents``: only on a row that reproduces AND whose stored exit is
  on today's basis (it equals today's close on the excess's exit bar, or on the
  bar the old sweep used, which is then corrected). Then ``exit / entry - 1`` is
  the stored ticker leg. Every other row keeps a NULL entry: a revised ticker's
  T close today sits on a different basis from its stored exit and excess, and
  a fill is permanent, so NULL is the choice that can still be filled right.
- ``exit_price_cents`` (the one value REPLACED): on a reproducing row whose
  stored exit is exactly what the old sweep's path gives today and differs from
  the close on the excess's exit bar, it is set to that close. Compare-and-set
  on the value read, so it is idempotent and never clobbers another write. The
  old and new values go to the provenance file.
- Rows left with another bar's exit: the REVISED rows of the weekend/holiday
  runs 86, 87, 89 (782 of 21,154 on gmk, 2026-11-28) keep the old sweep's exit,
  from another bar than the excess. They do not reproduce, so nothing shows
  which basis their stored exit is on, and a corrected exit from today's
  re-based history would pair a new-basis price with the old-basis excess. Their
  entry stays NULL, so no exit/entry ratio can be formed from them. Each is
  listed in the provenance file with ``stored_exit_from_other_bar: true`` (and
  counted on the report's "left with a stored exit from another bar" line).

Every other column write is a ``COALESCE`` fill, so a second run changes
nothing. Before any write, every row that is not plain "exact" (each corrected
exit, each revised, rebased, unpriced or unreadable row) is written to a JSONL
provenance file under ``--provenance-dir``, so the classification survives the
apply.

A store error on a row (``OSError``, ``ValueError``, ``KeyError``, Arrow) counts
it ``read_error``; any other exception is a bug and propagates (non-zero exit,
the transaction rolled back). If every row fails to read, or no row reproduces
(a wrong ``--data-dir`` or ``--benchmark``), it refuses with exit 2 and writes
nothing.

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
import json
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

# The stored excess is NUMERIC(12, 6) percent: a reproduced float may differ by
# the rounding (<= 5e-7 pp), never by more.
EXCESS_TOLERANCE_PCT = 1e-6

# Report class boundary only (no write depends on it): a row off by more than
# this is filed ``bars_changed``, not ``revised``. gmk's largest revision on
# 2026-11-28 was 0.125 pp.
REVISION_MAX_PCT = 0.25

SELECT_SQL = """
SELECT run_id, ticker, cohort, horizon_days, entry_date, entry_price_cents, exit_price_cents,
       verdict, excess_return_pct, hypothetical_pnl_cents,
       benchmark_return_pct, turnover_cost_cents, net_pnl_cents
FROM festina_shadow_pnl
WHERE matured AND excess_return_pct IS NOT NULL
ORDER BY run_id, ticker, cohort, horizon_days
"""

FILL_SQL = """
UPDATE festina_shadow_pnl
SET entry_price_cents    = COALESCE(entry_price_cents, %s),
    benchmark_return_pct = COALESCE(benchmark_return_pct, %s),
    turnover_cost_cents  = COALESCE(turnover_cost_cents, %s),
    net_pnl_cents        = COALESCE(net_pnl_cents, %s)
WHERE run_id = %s AND ticker = %s AND cohort = %s AND horizon_days = %s
  AND matured AND excess_return_pct IS NOT NULL
"""

EXIT_FIX_SQL = """
UPDATE festina_shadow_pnl
SET exit_price_cents = %s
WHERE run_id = %s AND ticker = %s AND cohort = %s AND horizon_days = %s
  AND matured AND excess_return_pct IS NOT NULL AND exit_price_cents = %s
"""

FILLED = ("entry_price_cents", "benchmark_return_pct", "turnover_cost_cents", "net_pnl_cents")


def _store_errors() -> tuple[type[BaseException], ...]:
    errors: tuple[type[BaseException], ...] = (OSError, ValueError, KeyError)
    try:
        import pyarrow

        errors += (pyarrow.ArrowException,)
    except ImportError:  # pragma: no cover - pyarrow ships with the store
        pass
    return errors


STORE_ERRORS = _store_errors()


class BackfillBroken(RuntimeError):
    """The pass cannot be trusted: nothing read, or nothing reproduced."""


@dataclass(frozen=True)
class Row:
    run_id: int
    ticker: str
    cohort: str
    horizon_days: int
    entry_date: date
    entry_price_cents: int | None
    exit_price_cents: int | None
    verdict: str | None
    excess_return_pct: float
    hypothetical_pnl_cents: int | None
    benchmark_return_pct: float | None
    turnover_cost_cents: int | None
    net_pnl_cents: int | None

    @classmethod
    def from_db(cls, r: tuple[Any, ...]) -> Row:
        def _int(v: Any) -> int | None:
            return None if v is None else int(v)

        return cls(
            run_id=int(r[0]),
            ticker=str(r[1]),
            cohort=str(r[2]),
            horizon_days=int(r[3]),
            entry_date=r[4],
            entry_price_cents=_int(r[5]),
            exit_price_cents=_int(r[6]),
            verdict=r[7],
            excess_return_pct=float(r[8]),
            hypothetical_pnl_cents=_int(r[9]),
            benchmark_return_pct=None if r[10] is None else float(r[10]),
            turnover_cost_cents=_int(r[11]),
            net_pnl_cents=_int(r[12]),
        )

    @property
    def key(self) -> tuple[int, str, str, int]:
        return (self.run_id, self.ticker, self.cohort, self.horizon_days)

    @property
    def window(self) -> tuple[date, int]:
        return (self.entry_date, self.horizon_days)


@dataclass
class Assessed:
    """One row repriced from today's store, and what the backfill writes for it."""

    row: Row
    cls: str  # exact | exit_fixed | rebased | revised | bars_changed | no_price_now | read_error
    econ: Any = None  # shadow_pnl.RowEconomics, when today's store prices the row
    drift_pct: float | None = None
    old_path_exit_cents: int | None = None  # the old sweep's exit, read from today's store
    values: dict[str, Any] = field(default_factory=dict)  # the four columns, where NULL
    exit_fix: int | None = None  # the corrected exit price, when replaced
    # The old sweep's exit (first close on or after entry_date + H) is another
    # bar than the excess's: a weekend or holiday entry, whose T is a prior close.
    other_bar: bool = False

    @property
    def columns(self) -> tuple[str, ...]:
        """The NULL columns this fills."""
        return tuple(
            c for c in FILLED if getattr(self.row, c) is None and self.values.get(c) is not None
        )

    @property
    def changes(self) -> bool:
        return bool(self.columns) or self.exit_fix is not None

    def fill_params(self) -> tuple[Any, ...]:
        return (*(self.values.get(c) for c in FILLED), *self.row.key)

    def exit_fix_params(self) -> tuple[Any, ...]:
        return (self.exit_fix, *self.row.key, self.row.exit_price_cents)

    def provenance(self) -> dict[str, Any]:
        r = self.row
        return {
            "run_id": r.run_id,
            "ticker": r.ticker,
            "cohort": r.cohort,
            "horizon_days": r.horizon_days,
            "entry_date": r.entry_date.isoformat(),
            "class": self.cls,
            "excess_drift_pp": self.drift_pct,
            "stored_exit_price_cents": r.exit_price_cents,
            "exit_price_cents_set_to": self.exit_fix,
            "stored_exit_from_other_bar": self.other_bar,
            "filled": list(self.columns),
        }


@dataclass
class Plan:
    rows: list[Assessed] = field(default_factory=list)
    filled: Counter[str] = field(default_factory=Counter)
    classes: Counter[str] = field(default_factory=Counter)

    @property
    def n(self) -> int:
        return len(self.rows)

    @property
    def changes(self) -> list[Assessed]:
        return [a for a in self.rows if a.changes]

    @property
    def exit_fixes(self) -> list[Assessed]:
        return [a for a in self.rows if a.exit_fix is not None]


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


def _assess(row: Row, shadow: Any) -> Assessed:
    from sibyl.trading.festina.shadow_pnl import row_economics

    try:
        legs = shadow.legs(row.ticker, row.entry_date, row.horizon_days)
        old_exit = shadow._close_price_cents(
            row.ticker, row.entry_date + timedelta(days=row.horizon_days)
        )
    except STORE_ERRORS:
        return Assessed(row, "read_error")
    if legs is None:
        return Assessed(row, "no_price_now")
    econ = row_economics(legs, row.verdict)
    drift = abs(econ.excess_return_pct - row.excess_return_pct)
    a = Assessed(row, "", econ=econ, drift_pct=drift, old_path_exit_cents=old_exit)
    # The excess's exit bar is the first session on or after T + H, and T is on
    # or before entry_date; the old path's is the first on or after
    # entry_date + H. They differ exactly when the former falls before that date.
    old_target = datetime.combine(
        row.entry_date + timedelta(days=row.horizon_days), datetime.min.time(), tzinfo=UTC
    )
    a.other_bar = legs.exit_bar < old_target  # both UTC-midnight bar keys
    if drift > EXCESS_TOLERANCE_PCT or econ.hypothetical_pnl_cents != row.hypothetical_pnl_cents:
        a.cls = "revised" if drift <= REVISION_MAX_PCT else "bars_changed"
    elif row.exit_price_cents == econ.exit_price_cents:
        a.cls = "exact"
    elif row.exit_price_cents is not None and row.exit_price_cents == old_exit:
        a.cls, a.exit_fix = "exit_fixed", econ.exit_price_cents
    else:
        a.cls = "rebased"  # reproduces, but its stored exit is on another basis
    return a


def plan(rows: list[Row], shadow: Any) -> Plan:
    """What the backfill would write (the rules are in the module docstring)."""
    from sibyl.trading.festina.shadow_pnl import modeled_cost_cents

    out = Plan(rows=[_assess(r, shadow) for r in rows])
    if out.rows and all(a.cls == "read_error" for a in out.rows):
        raise BackfillBroken(f"no row could be read from the price store ({out.n:,} tried)")
    benchmark: dict[tuple[date, int], float] = {}
    for a in out.rows:
        if a.cls in ("exact", "exit_fixed", "rebased"):
            benchmark.setdefault(a.row.window, a.econ.benchmark_return_pct)
    if out.rows and not benchmark:
        raise BackfillBroken(
            f"0 of {out.n:,} rows reproduce their stored excess: a wrong --data-dir or --benchmark?"
        )
    for a in out.rows:
        r = a.row
        cost = r.turnover_cost_cents
        if cost is None:
            cost = modeled_cost_cents(r.verdict)
        a.values = {
            "entry_price_cents": (
                a.econ.entry_price_cents if a.cls in ("exact", "exit_fixed") else None
            ),
            "benchmark_return_pct": benchmark.get(r.window),
            "turnover_cost_cents": cost,
            "net_pnl_cents": (
                None if r.hypothetical_pnl_cents is None else r.hypothetical_pnl_cents - cost
            ),
        }
        out.classes[a.cls] += 1
        out.filled.update(a.columns)
    return out


def write_provenance(p: Plan, directory: Path, *, apply: bool) -> Path:
    """Every row that is not plain "exact", one JSON line each. Written before
    any UPDATE."""
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"{stamp}-{'apply' if apply else 'dry-run'}.jsonl"
    with path.open("w", encoding="utf-8") as fh:
        for a in p.rows:
            if a.cls != "exact":
                fh.write(json.dumps(a.provenance(), sort_keys=True) + "\n")
    return path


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


def _samples(changes: list[Assessed], n: int) -> list[Assessed]:
    """One change of each class first (exact, exit_fixed, revised), then spread."""
    picks: list[Assessed] = []
    for cls in ("exact", "exit_fixed", "revised"):
        first = next((a for a in changes if a.cls == cls), None)
        if first is not None and len(picks) < n:
            picks.append(first)
    rest = [a for a in changes if a not in picks]
    picks += [rest[i] for i in _spread(len(rest), n - len(picks))]
    return picks


def report(p: Plan, *, apply: bool, samples: int, provenance: Path | None) -> list[str]:
    head = "APPLIED" if apply else "DRY RUN (read-only transaction, nothing written)"
    lines = [
        f"festina_shadow_pnl entry/benchmark/net backfill: {head}",
        f"rows in scope (matured with a stored excess): {p.n:,}",
        f"{'changed' if apply else 'would change'}: {_of(len(p.changes), p.n)}",
    ]
    for c in FILLED:
        lines.append(f"  {c:<21} filled on {_of(p.filled[c], p.n)}")
    lines.append(
        f"  exit_price_cents      corrected on {_of(len(p.exit_fixes), p.n)} "
        "(stored exit taken from another bar than the excess)"
    )
    lines.append("classes: " + ", ".join(f"{k} {v:,}" for k, v in sorted(p.classes.items())))
    left = sum(1 for a in p.rows if a.other_bar and a.exit_fix is None and a.cls != "exact")
    if left:
        lines.append(
            f"  left with a stored exit from another bar than the excess: {_of(left, p.n)} "
            "(not reproducing, so not corrected; listed in the provenance file)"
        )
    drifts = [
        a.drift_pct
        for a in p.rows
        if a.cls in ("revised", "bars_changed") and a.drift_pct is not None
    ]
    if drifts:
        lines.append(
            f"  revised + bars_changed: |excess drift| <= {max(drifts):.6f} pp; "
            "entry left NULL, benchmark from a reproducing row of the window"
        )
    if provenance is not None:
        n_prov = sum(1 for a in p.rows if a.cls != "exact")
        lines.append(f"provenance: {n_prov:,} rows -> {provenance}")

    by_scope: dict[tuple[str, int], list[int]] = {}
    for a in p.rows:
        net = a.row.net_pnl_cents if a.row.net_pnl_cents is not None else a.values["net_pnl_cents"]
        cost = a.row.turnover_cost_cents
        if cost is None:
            cost = a.values["turnover_cost_cents"]
        if net is None:
            continue
        acc = by_scope.setdefault((a.row.cohort, a.row.horizon_days), [0, 0, 0, 0])
        acc[0] += 1
        acc[1] += a.row.hypothetical_pnl_cents or 0
        acc[2] += cost
        acc[3] += net
    if by_scope:
        lines.append("after this pass, per (cohort, horizon); horizons overlap, never sum them:")
        for (cohort, h), (n, gross, cost, net) in sorted(by_scope.items()):
            lines.append(
                f"  {cohort} {h}d: n={n:,} weighted gross {_usd(gross)} "
                f"cost {_usd(cost)} net {_usd(net)}"
            )

    picks = _samples(p.changes, samples)
    if picks:
        lines.append(f"sample recomputations ({len(picks)}):")
        for a in picks:
            r, v = a.row, a.values
            exit_new = a.exit_fix if a.exit_fix is not None else r.exit_price_cents
            entry = v["entry_price_cents"]
            ratio = (
                f"exit/entry-1 {(exit_new / entry - 1) * 100:.4f}%"
                if entry and exit_new
                else "exit/entry-1 n/a"
            )
            bench = v["benchmark_return_pct"]
            ticker_leg = f"{r.excess_return_pct + bench:.4f}%" if bench is not None else "n/a"
            lines.append(
                f"  {a.cls} run {r.run_id} {r.ticker} {r.cohort} {r.horizon_days}d {r.verdict} "
                f"entry {r.entry_date}: entry_price_cents {r.entry_price_cents} -> {entry}; "
                f"exit_price_cents {r.exit_price_cents} -> {exit_new}; "
                f"benchmark_return_pct {r.benchmark_return_pct} -> "
                f"{'None' if bench is None else f'{bench:.6f}'}; "
                f"{ratio} vs stored ticker leg {ticker_leg}; weighted "
                f"{r.hypothetical_pnl_cents} - cost {v['turnover_cost_cents']} = net "
                f"{v['net_pnl_cents']}"
            )
    return lines


def run(
    db: Any,
    shadow: Any,
    *,
    apply: bool,
    samples: int = 3,
    provenance_dir: Path | None = None,
) -> tuple[Plan, list[str]]:
    """One pass. Dry run: a READ ONLY transaction, rolled back. Apply: one
    transaction, committed on success. The provenance file is written before
    any UPDATE."""
    prov: Path | None = None
    if apply:
        with db.transaction() as conn, conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute(SELECT_SQL)
            p = plan([Row.from_db(r) for r in cur.fetchall()], shadow)
            if provenance_dir is not None:
                prov = write_provenance(p, provenance_dir, apply=True)
            fills = [a.fill_params() for a in p.rows if a.columns]
            if fills:
                cur.executemany(FILL_SQL, fills)
            if p.exit_fixes:
                cur.executemany(EXIT_FIX_SQL, [a.exit_fix_params() for a in p.exit_fixes])
    else:
        with db.get_connection() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute(SELECT_SQL)
                    p = plan([Row.from_db(r) for r in cur.fetchall()], shadow)
            finally:
                conn.rollback()
        if provenance_dir is not None:
            prov = write_provenance(p, provenance_dir, apply=False)
    return p, report(p, apply=apply, samples=samples, provenance=prov)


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
    ap.add_argument(
        "--provenance-dir",
        default="data/festina_shadow_backfill",
        help="where the per-row provenance JSONL goes (default: data/festina_shadow_backfill)",
    )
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
    try:
        _, lines = run(
            db,
            shadow,
            apply=args.apply,
            samples=args.samples,
            provenance_dir=Path(args.provenance_dir),
        )
    except BackfillBroken as exc:
        print(f"BROKEN: {exc}; nothing written", file=sys.stderr)
        return 2
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
