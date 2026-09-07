"""Continuous-PnL tournament for futures / commodity strategies (WS-FLY, ADR-015).

The 7 existing tournaments score *model prediction quality* — Spearman rank IC
for equities, Brier-skill for the binary domains. Continuous-PnL strategies
(futures TSMOM, commodity/FX, options overlays) have no per-event settlement to
score; they have a daily-PnL stream. This module scores them on the
**Probabilistic Sharpe Ratio (PSR)** — the Deflated Sharpe with the
best-of-``n_trials`` selection-bias penalty (Bailey & López de Prado 2014) —
reusing :func:`sibyl.research.tournament.deflated_sharpe_ratio` so the metric
lands in the same ``ic`` column (∈[0,1], higher-is-better) and the existing
leaderboard / promotion machinery works unchanged. PSR is preferred over a raw
rolling Sharpe precisely because it discounts short-window luck and multiple
testing.

**Hedgers are scored separately** (:func:`score_round_for_hedger`): a hedge's
objective is risk *reduction*, not return, so it is scored on
CVaR-improvement-vs-analytical-baseline — a high absolute return is not the
goal and would mis-rank a good hedge.

Registered for the ``futures`` and ``commodity`` domains in
``tournament_registry``. Auto-promotion stays paper→shadow only (ADR-005);
continuous tournaments are excluded from any global auto-decommission per the
ADR-023 §3-D4 staged demotion policy (operator-gated now →
``SIBYL_KILL_ENFORCE=1`` opt-in after the first operator-confirmed kill + ≥30
published obs → full-auto only via ADR revision).
"""

from __future__ import annotations

import json
import logging
import math
import statistics
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sibyl.execution.csp_executor.expectancy import ExpectancyReport, expectancy_fitness
from sibyl.research.tournament import (
    DSR_TRIALS_CAP,
    MAX_ACTIVE_CHALLENGERS,
    RoundResult,
    Tournament,
    deflated_sharpe_ratio,
)

logger = logging.getLogger(__name__)

# PSR neutral point: 0.5 = "true Sharpe > 0 with 50% probability" (a coin-flip
# edge). A challenger must clear baseline + delta to count as real signal.
DEFAULT_BASELINE_PSR = 0.5
DEFAULT_PROMOTION_PSR_DELTA = 0.05


def per_period_sharpe(returns: Sequence[float]) -> float:
    """Per-period (NOT annualized) Sharpe = mean/std of the return series.

    ``deflated_sharpe_ratio`` expects a per-period Sharpe (its estimator
    variance scales by 1/(n-1) in per-period units), so this is what feeds it.
    Returns 0.0 for a degenerate (constant or <2-point) series.
    """
    if len(returns) < 2:
        return 0.0
    std = statistics.stdev(returns)
    if std <= 0:
        return 0.0
    return statistics.fmean(returns) / std


def sharpe_moments(returns: Sequence[float]) -> tuple[float, float, float, int] | None:
    """(per-period Sharpe, sample skew, sample kurtosis, n) — None if degenerate.

    Phase-5 W1-B: the single home for the moment math ``probabilistic_sharpe_ratio``
    used to carry inline. The family-deflated PSR and the GLOBAL-counter DSR must
    feed ``deflated_sharpe_ratio`` the SAME sharpe/skew/kurtosis so the two columns
    differ ONLY in n_trials. Kurtosis is the raw 4th moment of the z-scores
    (Gaussian ≈ 3 — the convention deflated_sharpe_ratio's ``(kurtosis-1)/4``
    variance term expects). Degenerate series (n < 2 or zero variance) → None.

    Stdev conventions (deliberate, preserved bit-for-bit from the original
    inline math): ``pstdev`` (population) normalizes the z-scores for
    skew/kurtosis ONLY; the Sharpe itself comes from ``per_period_sharpe``,
    which uses the SAMPLE stdev. Do not "fix" one to match the other.
    """
    n = len(returns)
    if n < 2:
        return None
    mean = statistics.fmean(returns)
    pstd = statistics.pstdev(returns)
    if pstd <= 0:
        return None
    z = [(r - mean) / pstd for r in returns]
    skew = sum(v**3 for v in z) / n
    kurt = sum(v**4 for v in z) / n
    return per_period_sharpe(returns), skew, kurt, n


def probabilistic_sharpe_ratio(returns: Sequence[float], *, n_trials: int) -> float:
    """PSR ∈[0,1] for a daily-return series, penalized for ``n_trials`` selection.

    Carries the series' sample skew/kurtosis into the estimator variance so a
    fat-tailed strategy is penalized vs a Gaussian one of the same Sharpe.
    ``n_trials`` is the number of active challengers under test (the
    multiple-testing count). Moment math lives in :func:`sharpe_moments`
    (shared with the global DSR).
    """
    m = sharpe_moments(returns)
    if m is None:
        return 0.0
    sharpe, skew, kurt, n = m
    return deflated_sharpe_ratio(sharpe, n, max(n_trials, 1), skew=skew, kurtosis=kurt)


