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
``_NOTIONAL_PER_UNIT_CENTS`` controls scale).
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
from sibyl.trading.festina.forward_returns import _load_date_close, excess_forward_return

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
# and the next sweep retries it (#2515). The timer fires before the equity
# price ingest, so a row is normally unpriced on the day it falls due. After
# this many days past its horizon the sweep stops retrying and closes the row
# ``matured = TRUE`` with a NULL excess: the ticker's series ended (delisting,
# rename, acquisition). Never while the benchmark itself lacks the exit bar —
# that is our outage, not the ticker's.
NO_PRICE_GIVE_UP_DAYS = 30

# A matured row with no excess is, by construction, one the sweep closed
# without a price; no other writer sets ``matured = TRUE``. Readers count it
# with this predicate (no schema column carries the status).
NO_PRICE_CLOSED_SQL = "matured AND excess_return_pct IS NULL"

# The maturity sweep is daily. Rows due (since 00:00 UTC) for longer than this
# that no sweep has touched in this long mean the sweep is not running (#2515).
SWEEP_STALE_AFTER = timedelta(hours=26)


@dataclass
class MaturitySweep:
    """What one maturity sweep did, per ticker for the rows it could not price."""

    as_of: date
    due: int = 0
    priced: int = 0
    # Left matured = FALSE for lack of a price; retried by the next sweep.
    unpriced: Counter[str] = field(default_factory=Counter)
    # Closed matured = TRUE with no price, NO_PRICE_GIVE_UP_DAYS past horizon.
    gave_up: Counter[str] = field(default_factory=Counter)

    @property
    def matured(self) -> int:
        return self.priced + sum(self.gave_up.values())

    def summary(self, top_n: int = 10) -> str:
        return (
            f"as_of={self.as_of} due={self.due} matured={self.matured} "
            f"(priced {self.priced}, closed without a price {sum(self.gave_up.values())}); "
            f"left unmatured for lack of price {sum(self.unpriced.values())}"
            f"{_top(self.unpriced, top_n)}"
        )


def _top(counts: Counter[str], top_n: int) -> str:
    if not counts:
        return ""
    shown = ", ".join(f"{t} {n}" for t, n in counts.most_common(top_n))
    more = len(counts) - top_n
    return f" [{shown}{f', +{more} more ticker(s)' if more > 0 else ''}]"


def maturity_sweep_state(
    *,
    due_unmatured: int,
    oldest_due_date: date | None,
    last_swept_at: datetime | None,
    now: datetime,
) -> str:
    """``idle`` (nothing due), ``ok``, or ``not_running`` (#2515).

    ``last_swept_at`` is the newest ``updated_at`` the sweep wrote: it stamps
    every due row it examines, matured or retried. Rows due for less than
    ``SWEEP_STALE_AFTER`` are waiting for their first scheduled sweep.
    """
    if due_unmatured <= 0 or oldest_due_date is None:
        return "idle"
    due_since = datetime.combine(oldest_due_date, datetime.min.time(), tzinfo=UTC)
    if now - due_since <= SWEEP_STALE_AFTER:
        return "ok"
    if last_swept_at is not None and now - last_swept_at <= SWEEP_STALE_AFTER:
        return "ok"
    return "not_running"


