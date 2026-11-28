"""Festina hypothetical P&L tracker (ADR-002 + 2026-05-21 audit Phase 3).

``FestinaShadowPortfolio`` records verdicts + composite scores per ticker
per run. ``CompositeICRow`` (``backtesting/festina_ic_backtest.py``)
measures rank-IC of the composite vs forward returns. Neither answers
the operator's actual question: **is Festina profitable?**

This module fills that gap. For every Festina run, it seeds rows into
``festina_shadow_pnl`` for each ticker × cohort × horizon — one cohort
for the Festina composite's verdict-weighted positions and a second for
an equities_v7-baseline cohort (top-20 by rank, equal-weight). When
``mature()`` runs daily, any rows whose horizon clock has elapsed get
their exit-price + excess-return + hypothetical-PnL filled in.

The endpoint ``/api/festina/pnl`` reads from this table to render the
"Festina vs v7 baseline" attribution chart on the Festina dashboard page.

Verdict → bucket weight mapping
-------------------------------

The hypothetical PnL assumes equal-weight by verdict bucket:

    HOLD / WATCH  → +1.0  (long the name)
    TRIM          → -0.25 (light short)
    EXIT          → -1.0  (full short)

The weight is multiplied by the excess return to produce per-ticker
hypothetical PnL in cents (notional $10,000 per +1 unit; the constant
``_NOTIONAL_PER_UNIT_CENTS`` controls scale). So ``hypothetical_pnl_cents``
is a WEIGHTED P&L, ``weight × excess × notional``: a +10% excess on an EXIT
row is −$1,000, not +$1,000. ``excess_return_pct`` is the unweighted ticker
return minus the benchmark return, and ``benchmark_return_pct`` that
benchmark return, both in percent.

Prices and costs
----------------
The run seeds its rows before the entry day's close exists, so the seed's
``entry_price_cents`` is normally NULL. At maturity the sweep writes the entry
and exit prices from the two bars the excess return is measured from
(:class:`~sibyl.trading.festina.forward_returns.ForwardLegs`), so
``exit / entry - 1`` is the excess's ticker leg, including on a weekend or
holiday entry date whose T bar is the prior close. The cost is
``EQUITY_COST_BPS_PER_SIDE`` (5 bp) on each side of the position, the equities
paper book's assumption; ``net_pnl_cents`` is the weighted P&L minus it.
``scripts/festina_shadow_backfill_entry.py`` fills rows that matured before
this (2026-11-28) through :meth:`FestinaShadowPnL.price_row`. Of those, the
revised rows of the weekend/holiday runs 86, 87, 89 (782 of 21,154) keep the
old sweep's exit, from another bar than the excess, with a NULL entry; the
backfill's provenance file lists them (``stored_exit_from_other_bar``).

Prices are the store's closes when the row is written: split- and
dividend-adjusted as of then, so a later re-ingest can move a ticker's levels
without changing the stored excess or prices.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

# Lifted to module-scope so tests can monkeypatch via
# `sibyl.trading.festina.shadow_pnl.execute_values` — the previous
# function-local import was unpatchable and the smoke gate caught it
# (`MISSING — monkeypatch.setattr target no longer exists`).
from psycopg2.extras import execute_values

from sibyl.civil import Basis, civil_day
from sibyl.db import SibylDatabase, get_db
from sibyl.trading.festina.forward_returns import (
    MAX_SLIPPAGE_DAYS,
    ForwardLegs,
    _load_date_close,
    _snap_forward,
    forward_return_legs,
    forward_window,
)

logger = logging.getLogger(__name__)

# Horizons tracked per run. Matches the 30/60/90 windows used elsewhere
# in the Festina source-stats pipeline; the 90d horizon is the canonical
# methodology window per docs/festina/weight-tuning-methodology.md.
DEFAULT_HORIZONS: tuple[int, ...] = (30, 60, 90)

# Notional dollar weight per +1 verdict-bucket unit. $10,000 mirrors
# the per-position cap typical for paper-trading; the absolute scale
# doesn't matter for the attribution chart (we plot cumulative excess
# return percent), but it keeps the dollar columns readable.
_NOTIONAL_PER_UNIT_CENTS = 1_000_000  # $10,000

# Cohort identifiers — keep these strings in lock-step with the API
# response shape (api_festina_pnl), the front-end widget, and tests.
COHORT_FESTINA = "festina_composite"
COHORT_V7_BASELINE = "equities_v7_baseline"

# Default benchmark for excess-return computation. Same as the existing
# backfill default in `forward_returns.py`.
DEFAULT_BENCHMARK = "SPY"

# The modeled cost per side of a hypothetical position, in basis points of its
# notional: the equities paper book's own assumption, so the shadow net and v7's
# paper P&L are net of the same cost. ``EquitiesValueStrategyConfig
# .round_trip_cost_bps`` (src/sibyl/config/schema.py:526, "per-side cost",
# 5.0 in every configs/paper_equities*.toml) is charged on each fill, buy and
# sell, by ``EquitiesValueTrader._cost`` (src/sibyl/trading/equities_value.py:840).
# So a round trip costs 10 bp. Pinned to both by test.
EQUITY_COST_BPS_PER_SIDE = 5.0

# Verdict → weight. Trim/exit are encoded as negative sizes because a
# Festina TRIM/EXIT verdict means "reduce/close the long" — relative to
# a hypothetical equal-weight portfolio of the full universe, that's a
# short. Operators reading the chart should think "this is what Festina
# saved (or cost) you vs holding the index".
VERDICT_WEIGHTS: dict[str, float] = {
    "HOLD": 1.0,
    "WATCH": 1.0,
    "TRIM": -0.25,
    "EXIT": -1.0,
}

# A due row whose excess return cannot be computed stays ``matured = FALSE``
# and the next sweep retries it (#2515); the timer fires before the equity
# price ingest, so a row is normally unpriced on the day it falls due. The
# sweep closes such a row ``matured = TRUE`` with a NULL excess only on
# positive evidence that the ticker's series ENDED (``no_price_reason``):
#   - nothing raised: an exception or an unreadable file is retried, never closed;
#   - the ticker's OWN last bar precedes the row's exit bar. A series that goes
#     on past its exit has a hole an ingest can fill, and is retried;
#   - the benchmark has a bar in the row's entry and exit snap windows (the
#     same snap the pricing uses; a benchmark hole is our outage, not the
#     ticker's) and bars NO_PRICE_GIVE_UP_DAYS past the exit, so the store is
#     current and a ticker still trading would carry bars past its exit;
#   - an earlier sweep already retried the row (``updated_at > created_at``),
#     so a backlog row first swept long after its exit still gets one retry.
# A rename looks like an ended series (BK became BNY on 2026-05-21), so the
# give-up warning names each ticker's last bar.
NO_PRICE_GIVE_UP_DAYS = 30
GIVE_UP = "give_up"

# A matured row with no excess is, by construction, one the sweep closed
# without a price; no other writer sets ``matured = TRUE``. Readers count it
# with this predicate (no schema column carries the status).
NO_PRICE_CLOSED_SQL = "matured AND excess_return_pct IS NULL"

# The maturity sweep is daily. Rows due (since 00:00 UTC) for longer than this
# that no sweep has touched in this long mean the sweep is not running (#2515).
SWEEP_STALE_AFTER = timedelta(hours=26)

# A sweep that runs but prices nothing new (a stale or missing price store,
# #2515). ``priced_through`` is the newest DUE date among priced rows: how far
# the store's data reaches, not when a sweep wrote it. A first sweep that prices
# an old backlog, or a daily trickle of late prices for old holes, says nothing
# about rows due after the data's reach (round 2). ``stalled``: a row due AFTER
# ``priced_through`` is still unpriced more than this many days after it fell
# due. A healthy store prices a row by D+5 (a Saturday exit before a Monday
# holiday snaps to Tuesday's bar, ingested Wednesday, swept Thursday). A dead
# ticker's row due on or before ``priced_through`` shares its due date with, or
# precedes, a row that priced, so its retries never count. Latency: the card's
# rows fall due weekly (Mondays), so a store that stops is flagged 6-12 days
# after the first sweep that runs without a bar a healthy store would hold.
PRICING_STALL_DAYS = 7

# The give-up warning names every closed ticker with its last bar, packed into
# log lines of at most this many characters (not a top-N: a rename wave must
# show every last bar).
GIVE_UP_LOG_LINE_CHARS = 1000


@dataclass
class MaturitySweep:
    """What one maturity sweep did, per ticker for the rows it could not price."""

    as_of: date
    due: int = 0
    priced: int = 0
    # Left matured = FALSE for lack of a price; retried by the next sweep.
    unpriced: Counter[str] = field(default_factory=Counter)
    # Why each of those was retried (``no_price_reason``'s labels).
    retry_reasons: Counter[str] = field(default_factory=Counter)
    # Closed matured = TRUE with no price: the ticker's series ended.
    gave_up: Counter[str] = field(default_factory=Counter)
    # Each given-up ticker's last bar, so a rename or delisting is visible.
    last_bar: dict[str, date | None] = field(default_factory=dict)

    @property
    def matured(self) -> int:
        return self.priced + sum(self.gave_up.values())

    def summary(self, top_n: int = 10) -> str:
        reasons = ", ".join(f"{r} {n}" for r, n in self.retry_reasons.most_common())
        return (
            f"as_of={self.as_of} due={self.due} matured={self.matured} "
            f"(priced {self.priced}, closed without a price {sum(self.gave_up.values())}); "
            f"left unmatured for lack of price {sum(self.unpriced.values())}"
            f"{f' ({reasons})' if reasons else ''}"
            f"{_top(self.unpriced, top_n)}"
        )


def _top(counts: Counter[str], top_n: int) -> str:
    if not counts:
        return ""
    shown = ", ".join(f"{t} {n}" for t, n in counts.most_common(top_n))
    more = len(counts) - top_n
    return f" [{shown}{f', +{more} more ticker(s)' if more > 0 else ''}]"


def _last_bar_lines(
    counts: Counter[str], last_bar: dict[str, date | None], max_chars: int
) -> list[str]:
    """Every ticker in ``counts`` with its last bar, packed into lines of at
    most ``max_chars`` (one entry is never split)."""
    lines: list[str] = []
    line = ""
    for t, n in counts.most_common():
        entry = f"{t} {n} (last bar {last_bar.get(t) or 'none'})"
        if line and len(line) + 2 + len(entry) > max_chars:
            lines.append(line)
            line = entry
        else:
            line = f"{line}, {entry}" if line else entry
    if line:
        lines.append(line)
    return lines


def _utc_midnight(d: date) -> datetime:
    """``d`` keyed as the price store keys a bar."""
    return datetime.combine(d, datetime.min.time(), tzinfo=UTC)


def no_price_reason(
    *,
    window: tuple[datetime, datetime],
    as_of: date,
    ticker_bars: dict[datetime, float] | None,
    benchmark_bars: dict[datetime, float] | None,
    retried_before: bool,
) -> str:
    """``GIVE_UP`` for a no-price row whose series ended, else why it is retried.

    ``window`` is the row's (entry, exit) bar keys from ``forward_window``; the
    bar dicts are ``_load_date_close`` output. The rule is stated above
    ``NO_PRICE_GIVE_UP_DAYS``.
    """
    if not benchmark_bars or any(
        _snap_forward(benchmark_bars, bar, MAX_SLIPPAGE_DAYS) is None for bar in window
    ):
        return "benchmark_gap"
    if not ticker_bars:
        return "no_ticker_prices"
    exit_bar = window[1]
    if max(ticker_bars) >= exit_bar:
        # The pricing rejects a non-positive close at T (``excess_forward_return``).
        for bars in (ticker_bars, benchmark_bars):
            key = _snap_forward(bars, window[0], MAX_SLIPPAGE_DAYS)
            if key is not None and bars[key] <= 0:
                return "bad_price"
        return "ticker_gap"
    evidence_from = exit_bar + timedelta(days=NO_PRICE_GIVE_UP_DAYS)
    if max(benchmark_bars) < evidence_from or _utc_midnight(as_of) < evidence_from:
        return "awaiting_exit_bar"
    if not retried_before:
        return "ended_not_yet_retried"
    return GIVE_UP


def maturity_sweep_state(
    *,
    due_unmatured: int,
    oldest_due_date: date | None,
    last_swept_at: datetime | None,
    now: datetime,
    oldest_awaiting_price: date | None = None,
) -> str:
    """``idle`` (nothing due), ``ok``, ``not_running`` or ``stalled`` (#2515).

    ``last_swept_at`` is the newest ``updated_at`` the sweep wrote: it stamps
    every due row it examines, matured or retried. Rows due for less than
    ``SWEEP_STALE_AFTER`` are waiting for their first scheduled sweep.
    ``oldest_awaiting_price`` is the oldest unpriced due date after
    ``priced_through``, the newest priced row's due date (see
    ``PRICING_STALL_DAYS``).
    """
    if due_unmatured <= 0 or oldest_due_date is None:
        return "idle"
    swept = now - _utc_midnight(oldest_due_date) <= SWEEP_STALE_AFTER or (
        last_swept_at is not None and now - last_swept_at <= SWEEP_STALE_AFTER
    )
    if not swept:
        return "not_running"
    if (
        oldest_awaiting_price is not None
        and (civil_day(now, Basis.INTERNAL_UTC) - oldest_awaiting_price).days > PRICING_STALL_DAYS
    ):
        return "stalled"
    return "ok"


def maturity_status(
    cur: Any, *, now: datetime, horizon: int, cohort: str = COHORT_FESTINA
) -> dict[str, Any]:
    """The sweep's liveness and the card's counts for one (cohort, horizon).

    One aggregate over the panel's own scope, so every count shares the card's
    label. ``matured_n`` is uncapped, unlike the chart series.
    """
    cur.execute(
        f"""
        WITH scope AS (
            SELECT matured, excess_return_pct, hypothetical_pnl_cents,
                   created_at, updated_at, entry_date + horizon_days AS due_on
            FROM festina_shadow_pnl
            WHERE cohort = %(cohort)s AND horizon_days = %(horizon)s
        ), priced AS (
            SELECT max(updated_at) AS last_priced_at, max(due_on) AS priced_through
            FROM scope WHERE matured AND excess_return_pct IS NOT NULL
        )
        SELECT
            count(*) FILTER (WHERE NOT matured AND due_on <= %(today)s) AS due_unmatured,
            min(due_on) FILTER (WHERE NOT matured AND due_on <= %(today)s) AS oldest_due,
            max(updated_at) FILTER (WHERE updated_at > created_at) AS last_swept_at,
            count(*) FILTER (WHERE {NO_PRICE_CLOSED_SQL}) AS no_price_closed,
            count(*) FILTER (WHERE matured AND hypothetical_pnl_cents IS NOT NULL) AS matured_n,
            max(last_priced_at) AS last_priced_at,
            min(due_on) FILTER (WHERE NOT matured AND due_on <= %(today)s
                AND (priced_through IS NULL OR due_on > priced_through))
                AS oldest_awaiting_price,
            max(priced_through) AS priced_through
        FROM scope CROSS JOIN priced
        """,
        # UTC: the sweep's own due rule (``as_of`` defaults to the UTC day).
        {"today": civil_day(now, Basis.INTERNAL_UTC), "cohort": cohort, "horizon": horizon},
    )
    row = cur.fetchone() or (0, None, None, 0, 0, None, None, None)
    due, oldest, last, no_price, matured_n, last_priced, awaiting, priced_through = row
    return {
        "state": maturity_sweep_state(
            due_unmatured=int(due or 0),
            oldest_due_date=oldest,
            last_swept_at=last,
            now=now,
            oldest_awaiting_price=awaiting,
        ),
        "due_unmatured": int(due or 0),
        "oldest_due_date": oldest.isoformat() if oldest else None,
        "last_swept_at": last.isoformat() if last else None,
        "last_priced_at": last_priced.isoformat() if last_priced else None,
        "priced_through": priced_through.isoformat() if priced_through else None,
        "oldest_awaiting_price_date": awaiting.isoformat() if awaiting else None,
        "no_price_closed": int(no_price or 0),
        "matured_n": int(matured_n or 0),
        "stale_after_hours": int(SWEEP_STALE_AFTER.total_seconds() // 3600),
        "stall_after_days": PRICING_STALL_DAYS,
    }


class _PriceStore(Protocol):
    """Structural type for the price-store argument."""

    def load_prices(self, ticker: str) -> Any:  # pandas DataFrame at runtime
        ...


@dataclass(frozen=True)
class RowEconomics:
    """What the maturity sweep writes for one priced row (money in cents,
    returns in percent). Entry, exit and excess come from one ``ForwardLegs``:
    ``exit / entry - 1`` is the ticker leg of ``excess_return_pct``, to the
    cent rounding of the two prices."""

    entry_price_cents: int
    exit_price_cents: int
    benchmark_return_pct: float
    excess_return_pct: float
    hypothetical_pnl_cents: int
    turnover_cost_cents: int
    net_pnl_cents: int


def modeled_cost_cents(verdict: str | None) -> int:
    """The modeled round-trip cost of one row's position, in cents.

    ``EQUITY_COST_BPS_PER_SIDE`` on each side of a ``|weight| ×
    _NOTIONAL_PER_UNIT_CENTS`` position: $10 on a HOLD/WATCH/EXIT row, $2.50 on
    a TRIM. It does not depend on the price, so a row needs no entry price to
    carry a cost or a net.
    """
    weight = VERDICT_WEIGHTS.get(verdict or "HOLD", 0.0)
    return int(round(2 * EQUITY_COST_BPS_PER_SIDE * abs(weight) * _NOTIONAL_PER_UNIT_CENTS / 1e4))


def row_economics(legs: ForwardLegs, verdict: str | None) -> RowEconomics:
    """One row's P&L from its forward-return legs.

    The entry and exit prices are the ticker's closes on the two bars the
    excess return was measured from. The weighted P&L is
    ``VERDICT_WEIGHTS[verdict] × excess × _NOTIONAL_PER_UNIT_CENTS``; the net
    is that minus :func:`modeled_cost_cents` (Lever 1, piece b: the hypothetical
    cohorts are not broker fills, so a modeled round-trip cost is the haircut).
    """
    weight = VERDICT_WEIGHTS.get(verdict or "HOLD", 0.0)
    hypothetical_pnl_cents = int(round(weight * legs.excess * _NOTIONAL_PER_UNIT_CENTS))
    turnover_cost_cents = modeled_cost_cents(verdict)
    return RowEconomics(
        entry_price_cents=int(round(legs.ticker_entry_close * 100)),
        exit_price_cents=int(round(legs.ticker_exit_close * 100)),
        benchmark_return_pct=legs.benchmark_return * 100.0,
        excess_return_pct=legs.excess * 100.0,
        hypothetical_pnl_cents=hypothetical_pnl_cents,
        turnover_cost_cents=turnover_cost_cents,
        net_pnl_cents=hypothetical_pnl_cents - turnover_cost_cents,
    )


class FestinaShadowPnL:
    """Seed + mature hypothetical-P&L rows for Festina runs.

    Two operations:

    - :meth:`seed_run` writes one row per (ticker, cohort, horizon) at
      run time, with the entry close price when the store already holds it
      (normally it does not: the run precedes its entry day's close). The
      composite cohort covers every ticker the run scored; the v7-baseline
      cohort covers the top-20 by v7 model rank (if provided via
      ``baseline_tickers``).

    - :meth:`mature` walks rows where ``entry_date + horizon_days`` has
      passed and ``matured = FALSE``, fills in the entry and exit prices (the
      closes the excess was measured from) + excess return + benchmark
      return + hypothetical-PnL + modeled cost + net, then flips the flag.
      A row it cannot
      price stays unmatured and is retried until its series is shown to
      have ended (see ``NO_PRICE_GIVE_UP_DAYS``). Idempotent — safe to
      invoke daily.
    """

    def __init__(
        self,
        *,
        db: SibylDatabase | None = None,
        store: _PriceStore | None = None,
        benchmark: str = DEFAULT_BENCHMARK,
        horizons: tuple[int, ...] = DEFAULT_HORIZONS,
    ) -> None:
        self._db = db
        self._store = store
        self._benchmark = benchmark
        self._horizons = horizons

    @property
    def db(self) -> SibylDatabase:
        if self._db is None:
            self._db = get_db()
        return self._db

    @property
    def store(self) -> _PriceStore:
        if self._store is None:
            # Lazy import — keeps the module loadable in test envs without
            # the equities domain installed (`get_db` is the only required
            # dependency for the maturity sweep).
            from sibyl.domains.equities.data.store import EquityDataStore

            self._store = EquityDataStore()
        return self._store

    # ─── Seeding ──────────────────────────────────────────────

    def seed_run(
        self,
        run_id: int,
        verdicts: dict[str, str],
        composites: dict[str, float],
        entry_date: date | None = None,
        baseline_tickers: list[str] | None = None,
    ) -> int:
        """Insert (ticker, cohort, horizon) rows for `run_id`.

        Args:
            run_id: festina_runs.run_id this batch attaches to.
            verdicts: ticker → verdict string (HOLD/WATCH/TRIM/EXIT).
            composites: ticker → composite score (for reference).
            entry_date: UTC date to anchor entry prices. Defaults to today.
            baseline_tickers: tickers to seed under COHORT_V7_BASELINE
                (typically top-20 by v7 rank, equal-weight). Pass ``[]``
                or ``None`` to skip the baseline cohort.

        Returns:
            Total rows attempted (composite + baseline × horizons).
            Use ON CONFLICT DO NOTHING so a retry inserts only the
            missing rows.
        """
        if entry_date is None:
            entry_date = datetime.now(tz=UTC).date()

        rows: list[tuple[Any, ...]] = []
        # Composite cohort — one row per (ticker, horizon) for every
        # scored ticker. Pull entry prices upfront in a small loop so
        # the SQL INSERT batches cleanly.
        for ticker, verdict in verdicts.items():
            entry_cents = self._close_price_cents(ticker, entry_date)
            composite = composites.get(ticker)
            for h in self._horizons:
                rows.append(
                    (
                        run_id,
                        ticker,
                        COHORT_FESTINA,
                        h,
                        entry_date,
                        entry_cents,
                        verdict,
                        composite,
                    )
                )

        # Baseline cohort — equal-weight top-N from the equities_v7
        # ranking. Verdict is synthetic ("HOLD") so the bucket weight
        # is +1 across the board; that's the apples-to-apples baseline
        # ("what if you just bought v7's top-20 and held?").
        for ticker in baseline_tickers or []:
            entry_cents = self._close_price_cents(ticker, entry_date)
            for h in self._horizons:
                rows.append(
                    (
                        run_id,
                        ticker,
                        COHORT_V7_BASELINE,
                        h,
                        entry_date,
                        entry_cents,
                        "HOLD",
                        None,
                    )
                )

        if not rows:
            return 0

        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                execute_values(
                    cur,
                    """
                    INSERT INTO festina_shadow_pnl
                        (run_id, ticker, cohort, horizon_days, entry_date,
                         entry_price_cents, verdict, composite)
                    VALUES %s
                    ON CONFLICT (run_id, ticker, cohort, horizon_days) DO NOTHING
                    """,
                    rows,
                )
        logger.info(
            "Seeded %d festina_shadow_pnl rows for run_id=%d "
            "(composite=%d, baseline=%d, horizons=%s)",
            len(rows),
            run_id,
            len(verdicts) * len(self._horizons),
            len(baseline_tickers or []) * len(self._horizons),
            list(self._horizons),
        )
        return len(rows)

    # ─── Maturing ─────────────────────────────────────────────

    def mature(self, as_of: date | None = None) -> int:
        """Run one maturity sweep; return the rows that transitioned to matured
        (priced, plus any closed without a price). See :meth:`sweep`."""
        return self.sweep(as_of).matured

    def sweep(self, as_of: date | None = None, *, write: bool = True) -> MaturitySweep:
        """Fill exit-price + excess-return + hypothetical-PnL for any rows
        whose horizon clock has elapsed AND matured = FALSE.

        A row whose excess return cannot be computed is left ``matured =
        FALSE`` and retried by the next sweep (#2515); it is closed with a
        NULL excess only when ``no_price_reason`` finds its series ended (the
        rule above ``NO_PRICE_GIVE_UP_DAYS``). Every retried row gets
        ``updated_at`` stamped: that is the sweep's heartbeat for the
        dashboard's liveness check, and the retry evidence the give-up needs.

        ``write=False`` computes the same result without any UPDATE (the
        CLI's ``--dry-run``).
        """
        if as_of is None:
            as_of = datetime.now(tz=UTC).date()
        result = MaturitySweep(as_of=as_of)

        # Pull all pending rows. Filtering server-side; the partial index
        # `festina_shadow_pnl_pending_idx` makes the scan tight.
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT run_id, ticker, cohort, horizon_days, entry_date,
                           entry_price_cents, verdict, updated_at > created_at
                    FROM festina_shadow_pnl
                    WHERE matured = FALSE
                      AND entry_date + (horizon_days || ' days')::interval <= %s::date
                    """,
                    (as_of,),
                )
                pending = cur.fetchall()

        if not pending:
            logger.info("festina mature: no pending rows at %s", as_of)
            return result
        result.due = len(pending)
        try:
            benchmark_bars = _load_date_close(self.store, self._benchmark)
        except Exception as exc:  # noqa: BLE001 - no give-up without the benchmark
            logger.warning("festina mature: cannot read %s prices: %s", self._benchmark, exc)
            benchmark_bars = None

        updates: list[tuple[Any, ...]] = []
        retried: list[tuple[Any, ...]] = []
        for (
            run_id,
            ticker,
            cohort,
            horizon_days,
            entry_date,
            _entry_cents,
            verdict,
            retried_before,
        ) in pending:
            observed_at = _utc_midnight(entry_date)
            reason: str | None = None
            try:
                econ = self.price_row(ticker, entry_date, horizon_days, verdict)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "festina mature: excess return failed for %s (run_id=%d): %s",
                    ticker,
                    run_id,
                    exc,
                )
                econ, reason = None, "read_error"

            exit_date = entry_date + timedelta(days=horizon_days)
            if econ is None:
                last_bar: date | None = None
                if reason is None:
                    reason, last_bar = self._no_price_reason(
                        ticker, observed_at, horizon_days, as_of, benchmark_bars, retried_before
                    )
                if reason != GIVE_UP:
                    result.unpriced[ticker] += 1
                    result.retry_reasons[reason] += 1
                    retried.append((run_id, ticker, cohort, horizon_days))
                    continue
                result.gave_up[ticker] += 1
                result.last_bar[ticker] = last_bar
            else:
                result.priced += 1

            # A priced row's entry and exit are the excess's own bars. A row
            # closed without a price writes NULL economics, a best-effort exit
            # (the first close on or after its exit date) and keeps whatever
            # entry the seed stored (the UPDATE COALESCEs it).
            if econ is None:
                exit_cents = self._close_price_cents(ticker, exit_date)
            else:
                exit_cents = econ.exit_price_cents
            updates.append(
                (
                    exit_cents,
                    econ.benchmark_return_pct if econ else None,
                    econ.excess_return_pct if econ else None,
                    econ.hypothetical_pnl_cents if econ else None,
                    econ.net_pnl_cents if econ else None,
                    econ.turnover_cost_cents if econ else None,
                    econ.entry_price_cents if econ else None,
                    run_id,
                    ticker,
                    cohort,
                    horizon_days,
                )
            )

        if write:
            # Bulk UPDATE — one round-trip per row via executemany is fine
            # at the typical run scale (a few hundred rows per maturity day).
            with self.db.transaction() as conn:
                with conn.cursor() as cur:
                    if updates:
                        cur.executemany(
                            """
                            UPDATE festina_shadow_pnl
                            SET exit_price_cents       = %s,
                                benchmark_return_pct   = %s,
                                excess_return_pct      = %s,
                                hypothetical_pnl_cents = %s,
                                net_pnl_cents          = %s,
                                turnover_cost_cents    = %s,
                                entry_price_cents      = COALESCE(%s, entry_price_cents),
                                matured                = TRUE,
                                updated_at             = now()
                            WHERE run_id       = %s
                              AND ticker       = %s
                              AND cohort       = %s
                              AND horizon_days = %s
                            """,
                            updates,
                        )
                    if retried:
                        cur.executemany(
                            """
                            UPDATE festina_shadow_pnl SET updated_at = now()
                            WHERE run_id = %s AND ticker = %s
                              AND cohort = %s AND horizon_days = %s
                            """,
                            retried,
                        )

        logger.info("festina mature: %s%s", "" if write else "(dry-run) ", result.summary())
        if result.gave_up:
            lines = _last_bar_lines(result.gave_up, result.last_bar, GIVE_UP_LOG_LINE_CHARS)
            for i, line in enumerate(lines, 1):
                logger.warning(
                    "festina mature: closed %d rows without a price (%d/%d): each ticker's "
                    "series ended before its exit, the benchmark is current %d+ days past it "
                    "[%s]",
                    sum(result.gave_up.values()),
                    i,
                    len(lines),
                    NO_PRICE_GIVE_UP_DAYS,
                    line,
                )
        return result

    # ─── Helpers ──────────────────────────────────────────────

    def price_row(
        self, ticker: str, entry_date: date, horizon_days: int, verdict: str | None
    ) -> RowEconomics | None:
        """The economics the sweep writes for one row, or None if unpriceable.

        The single pricing path: the sweep and
        ``scripts/festina_shadow_backfill_entry.py`` both call it. A store read
        error propagates (the sweep retries the row).
        """
        legs = self.legs(ticker, entry_date, horizon_days)
        return None if legs is None else row_economics(legs, verdict)

    def legs(self, ticker: str, entry_date: date, horizon_days: int) -> ForwardLegs | None:
        """The forward-return legs ``price_row`` prices a row from."""
        return forward_return_legs(
            self.store,
            ticker,
            self._benchmark,
            _utc_midnight(entry_date),
            horizon_days,
            max_slippage_days=MAX_SLIPPAGE_DAYS,
        )

    def _no_price_reason(
        self,
        ticker: str,
        observed_at: datetime,
        horizon_days: int,
        as_of: date,
        benchmark_bars: dict[datetime, float] | None,
        retried_before: bool,
    ) -> tuple[str, date | None]:
        """``no_price_reason`` for one row, plus the ticker's last bar."""
        try:
            bars = _load_date_close(self.store, ticker)
        except Exception as exc:  # noqa: BLE001 - an unreadable file is retried, never closed
            logger.warning("festina mature: cannot read %s prices: %s", ticker, exc)
            return "read_error", None
        reason = no_price_reason(
            window=forward_window(observed_at, horizon_days),
            as_of=as_of,
            ticker_bars=bars,
            benchmark_bars=benchmark_bars,
            retried_before=bool(retried_before),
        )
        return reason, civil_day(max(bars), Basis.INTERNAL_UTC) if bars else None

    def _close_price_cents(self, ticker: str, target_date: date) -> int | None:
        """Look up the close price for `ticker` on or after `target_date`.

        Returns price in cents (USD × 100). None if no price is available
        within a 5-day forward window (delisted, suspended, or fresh
        ticker without history).
        """
        try:
            df = self.store.load_prices(ticker)
        except Exception as exc:  # noqa: BLE001
            logger.debug("close_price_cents: load_prices failed for %s: %s", ticker, exc)
            return None
        if df is None or len(df) == 0:
            return None
        # The DataFrame has `date` + `close` columns per
        # EquityDataStore.load_prices' contract. Filter forward, take
        # the first matching bar.
        try:
            import pandas as pd  # local import keeps non-pandas envs lightweight

            mask = pd.to_datetime(df["date"]).dt.date >= target_date
            sub = df[mask]
            if len(sub) == 0:
                return None
            close = float(sub.iloc[0]["close"])
            return int(round(close * 100))
        except Exception as exc:  # noqa: BLE001
            logger.debug("close_price_cents: parse failed for %s: %s", ticker, exc)
            return None


def net_summary(db: SibylDatabase | None = None) -> dict[str, Any]:
    """Gross→net attribution over matured ``festina_composite`` rows, PER HORIZON
    (Lever 1, b).

    The 30/60/90-day rows of one (run, ticker) are overlapping hypothetical
    positions in the same name, so a sum across horizons counts one position up
    to three times: each horizon is reported on its own. Sums are over the rows
    that carry a net (``net_pnl_cents IS NOT NULL``), apples-to-apples.

    Returns ``n_net`` (rows with a net, all horizons; zero means no data) and
    ``by_horizon``: one dict per horizon, ascending, with ``horizon_days``,
    ``n_net``, ``gross_cents`` (Σ weighted P&L), ``net_cents``, ``cost_cents``
    (Σ modeled cost) and ``cost_drag_pct`` (cost / |gross| × 100, 0.0 if gross
    is 0).

    Fail-open: returns ``{"n_net": 0, "by_horizon": []}`` on any DB error — a
    read-only readout must never crash its caller.
    """
    zero: dict[str, Any] = {"n_net": 0, "by_horizon": []}
    try:
        if db is None:
            db = get_db()
        with db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT horizon_days,
                           count(*) AS n_net,
                           COALESCE(SUM(hypothetical_pnl_cents), 0) AS gross_cents,
                           COALESCE(SUM(net_pnl_cents), 0) AS net_cents,
                           COALESCE(SUM(turnover_cost_cents), 0) AS cost_cents
                    FROM festina_shadow_pnl
                    WHERE matured = TRUE AND cohort = %s AND net_pnl_cents IS NOT NULL
                    GROUP BY horizon_days
                    ORDER BY horizon_days
                    """,
                    (COHORT_FESTINA,),
                )
                rows = cur.fetchall()
    except Exception as exc:  # noqa: BLE001 — fail-open read for the operator readout
        logger.warning("net_summary read failed: %s", exc)
        return zero

    by_horizon = []
    for h, n, gross, net, cost in rows or []:
        gross_cents, cost_cents = int(gross or 0), int(cost or 0)
        by_horizon.append(
            {
                "horizon_days": int(h),
                "n_net": int(n or 0),
                "gross_cents": gross_cents,
                "net_cents": int(net or 0),
                "cost_cents": cost_cents,
                "cost_drag_pct": (cost_cents / abs(gross_cents) * 100.0) if gross_cents else 0.0,
            }
        )
    return {"n_net": sum(b["n_net"] for b in by_horizon), "by_horizon": by_horizon}