def global_deflated_sharpe(
    returns: Sequence[float] | None = None,
    *,
    returns_path: str | None = None,
    db: Any,
) -> float | None:
    """GLOBAL-counter-deflated DSR for a daily-return series (Phase-5 W1-B).

    n_trials = the append-only PG ``strategy_trials`` count
    (:func:`sibyl.research.strategy_trials.current_n_trials`) — the
    anti-forking-paths deflator over EVERY strategy ever trialled, cross-domain.
    Sits BESIDE (never replaces) the family-deflated PSR: psr answers "beats
    luck within its pre-registered family?", dsr answers "…after ALL our
    trials, ever?". REPORTED, NOT GATING.

    FAIL-SOFT by contract: db is None, a DB error, a zero counter, or a
    degenerate series → None — the PSR point must never be blocked by this
    column. ``returns`` may be passed directly or loaded from ``returns_path``
    (the r_strategies CONTRACT jsonl shape, via ``_load_returns``).
    """
    if db is None:
        return None
    rets = list(returns) if returns is not None else _load_returns(returns_path)
    m = sharpe_moments(rets)
    if m is None:
        return None
    try:
        from sibyl.research.strategy_trials import current_n_trials

        n_trials = current_n_trials(db)
    except Exception:  # noqa: BLE001 — measurement column, never the point's blocker
        logger.warning("global_deflated_sharpe: strategy_trials read failed — dsr=None")
        return None
    if n_trials < 1:
        return None
    sharpe, skew, kurt, n = m
    return deflated_sharpe_ratio(sharpe, n, n_trials, skew=skew, kurtosis=kurt)


def _load_returns(returns_path: str | None) -> list[float]:
    """Load a daily fractional-return series from a json/jsonl file.

    Accepts either a json array of floats, or a jsonl with a ``return`` /
    ``daily_return`` field per line. Missing/unreadable → empty (scorer then
    returns ic=None, a no-signal round — never crashes the flywheel).
    """
    if not returns_path:
        return []
    path = Path(returns_path)
    if not path.exists():
        return []
    try:
        text = path.read_text()
        stripped = text.lstrip()
        if stripped.startswith("["):
            return [float(x) for x in json.loads(text)]
        out: list[float] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            val = row.get("return", row.get("daily_return")) if isinstance(row, dict) else row
            if val is not None:
                out.append(float(val))
        return out
    except (json.JSONDecodeError, OSError, ValueError, TypeError):
        return []


def score_round_for_strategy_pnl(
    *,
    challenger_name: str,
    as_of: str,
    domain: str = "futures",
    returns: Sequence[float] | None = None,
    returns_path: str | None = None,
    n_trials: int = 1,
    cohort_label: str = "",
) -> RoundResult:
    """Score one round of a continuous-PnL strategy → ``RoundResult(ic=PSR)``.

    ``returns`` may be passed directly (in-proc/test) or loaded from
    ``returns_path``. PSR is placed in ``ic`` (higher-is-better) so the
    leaderboard/promotion gate treats it exactly like the binary domains'
    Brier-skill. ``pred_std`` carries the return-series volatility as the
    degeneracy guard (a hollow zero-vol "strategy" is flagged, not promoted).
    """
    rets = list(returns) if returns is not None else _load_returns(returns_path)
    psr = probabilistic_sharpe_ratio(rets, n_trials=n_trials) if len(rets) >= 2 else None
    vol = statistics.pstdev(rets) if len(rets) >= 2 else None
    return RoundResult(
        challenger_name=challenger_name,
        round_at=as_of,
        ic=psr,
        n_observations=len(rets),
        n_tickers=1,  # one strategy = one "ticker" for the continuous case
        cohort_label=cohort_label,
        notes=f"PSR over {len(rets)} daily returns (n_trials={max(n_trials, 1)}, domain={domain})",
        pred_std=vol,
    )


def score_round_for_hedger(
    *,
    challenger_name: str,
    as_of: str,
    baseline_cvar_cents: int,
    hedged_cvar_cents: int,
    cohort_label: str = "",
) -> RoundResult:
    """Hedger round → ``RoundResult`` scored on CVaR reduction vs the analytical
    baseline (NOT return).

    ``ic`` = fraction of tail risk removed = ``(baseline_cvar - hedged_cvar) /
    |baseline_cvar|`` ∈ (-inf, 1]; positive means the hedge reduced CVaR. A
    hedge that *increases* tail risk scores negative and is correctly demoted.
    Kept distinct from :func:`score_round_for_strategy_pnl` because ranking a
    hedge on absolute return mis-orders a good (cost-bearing) protector.
    """
    base = abs(baseline_cvar_cents)
    ic = (baseline_cvar_cents - hedged_cvar_cents) / base if base > 0 else None
    return RoundResult(
        challenger_name=challenger_name,
        round_at=as_of,
        ic=ic,
        n_observations=2,
        n_tickers=1,
        cohort_label=cohort_label,
        notes=(
            f"CVaR-reduction vs analytical baseline: {baseline_cvar_cents}c → {hedged_cvar_cents}c"
        ),
    )