def maturity_status(
    cur: Any, *, now: datetime, horizon: int, cohort: str = COHORT_FESTINA
) -> dict[str, Any]:
    """Read the sweep's liveness from ``festina_shadow_pnl`` (one aggregate).

    ``matured_n`` counts the panel's own (cohort, horizon) rows with a P&L —
    uncapped, unlike the chart series.
    """
    cur.execute(
        f"""
        SELECT
            count(*) FILTER (WHERE NOT matured
                             AND entry_date + horizon_days <= %(today)s) AS due_unmatured,
            min(entry_date + horizon_days) FILTER (WHERE NOT matured
                             AND entry_date + horizon_days <= %(today)s) AS oldest_due,
            max(updated_at) FILTER (WHERE updated_at > created_at) AS last_swept_at,
            count(*) FILTER (WHERE {NO_PRICE_CLOSED_SQL}) AS no_price_closed,
            count(*) FILTER (WHERE matured AND cohort = %(cohort)s
                             AND horizon_days = %(horizon)s
                             AND hypothetical_pnl_cents IS NOT NULL) AS matured_n
        FROM festina_shadow_pnl
        """,
        # UTC: the sweep's own due rule (``as_of`` defaults to the UTC day).
        {"today": civil_day(now, Basis.INTERNAL_UTC), "cohort": cohort, "horizon": horizon},
    )
    due, oldest, last, no_price, matured_n = cur.fetchone() or (0, None, None, 0, 0)
    return {
        "state": maturity_sweep_state(
            due_unmatured=int(due or 0), oldest_due_date=oldest, last_swept_at=last, now=now
        ),
        "due_unmatured": int(due or 0),
        "oldest_due_date": oldest.isoformat() if oldest else None,
        "last_swept_at": last.isoformat() if last else None,
        "no_price_closed": int(no_price or 0),
        "matured_n": int(matured_n or 0),
        "stale_after_hours": int(SWEEP_STALE_AFTER.total_seconds() // 3600),
    }


class _PriceStore(Protocol):
    """Structural type for the price-store argument."""

    def load_prices(self, ticker: str) -> Any:  # pandas DataFrame at runtime
        ...


class FestinaShadowPnL:
    """Seed + mature hypothetical-P&L rows for Festina runs.

    Two operations:

    - :meth:`seed_run` writes one row per (ticker, cohort, horizon) at
      run time, capturing the entry close price. The composite cohort
      covers every ticker the run scored; the v7-baseline cohort covers
      the top-20 by v7 model rank (if provided via ``baseline_tickers``).

    - :meth:`mature` walks rows where ``entry_date + horizon_days`` has
      passed and ``matured = FALSE``, fills in the exit-price + excess
      return + hypothetical-PnL, then flips the flag. A row it cannot
      price stays unmatured and is retried (see ``NO_PRICE_GIVE_UP_DAYS``).
      Idempotent — safe to invoke daily.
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
        FALSE`` and retried by the next sweep (#2515) — until
        ``NO_PRICE_GIVE_UP_DAYS`` past its horizon, when it is closed with
        a NULL excess, provided the benchmark has a bar on/after the exit
        date. Every retried row gets ``updated_at`` stamped: that is the
        sweep's heartbeat for the dashboard's liveness check.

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
                           entry_price_cents, verdict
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
        benchmark_last = self._last_bar(self._benchmark)

        updates: list[tuple[Any, ...]] = []
        retried: list[tuple[Any, ...]] = []
        for run_id, ticker, cohort, horizon_days, entry_date, entry_cents, verdict in pending:
            try:
                excess = excess_forward_return(
                    self.store,
                    ticker,
                    self._benchmark,
                    datetime.combine(entry_date, datetime.min.time(), tzinfo=UTC),
                    horizon_days,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "festina mature: excess return failed for %s (run_id=%d): %s",
                    ticker,
                    run_id,
                    exc,
                )
                excess = None

            exit_date = entry_date + timedelta(days=horizon_days)
            if excess is None:
                give_up_on = exit_date + timedelta(days=NO_PRICE_GIVE_UP_DAYS)
                exit_bar = datetime.combine(exit_date, datetime.min.time(), tzinfo=UTC)
                if as_of < give_up_on or benchmark_last is None or benchmark_last < exit_bar:
                    result.unpriced[ticker] += 1
                    retried.append((run_id, ticker, cohort, horizon_days))
                    continue
                result.gave_up[ticker] += 1
            else:
                result.priced += 1

            # Exit price — best-effort; row matures even if we can only
            # compute excess return (the benchmark-adjusted view), since
            # that's the primary attribution signal.
            exit_cents = self._close_price_cents(ticker, exit_date)

            weight = VERDICT_WEIGHTS.get(verdict or "HOLD", 0.0)
            hypothetical_pnl_cents: int | None
            if excess is None:
                hypothetical_pnl_cents = None
            else:
                hypothetical_pnl_cents = int(round(weight * excess * _NOTIONAL_PER_UNIT_CENTS))

            # Net-of-cost haircut (Lever 1, piece b). The hypothetical
            # cohorts are NOT 1:1 with broker fills (seeded from close
            # prices at run time), so a *modeled* round-trip cost is the
            # honest haircut. cost_model_for is a per-share cost; we size
            # it as a FRACTION of the position notional (entry-relative
            # bps) and apply it round-trip, scaled by |weight| so a
            # TRIM/EXIT (smaller position) pays proportionally less.
            net_pnl_cents: int | None
            turnover_cost_cents: int | None
            if hypothetical_pnl_cents is None or not entry_cents:
                net_pnl_cents = None
                turnover_cost_cents = None
            else:
                from sibyl.execution.strategy_cost_presets import cost_model_for

                cm = cost_model_for("us_equity", price_cents=entry_cents)
                # per_side_cost_cents is the one-way slippage+fee per share.
                cost_fraction = cm.per_side_cost_cents(entry_cents) / entry_cents  # ≈ 1bp one-way
                turnover_cost_cents = int(
                    round(2 * cost_fraction * abs(weight) * _NOTIONAL_PER_UNIT_CENTS)
                )
                net_pnl_cents = hypothetical_pnl_cents - turnover_cost_cents

            # benchmark_return_pct is the SPY return component; cheap to
            # recompute if we have the SPY series, but the existing
            # helper only returns the difference. Store excess only; the
            # benchmark column stays NULL on this pass and can be filled
            # by a follow-up sweep if the operator wants it.
            updates.append(
                (
                    exit_cents,
                    None,  # benchmark_return_pct — populated by a separate task
                    excess if excess is None else float(excess) * 100.0,  # store percent
                    hypothetical_pnl_cents,
                    net_pnl_cents,
                    turnover_cost_cents,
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
            logger.warning(
                "festina mature: closed %d rows without a price, %d+ days past horizon%s",
                sum(result.gave_up.values()),
                NO_PRICE_GIVE_UP_DAYS,
                _top(result.gave_up, 10),
            )
        return result

    # ─── Helpers ──────────────────────────────────────────────

    def _last_bar(self, ticker: str) -> datetime | None:
        """``ticker``'s newest bar, keyed exactly as ``excess_forward_return``
        keys it (UTC midnight of the bar's date); None if it has none."""
        try:
            bars = _load_date_close(self.store, ticker)
            return max(bars) if bars else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("festina mature: cannot read %s prices: %s", ticker, exc)
            return None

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
    """Gross→net attribution over matured ``festina_composite`` rows (Lever 1, b).

    The net columns (``net_pnl_cents`` / ``turnover_cost_cents``) were added
    in migration 038 and are populated only for rows matured *after* that
    deploy — so the gross/net sums are taken over the subset where
    ``net_pnl_cents IS NOT NULL`` (apples-to-apples; older rows have no net).

    Returns a dict with:

    - ``n_net``         — count of matured rows that carry a net P&L
    - ``gross_cents``   — Σ hypothetical_pnl_cents over those rows
    - ``net_cents``     — Σ net_pnl_cents
    - ``cost_cents``    — Σ turnover_cost_cents (the modeled haircut)
    - ``cost_drag_pct`` — cost_cents / |gross_cents| × 100 (0.0 if gross == 0)

    Fail-open: returns a zeroed dict on any DB error — a read-only readout
    must never crash its caller.
    """
    zero = {
        "n_net": 0,
        "gross_cents": 0,
        "net_cents": 0,
        "cost_cents": 0,
        "cost_drag_pct": 0.0,
    }
    try:
        if db is None:
            db = get_db()
        with db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        count(*) FILTER (WHERE net_pnl_cents IS NOT NULL) AS n_net,
                        COALESCE(SUM(hypothetical_pnl_cents)
                                 FILTER (WHERE net_pnl_cents IS NOT NULL), 0) AS gross_cents,
                        COALESCE(SUM(net_pnl_cents), 0) AS net_cents,
                        COALESCE(SUM(turnover_cost_cents), 0) AS cost_cents
                    FROM festina_shadow_pnl
                    WHERE matured = TRUE AND cohort = %s
                    """,
                    (COHORT_FESTINA,),
                )
                row = cur.fetchone()
    except Exception as exc:  # noqa: BLE001 — fail-open read for the operator readout
        logger.warning("net_summary read failed: %s", exc)
        return zero

    if not row:
        return zero
    gross_cents = int(row[1] or 0)
    cost_cents = int(row[3] or 0)
    cost_drag_pct = (cost_cents / abs(gross_cents) * 100.0) if gross_cents else 0.0
    return {
        "n_net": int(row[0] or 0),
        "gross_cents": gross_cents,
        "net_cents": int(row[2] or 0),
        "cost_cents": cost_cents,
        "cost_drag_pct": cost_drag_pct,
    }
