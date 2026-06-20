"""γ-comparison backtest for the Festina conviction allocator.

Replays historical `festina_runs` through `ConvictionAllocator` at several
values of the dark `proportional_sizing_gamma` lever (Lever 3) and compares the
realized forward portfolio return. Produces the evidence to decide a production
γ flip without waiting on calendar-time soak — the soak is replayed against the
runs we already have.

Pipeline:

    festina_runs (windowed)
        → for each run: composites → ConvictionScore set
        → per-ticker T+horizon excess return (computed ONCE per run)
        → for each γ: allocate → realized forward portfolio excess return,
          renormalized over the SAME tickers-with-data set (fair across γ)
        → per-γ aggregate: mean excess return, lift vs γ=0, concentration,
          paired hit-rate vs γ=0

Why the renormalization matters: a run's held set can differ slightly across γ
(γ>0 redistributes budget, which can pull a marginal name above/below the
rounding floor), and forward-return availability is per-ticker. To keep the
γ-to-γ comparison fair we score each γ's portfolio return over the intersection
of "had a forward return" — identical for every γ in a given run — and
renormalize the weights over that set. So a γ that simply shifts mass between
two names-with-data is compared apples-to-apples.

Fail-soft throughout: a missing forward return for a ticker is skipped (never
crashes); a run that errors is skipped (logged) without aborting the backtest.
No new dependency — `ConvictionAllocator` already pulls scipy SLSQP internally,
which is the production sizing path we are replaying.

What γ actually does (and how to read the output)
--------------------------------------------------
The allocator's objective is LINEAR in `w` (plus optional penalties). With a
linear objective + box/sum constraints the γ=0 solution is bang-bang: it pins
the highest-composite names to `max_position` (when there's slack) or
equal-weights every held name at the cap (when the candidate count makes gross
unreachable). γ>0 adds the convex `γ·‖w − w_target‖²` anchor toward a
cap-clipped `w_target ∝ composite`, which SPREADS the book — more names held,
lower HHI, conviction-tilted interior weights instead of an at-cap vertex.

Empirically (and provably, for a monotone-in-composite forward-return world),
that spread does NOT raise realized return: γ=0's bang-bang already concentrates
capital in the top-conviction names, which is the return-maximizing allocation
when conviction and return are monotone. γ>0's value is robustness — a more
diversified book, less sensitive to a single top name disappointing, and less
exposed to the arbitrary vertex SLSQP picks among tied at-cap names. So the
honest reading of this backtest:

- `lift_vs_zero > 0` AND `hit_rate_vs_zero > 0.5` ⇒ γ>0 beat equal-weight on the
  *realized* book over THIS run history → a FLIP candidate worth a paper soak.
- otherwise ⇒ keep γ=0; the conviction-proportional spread cost return here.

The backtest is deliberately agnostic: it reports whichever the run history
favors rather than assuming γ>0 helps.
"""

from __future__ import annotations

import logging
import statistics
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from sibyl.trading.festina import ConvictionScore
from sibyl.trading.festina.allocator import AllocatorConfig, ConvictionAllocator
from sibyl.trading.festina.forward_returns import excess_forward_return

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class GammaResult:
    """Aggregate metrics for one γ across all scored runs.

    Attributes:
        gamma: The `proportional_sizing_gamma` value this row summarizes.
        n_runs: Runs that contributed (≥2 tickers with forward returns).
        mean_excess_return: Mean realized forward portfolio excess return,
            averaged over the contributing runs. The headline metric.
        lift_vs_zero: `mean_excess_return[γ] − mean_excess_return[0.0]`. 0.0 for
            the γ=0 row itself.
        mean_weight_std: Mean (over runs) of the population stdev of the nonzero
            target weights. A proxy for how far the book is from
            equal-weight-at-cap — γ=0 bang-bang collapses this toward 0.
        mean_hhi: Mean (over runs) of the Herfindahl index Σ wᵢ² of the weights
            (concentration; higher = more concentrated).
        mean_n_held: Mean (over runs) of the count of names held (w > 1e-9).
        hit_rate_vs_zero: Fraction of runs where this γ's portfolio excess
            return strictly beat γ=0's (paired per-run). None for the γ=0 row.
    """

    gamma: float
    n_runs: int
    mean_excess_return: float | None
    lift_vs_zero: float | None
    mean_weight_std: float | None
    mean_hhi: float | None
    mean_n_held: float | None
    hit_rate_vs_zero: float | None


@dataclass(frozen=True)
class GammaBacktestSummary:
    """Full γ-sweep result.

    Attributes:
        results: One GammaResult per γ, in the order `gammas` was supplied.
        gammas: The γ grid that was swept.
        window: `(start, end)` of the run window, or None if not supplied
            (the caller may pass the actual windowed bounds for the report).
    """

    results: list[GammaResult]
    gammas: list[float]
    window: tuple[datetime, datetime] | None = None


