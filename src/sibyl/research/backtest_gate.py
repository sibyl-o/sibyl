"""Statistically-honest backtest promotion gate for equities challengers (ADR-021).

This is the *primary* promotion-to-SHADOW gate. A challenger enters shadow only if
it beats the frozen incumbent (v7) by a margin that survives multiple-testing and
short-history caveats. The complementary live-settled gate (the ADR-021 scoreboard
+ live_confirmation, bound ``mandatory`` in #19) remains the shadow->PRODUCTION gate.

Why this module exists — three findings from the adversarial design review that the
naive "add a permutation test + FDR" would have gotten wrong:

1.  **The comparison is Δ-IC, not absolute IC** (leakage cancellation). The equities
    feature pipeline has common-mode look-ahead that a single model's absolute IC
    cannot escape on a historical fold: ``build_shared_context`` fits the regime
    provider over full history and reads an as-of-today ETF aggregate, and the
    universe is survivorship-selected. BUT the challenger and the frozen incumbent
    are scored with the SAME shared context on the SAME fold cross-section, so that
    leak is common-mode and **cancels in the per-fold difference** ``challenger_ic -
    incumbent_ic``. The gate therefore rules on the Δ-IC series; absolute-IC-derived
    numbers (PBO/DSR) are informational only.

2.  **The significance test is an effective-sample lower bound on the Δ-IC series, NOT
    a permutation of shuffled scores.** A permutation null of the form
    ``rank_corr(perm(challenger_scores), target) - incumbent_ic`` algebraically
    cancels ``incumbent_ic`` and so tests "challenger IC != 0", not "challenger beats
    incumbent" — the decisive comparison would be left unguarded. A one-sided lower
    bound on the mean Δ-IC (``SE = std / sqrt(n_eff)``) tests exactly the promoted
    hypothesis (``mean Δ-IC > margin``); the effective-sample SE carries the
    overlapping folds' dependence (see 3).

3.  **Folds must overlap (short history) and are NOT independent.** With ~6y of
    equities data only ~2 non-overlapping 252d folds fit; a usable gate steps back by
    ``step_days`` < horizon, so adjacent folds share ~1 - step/horizon of their label
    window AND much of their training window. ``effective_n_folds`` reports the honest
    independent-observation count and the standard error divides by its square root, so
    nobody reads ``n_folds`` as independent evidence.

Pure statistics — no I/O, no training. ``evaluate_fold`` (the slow, train-per-fold
orchestration that produces the Δ-IC series) lives in the caller; this module scores
the resulting series. Deterministic (closed-form), no scipy.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass

import numpy as np
import pandas as pd

# The incumbent-beating margin a challenger's mean Δ-IC lower bound must clear to be
# promotable to shadow. Mirrors the point-gate AUTO_PROMOTE_IC_DELTA_REQUIRED (0.02).
DEFAULT_IC_DELTA_MARGIN = 0.02
# Minimum valid folds before the gate will rule at all (fail-closed below it).
DEFAULT_MIN_FOLDS = 4
# One-sided lower-bound confidence for the Δ-IC CI.
DEFAULT_CONFIDENCE = 0.95
# Benjamini-Hochberg campaign FDR level.
DEFAULT_FDR_Q = 0.10

# One-sided normal quantiles (probit) for the common gate confidences. The
# effective-sample SE — not the multiplier — carries the overlap correction, so a
# small lookup avoids a scipy dependency; an unlisted confidence falls back to 95%.
_Z_ONE_SIDED = {0.90: 1.2816, 0.95: 1.6449, 0.975: 1.9600, 0.99: 2.3263}


def _z_one_sided(confidence: float) -> float:
    return _Z_ONE_SIDED.get(round(confidence, 3), 1.6449)


def select_overlapping_folds(
    *,
    as_of_end: str,
    n_folds: int,
    horizon_days: int = 252,
    step_days: int = 63,
) -> list[str]:
    """Fold scoring dates, most-recent first, stepping back by ``step_days``.

    The latest fold anchors at ``as_of_end - (horizon_days + 7)`` so its forward
    return is realized (matching the tournament's ``score_as_of`` convention). Each
    earlier fold steps back ``step_days``. With ``step_days < horizon_days`` the folds
    OVERLAP (necessary given short equities history) — their dependence is handled by
    the block bootstrap + ``effective_n_folds``, never by pretending they are
    independent. Returns ISO date strings.
    """
    if n_folds < 1:
        return []
    anchor = pd.Timestamp(as_of_end) - pd.Timedelta(days=horizon_days + 7)
    return [(anchor - pd.Timedelta(days=step_days * i)).date().isoformat() for i in range(n_folds)]


def effective_n_folds(n_folds: int, *, step_days: int, horizon_days: int = 252) -> float:
    """Honest independent-observation count for overlapping folds.

    Adjacent folds share ~``1 - step/horizon`` of their label window, so ``n_folds``
    overstates the evidence. The label windows tile ``n_folds`` steps of ``step_days``;
    the number of NON-overlapping horizon-length windows that span is
    ``1 + (n_folds-1)*step/horizon``. Floored at 1. Used to de-inflate DSR / any
    "how many independent bets" reading — NEVER as the bootstrap sample count.
    """
    if n_folds <= 1:
        return float(max(n_folds, 0))
    frac = min(1.0, max(0.0, step_days / float(horizon_days)))
    return max(1.0, 1.0 + (n_folds - 1) * frac)


@dataclass(frozen=True)
class DeltaICVerdict:
    """One challenger's block-bootstrap Δ-IC verdict (before campaign FDR)."""

    n_folds: int
    n_effective_folds: float
    mean_delta_ic: float | None
    ci_low: float | None  # one-sided lower bound at DEFAULT_CONFIDENCE
    ci_high: float | None
    margin: float
    # One-sided bootstrap p-value for H0: mean Δ-IC <= margin (fraction of block-
    # bootstrap means at/below the margin). Feeds the family-level BH-FDR.
    p_value: float | None
    point_pass: bool  # ci_low > margin AND enough folds (pre-FDR)
    reason: str


def evaluate_delta_ic(
    delta_ics: list[float | None],
    *,
    step_days: int,
    horizon_days: int = 252,
    margin: float = DEFAULT_IC_DELTA_MARGIN,
    min_folds: int = DEFAULT_MIN_FOLDS,
    confidence: float = DEFAULT_CONFIDENCE,
) -> DeltaICVerdict:
    """Effective-sample lower bound on the per-fold Δ-IC (challenger − incumbent) series.

    The one-sided lower confidence bound on the MEAN Δ-IC must exceed ``margin`` for a
    point-pass. This is the C1-correct significance test: it tests the promoted
    hypothesis (challenger beats the incumbent by ``margin``), NOT "IC != 0". The
    standard error divides the per-fold dispersion by sqrt(``n_effective``) so the
    overlapping folds' positive autocorrelation cannot fake a tight CI (treating
    ``n_folds`` as independent would promote noise). Deterministic; fail-closed on too
    few valid folds.
    """
    vals = [float(d) for d in delta_ics if d is not None and not math.isnan(float(d))]
    n = len(vals)
    n_eff = effective_n_folds(n, step_days=step_days, horizon_days=horizon_days)
    if n < min_folds:
        return DeltaICVerdict(
            n_folds=n,
            n_effective_folds=n_eff,
            mean_delta_ic=(sum(vals) / n if n else None),
            ci_low=None,
            ci_high=None,
            margin=margin,
            p_value=None,
            point_pass=False,
            reason=f"insufficient_folds ({n} < {min_folds})",
        )
    arr = np.asarray(vals, dtype=float)
    observed_mean = float(arr.mean())
    sd = float(arr.std(ddof=1)) if n > 1 else 0.0
    # Effective-sample SE: overlapping folds are POSITIVELY autocorrelated (adjacent
    # folds share training + label data), so the honest SE divides the dispersion by
    # sqrt(n_effective), NOT sqrt(n_folds). (For a rare anti-correlated series n_eff
    # under-counts → the CI is conservatively WIDE, which a gate should prefer.)
    se = sd / math.sqrt(n_eff) if (n_eff > 0 and sd > 0) else 0.0
    z = _z_one_sided(confidence)
    ci_low = observed_mean - z * se
    ci_high = observed_mean + z * se
    if se > 0:
        # one-sided p-value for H0: mean Δ-IC <= margin (normal approx on the mean)
        p_value = 0.5 * math.erfc((observed_mean - margin) / (se * math.sqrt(2.0)))
    else:
        p_value = 0.0 if observed_mean > margin else 1.0
    point_pass = ci_low > margin
    reason = (
        f"pass: Δ-IC lower bound {ci_low:.4f} > margin {margin:.3f} over {n} folds "
        f"(n_eff={n_eff:.1f})"
        if point_pass
        else f"hold: Δ-IC lower bound {ci_low:.4f} <= margin {margin:.3f}"
    )
    return DeltaICVerdict(
        n_folds=n,
        n_effective_folds=n_eff,
        mean_delta_ic=observed_mean,
        ci_low=ci_low,
        ci_high=ci_high,
        margin=margin,
        p_value=p_value,
        point_pass=point_pass,
        reason=reason,
    )


#: Fail-fast FLOOR margin for the crypto offline directional-Brier gate.
#: This gate proves "beats climatology by a real amount" cheaply; it is NOT the
#: final arbiter (the live stage-2 RPS paired gate is). 0.01 Brier is a small but
#: meaningful edge on ~0.15-0.25-scale directional Brier — rejects "same as
#: climatology" while not starving a thin-but-real challenger. Tunable.
DEFAULT_BRIER_DELTA_MARGIN: float = 0.01

# One-sided 95% Student-t critical values by degrees of freedom (df = n-1);
# asymptotes to the one-sided normal z (1.645) for large df. The crypto offline
# gate runs on small fold counts (n≈4-8) where the normal quantile used by
# ``evaluate_delta_ic`` is anti-conservative — it would admit a lucky
# zero-skill challenger. Table from standard one-sided t distribution.
_T_ONE_SIDED_95: dict[int, float] = {
    1: 6.314,
    2: 2.920,
    3: 2.353,
    4: 2.132,
    5: 2.015,
    6: 1.943,
    7: 1.895,
    8: 1.860,
    9: 1.833,
    10: 1.812,
    15: 1.753,
    20: 1.725,
    30: 1.697,
}


def _t_one_sided_95(df: int) -> float:
    if df < 1:
        # Degenerate (n<=1): callers guard n>=min_folds>=2 on the real path; return
        # the most conservative tabulated t so any leak fails toward BLOCK, never a crash.
        return _T_ONE_SIDED_95[1]
    if df in _T_ONE_SIDED_95:
        return _T_ONE_SIDED_95[df]
    if df >= 30:
        return 1.645  # normal asymptote
    # Use the t at the largest tabulated df <= this df. Since t DECREASES in df, a
    # lower df yields a larger (more conservative) t — errs toward BLOCK, never admit.
    lower_key = max(k for k in _T_ONE_SIDED_95 if k <= df)
    return _T_ONE_SIDED_95[lower_key]


def evaluate_delta_brier(
    delta_briers: list[float | None],
    *,
    min_folds: int = DEFAULT_MIN_FOLDS,
    margin: float = DEFAULT_BRIER_DELTA_MARGIN,
    confidence: float = DEFAULT_CONFIDENCE,  # kept for signature-compat; t-table is 95% one-sided
) -> DeltaICVerdict:
    """Per-fold directional-Brier-skill verdict (delta = naive - challenger).

    Uses its OWN one-sided Student-t lower bound (df = n-1) rather than
    delegating to ``evaluate_delta_ic``'s normal-quantile CI: at the small fold
    counts this gate runs on (n≈4-8) the normal bound is anti-conservative and
    would admit lucky zero-skill challengers. Folds here are NON-OVERLAPPING
    chronological chunks (unlike the equities Δ-IC series), so there is no
    overlap/autocorrelation correction to apply — n_effective_folds == n.
    PASS iff the t-based ``ci_low > margin``. Non-finite/None deltas are
    dropped (callers should pre-reject non-finite data — see the crypto
    offline gate's own finiteness guard), then ``min_folds`` is enforced on
    the surviving count.
    """
    vals = [float(d) for d in delta_briers if d is not None and math.isfinite(float(d))]
    n = len(vals)
    if n < min_folds:
        return DeltaICVerdict(
            n_folds=n,
            n_effective_folds=float(n),
            mean_delta_ic=None,
            ci_low=None,
            ci_high=None,
            margin=margin,
            p_value=None,
            point_pass=False,
            reason=f"insufficient_folds:{n}<{min_folds}",
        )
    mean = statistics.fmean(vals)
    sd = statistics.stdev(vals) if n > 1 else float("inf")
    se = sd / math.sqrt(n)
    t_crit = _t_one_sided_95(n - 1)
    ci_low = mean - t_crit * se
    ci_high = mean + t_crit * se
    point_pass = ci_low > margin
    reason = "pass" if point_pass else f"ci_low={ci_low:.4f}<=margin={margin}"
    return DeltaICVerdict(
        n_folds=n,
        n_effective_folds=float(n),
        mean_delta_ic=mean,
        ci_low=ci_low,
        ci_high=ci_high,
        margin=margin,
        p_value=None,
        point_pass=point_pass,
        reason=reason,
    )


def benjamini_hochberg(
    pvalues: dict[str, float], *, q: float = DEFAULT_FDR_Q
) -> tuple[set[str], dict[str, float]]:
    """Standard Benjamini-Hochberg step-up FDR control.

    Returns (names declared significant at level ``q``, per-name BH q-values). Applied
    across the CANDIDATE FAMILY (all challengers evaluated in a cycle / campaign) so
    that scanning 256 under-used features doesn't promote a lucky one. NOTE: BH here
    bounds the per-application FDR; the CAMPAIGN-wide budget across weekly cycles is
    enforced by pre-registration (promotion_trial_registry) — see the module caller.
    """
    if not pvalues:
        return set(), {}
    items = sorted(pvalues.items(), key=lambda kv: kv[1])
    m = len(items)
    qvals: dict[str, float] = {}
    running_min = 1.0
    # step-up: compute BH-adjusted q-values right-to-left (monotone)
    for rank in range(m, 0, -1):
        name, p = items[rank - 1]
        adj = min(1.0, p * m / rank)
        running_min = min(running_min, adj)
        qvals[name] = running_min
    significant = {name for name, qv in qvals.items() if qv <= q}
    return significant, qvals