def score_round_for_option_expectancy(
    *,
    challenger_name: str,
    as_of: str,
    report: ExpectancyReport,
    n_trials: int = 1,
    domain: str = "options",
    cohort_label: str = "",
) -> RoundResult:
    """Score one round of an EVENT-DRIVEN option strategy (CSP / iron condor /
    earnings straddle) by **per-trade realized expectancy**, NOT daily Sharpe.

    Lumpy, negative-skew premium P&L breaks the iid/normal assumptions PSR rests
    on (it looks great until a gap-down). So ``ic`` carries
    ``expectancy_fitness`` ∈ [0,1] (0.5 = breakeven profit-factor), keeping the
    leaderboard/promotion gate identical to the PSR and Brier-skill domains. The
    TAIL (CVaR₅ magnitude) rides in ``pred_std`` as the degeneracy guard — a
    high-profit-factor book with a catastrophic single-trade tail must be
    vetoable independently, not averaged into one rosy number. ``ic`` is ``None``
    below the min-trades floor (the estimate is noise — never promote on it).
    """
    fitness = expectancy_fitness(report, n_trials=n_trials)
    return RoundResult(
        challenger_name=challenger_name,
        round_at=as_of,
        ic=fitness,
        n_observations=report.n_trades,
        n_tickers=1,
        cohort_label=cohort_label,
        notes=(
            f"per-trade expectancy ({domain}): PF={report.profit_factor:.2f} "
            f"winrate={report.win_rate:.2f} E={report.expectancy_cents:.0f}c "
            f"CVaR5={report.cvar5_cents:.0f}c RoP={report.return_on_premium:.2f} "
            f"(n={report.n_trades}, n_trials={max(n_trials, 1)})"
        ),
        pred_std=abs(report.cvar5_cents),
    )