class _PriceStore(Protocol):
    def load_prices(self, ticker: str) -> Any: ...


def _coerce_run_at(value: object) -> datetime | None:
    """Coerce a run's run_at to a tz-aware datetime. None if unparseable.

    Mirrors `festina_ic_backtest._coerce_run_at` so the two backtests agree on
    timestamp handling (naive → UTC, ISO strings accepted).
    """
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return None
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return None


def _scores_from_run(run: dict[str, Any]) -> dict[str, ConvictionScore]:
    """Build the ConvictionScore set for a run from its stored composites.

    `composite` is the only driving field for the allocator; every other
    ConvictionScore field is filled with a neutral default (the allocator's
    uncertainty shrink is off unless λ>0, and these backtests don't set λ).
    Tickers with a missing/non-numeric composite are skipped.
    """
    scores: dict[str, ConvictionScore] = {}
    now = _coerce_run_at(run.get("run_at")) or datetime.now(UTC)
    for ticker, payload in (run.get("scores") or {}).items():
        if not isinstance(payload, dict):
            continue
        composite = payload.get("composite")
        if composite is None:
            continue
        try:
            composite_f = float(composite)
        except (TypeError, ValueError):
            continue
        scores[ticker] = ConvictionScore(
            ticker=ticker,
            composite=composite_f,
            by_source={},
            acceleration=0.0,
            missing_sources=(),
            n_sources=0,
            timestamp=now,
        )
    return scores


def _forward_returns_for_run(
    run_at: datetime,
    scores: dict[str, ConvictionScore],
    store: _PriceStore,
    *,
    benchmark: str,
    horizon_days: int,
    max_slippage_days: int,
) -> dict[str, float]:
    """Compute the T+horizon excess forward return for each scored ticker, ONCE.

    Fail-soft per ticker: a missing forward return (None) or any per-ticker
    exception is skipped, never propagated.
    """
    fwd: dict[str, float] = {}
    for ticker in scores:
        try:
            excess = excess_forward_return(
                store,
                ticker,
                benchmark,
                run_at,
                horizon_days,
                max_slippage_days=max_slippage_days,
            )
        except Exception as exc:  # noqa: BLE001 — fail-soft per ticker
            logger.debug("forward_return skipped for %s: %s", ticker, exc)
            continue
        if excess is None:
            continue
        fwd[ticker] = float(excess)
    return fwd


def _portfolio_excess(weights: dict[str, float], fwd: dict[str, float]) -> float | None:
    """Realized forward portfolio excess return, renormalized over tickers-with-data.

    `port = Σ_{t∈fwd} w[t]·fwd[t]` and `w_avail = Σ_{t∈fwd} w[t]`; returns
    `port / w_avail` so γ's that shift mass between names-with-data are compared
    on the same footing. None when no held name has a forward return.
    """
    port = 0.0
    w_avail = 0.0
    for ticker, ret in fwd.items():
        w = weights.get(ticker, 0.0)
        port += w * ret
        w_avail += w
    if w_avail <= 0.0:
        return None
    return port / w_avail


def _concentration(weights: dict[str, float]) -> tuple[float, float, int]:
    """(weight_std, hhi, n_held) over the nonzero target weights.

    `weight_std` is the population stdev (0.0 for a single name); `hhi` is the
    Herfindahl Σ wᵢ²; `n_held` counts names above the rounding floor.
    """
    nonzero = [w for w in weights.values() if w > 1e-9]
    if not nonzero:
        return 0.0, 0.0, 0
    std = statistics.pstdev(nonzero) if len(nonzero) >= 2 else 0.0
    hhi = sum(w * w for w in nonzero)
    return std, hhi, len(nonzero)


@dataclass
class _PerRunGamma:
    """Per-(run, γ) record accumulated before aggregation."""

    port_excess: float | None
    weight_std: float
    hhi: float
    n_held: int


