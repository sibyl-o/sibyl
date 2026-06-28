"""Composite-level IC backtest for Festina runs.

Per-run cross-sectional Spearman Rank IC of the conviction *composite*
(not per-source — that's autofit's job) against T+horizon excess
returns vs SPY. Validates whether the weighted combination is more
predictive than its individual components.

Pipeline:

    festina_runs (windowed)
        → for each (run, ticker): join composite ↔ T+H excess return
        → per-run cross-sectional rank IC
        → CompositeICRow per run
        → aggregate: mean IC, IC IR, hit rate
        → optional persistence to festina_composite_stats

Reuses `forward_returns.excess_forward_return` (Festina backfill) and
`_stats.rank_correlation` (Festina autofit). No scipy dependency.

Why not autofit's tracker? Autofit measures *per-source* IC across
cohorts. This module measures *composite* IC per run — the question
is "does the combined signal, after weighting, beat the prior?" These
are different metrics; conflating them obscures whether the value
comes from the sources or the weighting.
"""

from __future__ import annotations

import hashlib
import logging
import statistics
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sibyl.trading.festina._stats import rank_correlation
from sibyl.trading.festina.forward_returns import excess_forward_return

logger = logging.getLogger(__name__)


def universe_hash(tickers: Iterable[str]) -> str:
    """Deterministic hash of the universe (cohort) tickers for one rebalance.

    The Phase-2 promotion gate (ADR-021 PR-C) pairs a challenger's per-rebalance
    IC against the incumbent's at the SAME ``window_anchor`` — but that pairing is
    only valid if BOTH scored the IDENTICAL universe. This hash makes the
    comparability ENFORCEABLE: the gate refuses to compare two
    ``model_performance_series`` rows whose ``universe_hash`` differs.

    The input is the COHORT that actually entered the IC (tickers with both a
    composite score AND a computable forward return), so the hash captures the
    exact name set the IC was measured over. Order-independent: the tickers are
    sorted + de-duped before hashing, so iteration order can't change the digest.
    Truncated SHA-256 (16 hex chars = 64 bits) — collision-negligible for a
    ~500-name universe, compact in the column.
    """
    uniq = sorted({str(t) for t in tickers})
    joined = ",".join(uniq)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class CompositeICRow:
    """Per-run snapshot: composite Rank IC + cohort metrics.

    `rank_ic` is None when the cohort had < 2 tickers with valid
    forward returns (cross-sectional correlation is undefined).
    """

    run_id: int
    run_at: datetime  # tz-aware UTC
    horizon_days: int
    benchmark: str
    n_tickers: int  # cohort size (after forward-return join)
    rank_ic: float | None
    mean_composite: float
    mean_excess: float
    hit_rate: float | None  # fraction of (composite>0) ↔ (excess>0) agreement
    # Deterministic hash of the sorted cohort tickers that entered the IC (the
    # universe this rebalance's IC was measured over). The ADR-021 Phase-2 gate
    # pairs challenger↔incumbent at the same rebalance ONLY when this matches, so a
    # non-comparable (e.g. survivorship-biased) universe can't be silently scored.
    # None when the cohort is empty (no IC to compare). Last field with a default so
    # positional construction of CompositeICRow stays back-compatible.
    universe_hash: str | None = None


@dataclass(frozen=True)
class CompositeICSummary:
    """Aggregate over a list of CompositeICRow.

    Note on `ic_ir` semantics: this is unsigned mean/stdev — a
    persistently-wrong composite produces a *negative* IR, signalling
    real predictive failure. This differs from `SourceStats.ic_ir`
    in autofit, which clips negative IR to 0 to keep the weight
    formula non-negative. Don't apply autofit's clip-at-zero rule
    here without thinking — for a composite-level diagnostic, knowing
    the sign matters.
    """

    n_runs: int  # rows with a valid IC (cohort size ≥ 2)
    mean_ic: float | None
    ic_stdev: float | None
    ic_ir: float | None  # mean / stdev (annualization left to caller); unsigned
    mean_hit_rate: float | None
    total_observations: int  # sum of n_tickers across rows


class _PriceStore(Protocol):
    def load_prices(self, ticker: str) -> object: ...


class _RunIterator(Protocol):
    def __iter__(self) -> Iterator[dict]: ...