class StrategyTournament(Tournament):
    """Continuous-PnL tournament — ``ic`` holds the PSR (∈[0,1], higher better).

    Mirrors the binary-domain subclasses (set domain + baseline + deltas;
    inherit the round/leaderboard/promotion machinery). The default baseline
    is the PSR coin-flip point (0.5), so a challenger must demonstrate a
    real, selection-bias-discounted edge to be shadow-eligible.
    """

    # Wave-2 P0 B1 fix: the inherited D2 degeneracy floor (0.05) is tuned for
    # prediction-PROBABILITY std (healthy band 0.18-0.34). Here pred_std carries
    # DAILY RETURN VOL (healthy band ~0.005-0.02), so the inherited floor
    # rejected every real sleeve as a "hollow expert" — the gate was
    # structurally impassable. Keep the degeneracy protection at the right
    # scale: a strategy with under 1% ANNUALIZED vol is flat/degenerate.
    MIN_RETURN_VOL_ANN = 0.01
    AUTO_PROMOTE_MIN_PRED_STD = MIN_RETURN_VOL_ANN / math.sqrt(252)

    def __init__(
        self,
        *,
        domain: str = "futures",
        state_path: Path | str | None = None,
        baseline_psr: float = DEFAULT_BASELINE_PSR,
        promotion_psr_delta: float = DEFAULT_PROMOTION_PSR_DELTA,
        promotion_streak_required: int = 4,
        max_active: int = MAX_ACTIVE_CHALLENGERS,
        model_id_prefix: str = "",
        n_trials_floor: int = 0,
    ) -> None:
        super().__init__(
            domain=domain,
            state_path=state_path,
            baseline_ic=baseline_psr,  # PSR lives in the ic slot (higher-better)
            promotion_ic_delta=promotion_psr_delta,
            promotion_streak_required=promotion_streak_required,
            max_active=max_active,
        )
        self.model_id_prefix = model_id_prefix
        self.n_trials_floor = max(int(n_trials_floor), 0)

    def model_id_for(self, challenger_name: str) -> str:
        return f"{self.model_id_prefix}{challenger_name}"

    def _effective_n_trials(self, concurrent: int) -> int:
        """Wave-2 P0: deflate by the EVER-TRIED count, never just the current
        roster — culling a dud frees compute, not statistical penalty (the
        cull-then-DSR-weakens laundering the panel flagged). Floor comes from
        the append-only PG strategy_trials ledger; 0 (no DB) = base behavior."""
        return max(min(max(concurrent, self.n_trials_floor), DSR_TRIALS_CAP), 1)

    #: DISABLED for sleeve boards (#2006). The base class enforces >=6 days
    #: between counted rounds because its domains stamp a sub-day TIMESTAMP and
    #: run weekly, so a same-morning re-run manufactures streak. Neither holds
    #: here, verified against the live state files:
    #:
    #:   * cadence is DAILY BY DESIGN — sibyl-options-sleeves.timer is
    #:     Mon..Fri 22:15 UTC, and `tournament_state_options.json` carries 293
    #:     rounds over 32 consecutive dates. A 6-day minimum would silently
    #:     collapse a legitimate 5-per-week board to ~1 counted round a week.
    #:   * `round_at` here is a DATE, not a timestamp, so two runs on one day
    #:     already land on ONE `rounds_by_at` key and cannot double-count.
    #:
    #: Whether consecutive DAILY sleeve rounds are independent enough evidence
    #: for a promotion streak is the same question one cadence down, and it is
    #: deliberately left open here rather than answered by a constant.
    #:
    #: An earlier revision claimed a minimum "can never turn a pause into a
    #: reset". PANEL-FOUND as unsupported: with the spacing checked BEFORE the
    #: lead decision it could skip a losing round entirely, which is neither a
    #: pause nor a reset but a laundering. The ordering below fixes that; the
    #: claim is dropped rather than restated.
    MIN_ROUND_SPACING_DAYS: int = 0

    def _consecutive_lead_streak(self, challenger_name: str) -> int:
        """Wave-2 P0 scored-vs-skipped protocol: an UNSCORED week (timeout /
        deploy-storm / missing package) PAUSES the streak instead of resetting
        it — the sleeve wasn't beaten, it wasn't measured. A SCORED non-lead
        round still resets. Base (binary) tournaments keep reset-on-absent:
        their challengers score every settlement round by construction, so
        absence there really is signal.

        Known game surface (panel, accepted for Phase 0): a sleeve author
        could intentionally fail (timeout/non-zero exit) to freeze a streak
        before a bad week; acceptable while promotion routes no capital
        (ADR-021) — revisit with a max-pause cap before the first real
        promotion season."""
        from sibyl.research.tournament import RoundResult

        rounds_by_at: dict[str, dict[str, RoundResult]] = {}
        for raw in self.state.rounds:
            r = RoundResult(**{k: raw[k] for k in raw if k in RoundResult.__dataclass_fields__})
            rounds_by_at.setdefault(r.round_at, {})[r.challenger_name] = r
        streak = 0
        last_counted_at: str | None = None
        for at in sorted(rounds_by_at.keys(), reverse=True):
            cohort = rounds_by_at[at]
            this_r = cohort.get(challenger_name)
            if this_r is None or this_r.ic is None:
                continue  # unscored round for THIS sleeve → pause, not reset
            best_other = max(
                (r.ic for n, r in cohort.items() if n != challenger_name and r.ic is not None),
                default=None,
            )
            # An unresolvable bar ends the streak rather than extending it, and
            # must not raise: a lead is a claim measured AGAINST something, so
            # with no bar there is nothing to have led. This mirrors the base
            # class's guard because this method is a second copy of that logic —
            # and the copy is exactly why a diff-scoped type check could not see
            # it when `_baseline_reference_ic()` widened to `float | None`.
            _bar = self._baseline_reference_ic()
            if _bar is None:
                break
            if this_r.ic > _bar + self.promotion_ic_delta and (
                best_other is None or this_r.ic > best_other
            ):
                # #2006: spacing is checked AFTER the lead decision here for the
                # same reason as the base class — checking it first would skip a
                # too-close round without ever asking whether it LOST, laundering
                # it. (Inert on today's sleeve boards, whose
                # MIN_ROUND_SPACING_DAYS is 0, but the ordering must not be a
                # latent trap if that ever changes.)
                if last_counted_at is not None and not self._rounds_are_spaced(last_counted_at, at):
                    continue
                streak += 1
                last_counted_at = at
            else:
                break
        return streak


class FuturesTournament(StrategyTournament):
    """Futures TSMOM / beta-overlay continuous-PnL tournament."""

    def __init__(self, *, state_path: Path | str | None = None, **kw: object) -> None:
        super().__init__(domain="futures", state_path=state_path, **kw)  # type: ignore[arg-type]


class CommodityTournament(StrategyTournament):
    """Commodity / FX TSMOM continuous-PnL tournament (#776 sleeve)."""

    def __init__(self, *, state_path: Path | str | None = None, **kw: object) -> None:
        super().__init__(domain="commodity", state_path=state_path, **kw)  # type: ignore[arg-type]