def gamma_backtest(
    runs: Iterable[dict[str, Any]],
    store: _PriceStore,
    *,
    gammas: list[float],
    base_config: AllocatorConfig,
    benchmark: str = "SPY",
    horizon_days: int = 90,
    max_slippage_days: int = 5,
) -> GammaBacktestSummary:
    """Replay `runs` through the allocator at each γ and compare forward returns.

    For each run: build the ConvictionScore set, compute per-ticker forward
    returns ONCE, then for each γ allocate (via a `replace`-d copy of
    `base_config`) and record the renormalized portfolio excess return plus
    concentration metrics. A run is scored only if ≥2 of its tickers have a
    forward return (cross-sectional comparison needs a cohort).

    Args:
        runs: Iterable of run-dicts (FestinaRunRepository shape: run_id, run_at,
            scores).
        store: Price store with `load_prices(ticker) -> DataFrame`.
        gammas: γ grid to sweep. `base_config`'s own γ is ignored — each γ is
            applied via `dataclasses.replace`. Should include 0.0 for the
            baseline (lift / hit-rate are computed against the γ closest to 0.0).
        base_config: AllocatorConfig carrying the production constraints
            (max_position, max_positions, min_conviction, gross_exposure). Its
            `proportional_sizing_gamma` is overwritten per γ.
        benchmark: Excess-return reference ticker.
        horizon_days: Forward-return horizon. 90d is the production default.
        max_slippage_days: Trading-day snap tolerance per `excess_forward_return`.

    Returns:
        GammaBacktestSummary with one GammaResult per γ (same order as `gammas`).
    """
    # Per-γ accumulators, keyed by the γ value's index in `gammas` (γ values can
    # repeat or be unhashable-equal across float noise — index keeps them distinct).
    per_run: dict[int, list[_PerRunGamma]] = {i: [] for i in range(len(gammas))}
    # Baseline index = the γ closest to 0.0, for lift / paired-hit-rate.
    zero_idx = min(range(len(gammas)), key=lambda i: abs(gammas[i])) if gammas else 0

    for run in runs:
        try:
            run_at = _coerce_run_at(run.get("run_at"))
            if run_at is None:
                logger.debug("run_id=%s run_at not parseable — skipped", run.get("run_id"))
                continue
            scores = _scores_from_run(run)
            if len(scores) < 2:
                continue
            fwd = _forward_returns_for_run(
                run_at,
                scores,
                store,
                benchmark=benchmark,
                horizon_days=horizon_days,
                max_slippage_days=max_slippage_days,
            )
            if len(fwd) < 2:
                continue
            for i, gamma in enumerate(gammas):
                cfg = replace(base_config, proportional_sizing_gamma=gamma)
                result = ConvictionAllocator(cfg).allocate(scores)
                weights = result.weights
                port = _portfolio_excess(weights, fwd)
                std, hhi, n_held = _concentration(weights)
                per_run[i].append(
                    _PerRunGamma(port_excess=port, weight_std=std, hhi=hhi, n_held=n_held)
                )
        except Exception as exc:  # noqa: BLE001 — one bad run must not abort the sweep
            logger.warning("gamma_backtest: run_id=%s skipped (%s)", run.get("run_id"), exc)
            continue

    results = _aggregate(gammas, per_run, zero_idx)
    return GammaBacktestSummary(results=results, gammas=list(gammas), window=None)


def _aggregate(
    gammas: list[float],
    per_run: dict[int, list[_PerRunGamma]],
    zero_idx: int,
) -> list[GammaResult]:
    """Collapse the per-(run, γ) records into one GammaResult per γ.

    `lift_vs_zero` and `hit_rate_vs_zero` are paired against the baseline γ
    (index `zero_idx`): both backtests score the same runs in the same order, so
    record `k` for γ and record `k` for the baseline describe the same run.
    """
    zero_records = per_run.get(zero_idx, [])
    zero_excess = [r.port_excess for r in zero_records if r.port_excess is not None]
    zero_mean = statistics.fmean(zero_excess) if zero_excess else None

    out: list[GammaResult] = []
    for i, gamma in enumerate(gammas):
        records = per_run.get(i, [])
        excesses = [r.port_excess for r in records if r.port_excess is not None]
        mean_excess = statistics.fmean(excesses) if excesses else None
        stds = [r.weight_std for r in records]
        hhis = [r.hhi for r in records]
        n_helds = [r.n_held for r in records]

        if i == zero_idx:
            lift: float | None = 0.0
            hit_rate: float | None = None
        else:
            lift = (
                mean_excess - zero_mean
                if (mean_excess is not None and zero_mean is not None)
                else None
            )
            hit_rate = _paired_hit_rate(records, zero_records)

        out.append(
            GammaResult(
                gamma=gamma,
                n_runs=len(excesses),
                mean_excess_return=mean_excess,
                lift_vs_zero=lift,
                mean_weight_std=statistics.fmean(stds) if stds else None,
                mean_hhi=statistics.fmean(hhis) if hhis else None,
                mean_n_held=statistics.fmean(n_helds) if n_helds else None,
                hit_rate_vs_zero=hit_rate,
            )
        )
    return out


def _paired_hit_rate(
    records: list[_PerRunGamma],
    zero_records: list[_PerRunGamma],
) -> float | None:
    """Fraction of runs where γ's portfolio excess strictly beat the baseline's.

    Paired per-run: record `k` in both lists is the same run. Only runs where
    BOTH have a portfolio excess return count toward the denominator. None when
    no run qualifies.
    """
    wins = 0
    n = 0
    for rec, zero in zip(records, zero_records, strict=True):
        if rec.port_excess is None or zero.port_excess is None:
            continue
        n += 1
        if rec.port_excess > zero.port_excess:
            wins += 1
    if n == 0:
        return None
    return wins / n
