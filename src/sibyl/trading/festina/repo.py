"""Persistence for Festina weekly runs (ADR-002 run-stored pattern).

Wraps the `festina_runs` table (migration 004) with insert + read_latest
operations. Follows the existing Sibyl repository pattern used by
PaperTradingStateDB / ModelRegistryDB — lazy SibylDatabase acquisition,
single-transaction writes, cursor-scoped reads.

Schema recap (migration 004):

    festina_runs(
        run_id BIGSERIAL PK,
        run_at TIMESTAMPTZ DEFAULT now(),
        config_hash TEXT,
        n_tickers INT, n_sources INT,
        scores JSONB, briefing_md TEXT,
        operator_override JSONB DEFAULT '{}', notes TEXT
    )
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from psycopg2.extras import execute_values

from sibyl.db import SibylDatabase, get_db
from sibyl.trading.festina.runner import FestinaRunResult


def _row_to_dict(row: tuple) -> dict[str, object]:
    """Convert a festina_runs SELECT row (9 cols) to the dict shape
    both get_latest() and iter_runs_in_window() return. Factored to
    avoid drift between the two paths."""
    return {
        "run_id": row[0],
        "run_at": row[1],
        "config_hash": row[2],
        "n_tickers": row[3],
        "n_sources": row[4],
        "scores": row[5],
        "briefing_md": row[6],
        "operator_override": row[7],
        "notes": row[8],
    }


# event_bus is duck-typed (object with publish_cross_domain); `Any` is imported
# above alongside the rest of typing. No import-cycle risk.

logger = logging.getLogger(__name__)


class FestinaRunRepository:
    """Read/write access to `festina_runs`."""

    # Cross-domain event topic for downstream consumers (dashboard, supervisor,
    # copy trader). Publishing happens after the INSERT commits, so subscribers
    # can safely read `festina_runs` without racing the writer.
    RUN_COMPLETED_EVENT: str = "festina.run_completed"

    def __init__(self, db: SibylDatabase | None = None, event_bus: Any | None = None) -> None:
        self._db = db
        # event_bus can be a PgEventBus or any object with publish_cross_domain
        # (signature: event_type: str, domain: str, payload: dict). None is
        # acceptable — insert_run will persist without publishing and log a
        # debug line so the silence is visible.
        self._event_bus = event_bus

    @property
    def db(self) -> SibylDatabase:
        if self._db is None:
            self._db = get_db()
        return self._db

    def insert_run(self, result: FestinaRunResult, notes: str = "") -> int:
        """Persist a run (run row only, no shadow) and return its run_id.

        For production flow, prefer `insert_run_and_shadow()` — writing
        the run without its shadow positions leaves an orphaned row that
        blocks the gate CLI's "latest run" lookup. This method exists for
        callers that explicitly do not need shadow rows (tests, one-off
        scripts).
        """
        payload = result.to_dict()
        scores_json = json.dumps(payload["scores"])
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                run_id = self._insert_run_row(cur, result, scores_json, notes)
        logger.info("Persisted Festina run %d (%d tickers)", run_id, result.n_tickers_scored)
        self._publish_run_completed(run_id, result)
        return run_id

    def insert_run_and_shadow(
        self,
        result: FestinaRunResult,
        notes: str = "",
        *,
        baseline_tickers: list[str] | None = None,
    ) -> int:
        """Persist run + shadow rows atomically in a single transaction.

        ``baseline_tickers`` (added 2026-05-21 audit Phase 3) seeds the
        ``equities_v7_baseline`` cohort in ``festina_shadow_pnl`` so the
        composite-vs-baseline attribution chart on the Festina dashboard
        has data. Caller resolves these from the production equities_v7
        model's top-N rank — passing ``None`` skips the baseline cohort
        (composite-only attribution, useful for tests).

        Required over the two-call pattern (`insert_run` + separate
        `FestinaShadowPortfolio.record_run`) because a crash between
        the two writes leaves an orphaned `festina_runs` row with no
        shadow positions. That orphan becomes the permanent "latest"
        row, blocking all future `sibyl festina gate` invocations.

        The shadow-rows INSERT uses `ON CONFLICT (run_id, ticker) DO
        NOTHING` so a retry after a partial success is safe.

        Returns the generated run_id. Publishes `festina.run_completed`
        on the event bus (if injected) only after the transaction
        commits — subscribers that read `festina_runs` won't race the
        writer.
        """
        payload = result.to_dict()
        scores_json = json.dumps(payload["scores"])
        shadow_rows = [
            (
                None,  # run_id placeholder, filled in once we have it
                ticker,
                result.verdicts[ticker],
                score.composite,
                score.acceleration,
            )
            for ticker, score in result.scores.items()
        ]
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                run_id = self._insert_run_row(cur, result, scores_json, notes)
                if shadow_rows:
                    # Rebind run_id now that we have it.
                    bound = [(run_id, *row[1:]) for row in shadow_rows]
                    # execute_values: single INSERT with expanded VALUES clause
                    # instead of N executemany round-trips.
                    execute_values(
                        cur,
                        """
                        INSERT INTO festina_shadow_positions
                            (run_id, ticker, verdict, composite, acceleration)
                        VALUES %s
                        ON CONFLICT (run_id, ticker) DO NOTHING
                        """,
                        bound,
                    )
        logger.info(
            "Persisted Festina run %d (%d tickers, %d shadow rows)",
            run_id,
            result.n_tickers_scored,
            len(shadow_rows),
        )
        # Seed festina_shadow_pnl rows for the realized-P&L tracker
        # (2026-05-21 audit Phase 3). Best-effort — a failure here
        # must not poison the run itself. The maturity sweep
        # (`sibyl festina mature`, daily) backfills exits.
        try:
            from sibyl.trading.festina.shadow_pnl import FestinaShadowPnL

            composites = {ticker: score.composite for ticker, score in result.scores.items()}
            FestinaShadowPnL(db=self.db).seed_run(
                run_id=run_id,
                verdicts=dict(result.verdicts),
                composites=composites,
                baseline_tickers=baseline_tickers,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("festina_shadow_pnl seed failed for run_id=%d: %s", run_id, exc)
        self._publish_run_completed(run_id, result)
        return run_id

    @staticmethod
    def _insert_run_row(cur: object, result: FestinaRunResult, scores_json: str, notes: str) -> int:
        """Shared INSERT statement for festina_runs; returns the generated run_id."""
        cur.execute(  # type: ignore[attr-defined]
            """
            INSERT INTO festina_runs
                (run_at, config_hash, n_tickers, n_sources,
                 scores, briefing_md, operator_override, notes)
            VALUES (%s, %s, %s, %s, %s::jsonb, %s, '{}'::jsonb, %s)
            RETURNING run_id
            """,
            (
                result.as_of,
                result.config_hash,
                result.n_tickers_scored,
                len(result.sources_fired),
                scores_json,
                result.briefing_md,
                notes,
            ),
        )
        run_id: int = cur.fetchone()[0]  # type: ignore[attr-defined]
        return run_id

    def _publish_run_completed(self, run_id: int, result: FestinaRunResult) -> None:
        """Emit a cross-domain `festina.run_completed` event. Best-effort —
        a failed publish must not poison the run itself."""
        if self._event_bus is None:
            logger.debug("No event bus configured; skipping festina.run_completed publish")
            return
        event_payload = {
            "run_id": run_id,
            "config_hash": result.config_hash,
            "as_of": result.as_of.isoformat(),
            "n_tickers": result.n_tickers_scored,
            "sources_fired": list(result.sources_fired),
        }
        try:
            self._event_bus.publish_cross_domain(
                self.RUN_COMPLETED_EVENT, "equities", event_payload
            )
        except (AttributeError, ValueError, RuntimeError, ConnectionError) as exc:
            logger.warning("festina.run_completed publish failed (run_id=%d): %s", run_id, exc)

    def get_latest(self) -> dict[str, Any] | None:
        """Return the most recent row as a dict, or None if empty."""
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT run_id, run_at, config_hash, n_tickers, n_sources,
                           scores, briefing_md, operator_override, notes
                    FROM festina_runs
                    ORDER BY run_at DESC
                    LIMIT 1
                    """
                )
                row = cur.fetchone()
        if row is None:
            return None
        return _row_to_dict(row)

    def get_by_id(self, run_id: int) -> dict[str, Any] | None:
        """Return a single run by id, or None if missing.

        Previously callers did iter_runs_in_window(1970, 2100) then filtered
        in Python — that loads every run's scores JSONB (~100-300 KB each)
        into memory just to find one row. Linear scan scales poorly as
        festina_runs accumulates.
        """
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT run_id, run_at, config_hash, n_tickers, n_sources,
                           scores, briefing_md, operator_override, notes
                    FROM festina_runs
                    WHERE run_id = %s
                    LIMIT 1
                    """,
                    (run_id,),
                )
                row = cur.fetchone()
        if row is None:
            return None
        return _row_to_dict(row)

    def get_verdicts(self, run_id: int) -> dict[str, str]:
        """Return {ticker -> engine verdict} for a run's shadow positions.

        Verdicts are HOLD/WATCH/TRIM/EXIT as computed by the operator gate
        (ConvictionGate), persisted in festina_shadow_positions at run
        insert. Returns empty dict if no rows (e.g. pre-gate run).
        """
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT ticker, verdict
                    FROM festina_shadow_positions
                    WHERE run_id = %s
                    """,
                    (run_id,),
                )
                return {ticker: verdict for ticker, verdict in cur.fetchall()}

    def iter_runs_in_window(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """Return rows with start <= run_at <= end, oldest first.

        Used by the autofit backfill (`sibyl festina backfill-autofit`).
        Returns a list (not a generator) so the DB connection closes
        before the caller iterates — otherwise a long backfill would
        hold a connection for the whole walk, starving other callers
        of the 5-connection pool.
        """
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT run_id, run_at, config_hash, n_tickers, n_sources,
                           scores, briefing_md, operator_override, notes
                    FROM festina_runs
                    WHERE run_at >= %s AND run_at <= %s
                    ORDER BY run_at ASC
                    """,
                    (start, end),
                )
                rows = cur.fetchall()
        return [_row_to_dict(r) for r in rows]

    def upsert_composite_stats(self, rows: list[dict[str, Any]]) -> int:
        """Insert (run_id, horizon_days, benchmark) → IC stats rows.

        Idempotent on the composite-PK via ON CONFLICT DO UPDATE so a
        rerun under the same parameters refreshes the stats instead of
        failing. Returns the number of rows persisted.

        Each input dict must carry: run_id, run_at, horizon_days,
        benchmark, n_tickers, rank_ic (or None), mean_composite,
        mean_excess, hit_rate (or None).
        """
        if not rows:
            return 0
        bound = [
            (
                r["run_id"],
                r["run_at"],
                r["horizon_days"],
                r["benchmark"],
                r["n_tickers"],
                r["rank_ic"],
                r["mean_composite"],
                r["mean_excess"],
                r["hit_rate"],
            )
            for r in rows
        ]
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                execute_values(
                    cur,
                    """
                    INSERT INTO festina_composite_stats
                        (run_id, run_at, horizon_days, benchmark, n_tickers,
                         rank_ic, mean_composite, mean_excess, hit_rate)
                    VALUES %s
                    ON CONFLICT (run_id, horizon_days, benchmark) DO UPDATE SET
                        run_at = EXCLUDED.run_at,
                        n_tickers = EXCLUDED.n_tickers,
                        rank_ic = EXCLUDED.rank_ic,
                        mean_composite = EXCLUDED.mean_composite,
                        mean_excess = EXCLUDED.mean_excess,
                        hit_rate = EXCLUDED.hit_rate,
                        recorded_at = now()
                    """,
                    bound,
                )
        return len(bound)

    def upsert_source_stats(
        self,
        rows: list[dict[str, Any]],
        *,
        refit_run_id: int | None = None,
        horizon_days: int = 90,
    ) -> int:
        """Snapshot per-source autofit stats into festina_source_stats.

        Used by the quarterly refit cron to persist
        `FestinaSourcePerformanceTracker.stats()` output so future cron
        invocations can read accumulated history instead of re-walking
        every prior festina_runs row.

        Each input dict carries: source, n_observations, n_periods,
        mean_ic (or None), std_ic (or None), ic_ir.

        `horizon_days` (default 90 — methodology canon) tags the row
        with the forward-return window the IC was computed against.
        Migration 017 made (source, horizon_days) the composite PK so
        a 30d partial-IC snapshot (cold-start visibility) can coexist
        with the authoritative 90d row without overwriting it.

        Snapshot semantics — last writer per (source, horizon_days)
        wins. For per-refit history, query `festina_runs` (autofit
        weights are recorded in the run notes).
        """
        if not rows:
            return 0
        bound = [
            (
                r["source"],
                horizon_days,
                r["n_observations"],
                r["n_periods"],
                r.get("mean_ic"),
                r.get("std_ic"),
                r["ic_ir"],
                refit_run_id,
            )
            for r in rows
        ]
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                execute_values(
                    cur,
                    """
                    INSERT INTO festina_source_stats
                        (source, horizon_days, n_observations, n_periods,
                         mean_ic, std_ic, ic_ir, refit_run_id)
                    VALUES %s
                    ON CONFLICT (source, horizon_days) DO UPDATE SET
                        n_observations = EXCLUDED.n_observations,
                        n_periods = EXCLUDED.n_periods,
                        mean_ic = EXCLUDED.mean_ic,
                        std_ic = EXCLUDED.std_ic,
                        ic_ir = EXCLUDED.ic_ir,
                        refit_at = now(),
                        refit_run_id = EXCLUDED.refit_run_id
                    """,
                    bound,
                )
        return len(bound)

    def get_source_stats(self, *, horizon_days: int = 90) -> dict[str, dict[str, Any]]:
        """Return the latest snapshot for every source at a given horizon.

        Default horizon=90 matches the methodology canon and the row
        that quarterly refit consumers expect. Pass `horizon_days=30`
        for the partial-IC cold-start view.

        Matches the keys produced by `upsert_source_stats` so a future
        warm-start path can rebuild the tracker's posterior directly.
        """
        with self.db.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT source, horizon_days, n_observations, n_periods,
                           mean_ic, std_ic, ic_ir, refit_at, refit_run_id
                    FROM festina_source_stats
                    WHERE horizon_days = %s
                    """,
                    (horizon_days,),
                )
                rows = cur.fetchall()
        return {
            row[0]: {
                "source": row[0],
                "horizon_days": row[1],
                "n_observations": row[2],
                "n_periods": row[3],
                "mean_ic": row[4],
                "std_ic": row[5],
                "ic_ir": row[6],
                "refit_at": row[7],
                "refit_run_id": row[8],
            }
            for row in rows
        }

    def set_operator_override(self, run_id: int, overrides: dict[str, str]) -> None:
        """Attach operator HOLD/WATCH/TRIM/EXIT overrides to a run.

        `overrides` maps ticker -> operator-chosen verdict. Stored as
        JSONB, fully replacing any prior override on the row. The
        decision-gate CLI is the expected caller.

        Uses RETURNING + fetchone to detect a missing run_id reliably —
        psycopg2's `rowcount` is -1 under some cursor configurations, so
        a `rowcount != 1` check can spuriously raise.
        """
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE festina_runs
                       SET operator_override = %s::jsonb
                     WHERE run_id = %s
                    RETURNING run_id
                    """,
                    (json.dumps(overrides), run_id),
                )
                if cur.fetchone() is None:
                    raise LookupError(f"festina_runs row {run_id} not found")