def composite_rank_ic(
    runs: _RunIterator,
    store: _PriceStore,
    *,
    horizon_days: int = 90,
    benchmark: str = "SPY",
    max_slippage_days: int = 5,
) -> Iterator[CompositeICRow]:
    """Yield one CompositeICRow per run.

    A row's `rank_ic` is None when the cohort yields fewer than 2
    tickers with computable forward returns (delisted, no SPY history,
    horizon past data end). The row is still emitted so the caller can
    distinguish "missing data" from "no run."

    Args:
        runs: Iterable of run-dict rows (FestinaRunRepository shape:
            run_id, run_at, scores).
        store: Price store with `load_prices(ticker) -> DataFrame`.
        horizon_days: Forward-return horizon. 90d is the production default.
        benchmark: Excess-return reference ticker.
        max_slippage_days: Trading-day snap tolerance per
            `excess_forward_return`.

    Yields:
        CompositeICRow records, one per run, in the order `runs` produces them.
    """
    for run in runs:
        run_id = run.get("run_id")
        run_at = run.get("run_at")
        scores_by_ticker = run.get("scores") or {}
        if run_id is None or run_at is None or not scores_by_ticker:
            continue
        observed_at = _coerce_run_at(run_at)
        if observed_at is None:
            logger.warning("run_id=%s run_at not parseable", run_id)
            continue

        composites: list[float] = []
        excesses: list[float] = []
        cohort_tickers: list[str] = []  # tickers that entered the IC (for universe_hash)
        for ticker, score_dict in scores_by_ticker.items():
            composite = score_dict.get("composite")
            if composite is None:
                continue
            excess = excess_forward_return(
                store,
                ticker,
                benchmark,
                observed_at,
                horizon_days,
                max_slippage_days=max_slippage_days,
            )
            if excess is None:
                continue
            composites.append(float(composite))
            excesses.append(float(excess))
            cohort_tickers.append(str(ticker))

        n_tickers = len(composites)
        if n_tickers == 0:
            yield CompositeICRow(
                run_id=int(run_id),
                run_at=observed_at,
                horizon_days=horizon_days,
                benchmark=benchmark,
                n_tickers=0,
                rank_ic=None,
                mean_composite=0.0,
                mean_excess=0.0,
                hit_rate=None,
                universe_hash=None,
            )
            continue

        ic = rank_correlation(composites, excesses)
        hit = _hit_rate(composites, excesses)
        yield CompositeICRow(
            run_id=int(run_id),
            run_at=observed_at,
            horizon_days=horizon_days,
            benchmark=benchmark,
            n_tickers=n_tickers,
            rank_ic=ic,
            mean_composite=statistics.fmean(composites),
            mean_excess=statistics.fmean(excesses),
            hit_rate=hit,
            universe_hash=universe_hash(cohort_tickers),
        )


def aggregate(rows: Iterable[CompositeICRow]) -> CompositeICSummary:
    """Summarize a sequence of CompositeICRow.

    Mean IC + IC IR are over rows with a non-None `rank_ic` (cohort ≥ 2).
    `total_observations` sums every row's `n_tickers` so the caller can
    spot small-cohort runs that dominate a noisy estimate.
    """
    rows_list = list(rows)
    valid_ics = [r.rank_ic for r in rows_list if r.rank_ic is not None]
    valid_hits = [r.hit_rate for r in rows_list if r.hit_rate is not None]
    total_obs = sum(r.n_tickers for r in rows_list)

    mean_ic = statistics.fmean(valid_ics) if valid_ics else None
    ic_stdev = statistics.stdev(valid_ics) if len(valid_ics) >= 2 else None
    ic_ir = (mean_ic / ic_stdev) if (mean_ic is not None and ic_stdev and ic_stdev > 0) else None
    mean_hit = statistics.fmean(valid_hits) if valid_hits else None

    return CompositeICSummary(
        n_runs=len(valid_ics),
        mean_ic=mean_ic,
        ic_stdev=ic_stdev,
        ic_ir=ic_ir,
        mean_hit_rate=mean_hit,
        total_observations=total_obs,
    )


def _hit_rate(composites: list[float], excesses: list[float]) -> float | None:
    """Fraction of *non-zero* composite calls that match the sign of the excess return.

    Denominator is the count of non-zero composites (i.e. actual
    directional calls), not the full cohort. Zero-composite tickers
    are excluded from both numerator and denominator — they aren't
    bets we're claiming credit or blame for. Returns None when the
    cohort is empty or every composite is 0.
    """
    if not composites:
        return None
    nonzero = sum(1 for c in composites if c != 0.0)
    if nonzero == 0:
        return None
    hits = sum(
        1 for c, e in zip(composites, excesses, strict=True) if c != 0 and (c > 0) == (e > 0)
    )
    return hits / nonzero


def _coerce_run_at(value: object) -> datetime | None:
    """Coerce run_at to a tz-aware datetime. None if unparseable."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            from datetime import UTC

            return value.replace(tzinfo=UTC)
        return value
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return None
        if dt.tzinfo is None:
            from datetime import UTC

            dt = dt.replace(tzinfo=UTC)
        return dt
    return None
