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
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

# Lifted to module-scope so tests can monkeypatch via
# `sibyl.trading.festina.shadow_pnl.execute_values` — the previous
# function-local import was unpatchable and the smoke gate caught it
# (`MISSING — monkeypatch.setattr target no longer exists`).
from psycopg2.extras import execute_values

from sibyl.db import SibylDatabase, get_db
from sibyl.trading.festina.forward_returns import excess_forward_return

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
      return + hypothetical-PnL, then flips the flag. Idempotent — safe
      to invoke daily, even if the previous run already matured some
      rows.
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
        """Fill exit-price + excess-return + hypothetical-PnL for any rows
        whose horizon clock has elapsed AND matured = FALSE.

        Idempotent — uses the `matured = FALSE` filter so re-running on
        the same day is a no-op for already-filled rows.

        Returns the number of rows that transitioned to matured.
        """
        if as_of is None:
            as_of = datetime.now(tz=UTC).date()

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
            return 0

        updates: list[tuple[Any, ...]] = []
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

            # Exit price — best-effort; row matures even if we can only
            # compute excess return (the benchmark-adjusted view), since
            # that's the primary attribution signal.
            exit_date = entry_date + timedelta(days=horizon_days)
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

        # Bulk UPDATE — one round-trip per row via executemany is fine
        # at the typical run scale (a few hundred rows per maturity day).
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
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

        logger.info("festina mature: matured %d rows at %s", len(updates), as_of)
        return len(updates)

    # ─── Helpers ──────────────────────────────────────────────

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
