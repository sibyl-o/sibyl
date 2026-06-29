"""Conviction read-model — the CSP executor's single source of truth.

The OCaml CSP engine read conviction from a file-based IPC JSON
(``festina_conviction.json``) that proved to be a fragile, multi-writer,
race-clobbered mirror: on 2026-06-29 it was frozen at an empty snapshot while
the real weekly Festina allocation had run fine and persisted to Postgres
(``festina_runs`` / ``festina_shadow_positions``). The fix (2nd expert panel,
6/7) is to read the authoritative allocation DIRECTLY from PG behind a thin
read-model, and delete the IPC from the read path.

``build_conviction`` is the PURE filter (verdict precedence + composite gate),
unit-testable without a database. ``PgConvictionSource`` is the thin impure
adapter over ``FestinaRunRepository`` that adds the freshness guard.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

HELD_VERDICTS = ("HOLD", "WATCH")
DEFAULT_MIN_COMPOSITE = 0.60
DEFAULT_MAX_AGE_DAYS = 8.0  # weekly cadence + 1 day grace


class StaleConvictionError(RuntimeError):
    """Latest Festina run is older than the freshness guard allows.

    Raised (rather than returning an empty set) so the executor fails LOUD —
    a stale allocation must never silently translate to "sell nothing", which
    is indistinguishable from a healthy idle run (the failure mode that hid
    the 74-cycle/0-order bug for so long)."""


@dataclass(frozen=True)
class Conviction:
    """One eligible CSP name: a HOLD/WATCH verdict with its composite score."""

    ticker: str
    verdict: str  # HOLD | WATCH
    composite: float


@dataclass(frozen=True)
class ConvictionSnapshot:
    """The eligible conviction set from one Festina run, with provenance."""

    run_id: int
    run_at: datetime
    lines: tuple[Conviction, ...]


class AllocationSource(Protocol):
    """Seam: where the executor gets its conviction set. PG-backed in prod,
    a fake in tests."""

    def latest(self, *, now: datetime | None = ...) -> ConvictionSnapshot: ...


def build_conviction(
    verdicts: Mapping[str, str],
    overrides: Mapping[str, str] | None,
    scores: Mapping[str, Mapping[str, object]] | None,
    *,
    min_composite: float = DEFAULT_MIN_COMPOSITE,
) -> list[Conviction]:
    """Pure: resolve the eligible CSP conviction set from raw Festina rows.

    Verdict precedence matches ``_publish_festina_conviction_ipc`` exactly:
    operator override > engine verdict (festina_shadow_positions) > default
    "HOLD". Only HOLD/WATCH names with composite >= ``min_composite`` are
    eligible; TRIM/EXIT are dropped (Festina wants out — never sell new puts).
    """
    override = overrides or {}
    sc = scores or {}
    # Union of tickers that have any signal: engine verdicts + explicit overrides.
    tickers = set(verdicts) | set(override)
    out: list[Conviction] = []
    for ticker in sorted(tickers):
        verdict = override.get(ticker) or verdicts.get(ticker) or "HOLD"
        if verdict not in HELD_VERDICTS:
            continue
        row = sc.get(ticker) or {}
        raw = row.get("composite", 0.0)
        try:
            composite = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            composite = 0.0
        if composite < min_composite:
            continue
        out.append(Conviction(ticker=ticker, verdict=verdict, composite=composite))
    return out


def is_stale(run_at: datetime, now: datetime, max_age_days: float) -> bool:
    """Pure freshness check. Naive timestamps are treated as UTC."""
    if run_at.tzinfo is None:
        run_at = run_at.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return run_at < now - timedelta(days=max_age_days)


class PgConvictionSource:
    """Read the latest Festina conviction set directly from Postgres.

    Thin adapter over ``FestinaRunRepository`` — never exposes its schema to
    the executor, which depends only on ``AllocationSource`` + ``Conviction``.
    """

    def __init__(
        self,
        repo: object | None = None,
        *,
        min_composite: float = DEFAULT_MIN_COMPOSITE,
        max_age_days: float = DEFAULT_MAX_AGE_DAYS,
    ) -> None:
        if repo is None:
            from sibyl.trading.festina.repo import FestinaRunRepository

            repo = FestinaRunRepository()
        self._repo = repo
        self._min_composite = min_composite
        self._max_age_days = max_age_days

    def latest(self, *, now: datetime | None = None) -> ConvictionSnapshot:
        now = now or datetime.now(UTC)
        run = self._repo.get_latest()  # type: ignore[attr-defined]
        if run is None:
            raise StaleConvictionError("no Festina runs in festina_runs")
        run_id = int(run["run_id"])
        run_at = run["run_at"]
        if is_stale(run_at, now, self._max_age_days):
            raise StaleConvictionError(
                f"latest Festina run {run_id} at {run_at} is older than "
                f"{self._max_age_days}d — refusing to sell on stale conviction"
            )
        verdicts = self._repo.get_verdicts(run_id)  # type: ignore[attr-defined]
        lines = build_conviction(
            verdicts,
            run.get("operator_override"),
            run.get("scores"),
            min_composite=self._min_composite,
        )
        return ConvictionSnapshot(run_id=run_id, run_at=run_at, lines=tuple(lines))
