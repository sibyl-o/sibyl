"""Overfitting-aware gating: DSR for the candidate-promotion path.

Existing ``promotion_gate.decide()`` checks IC / Sharpe / hit-rate
against production. That catches *underperformance* but not
*selection bias* — a candidate that wins on average can still be the
lucky-of-N from a hyperparameter sweep. The Deflated Sharpe Ratio
(Bailey & López de Prado 2014) corrects for that by deflating the
observed Sharpe by the expected max-of-N standard normal.

NOTE on PBO: the canonical Probability of Backtest Overfitting (López
de Prado 2014) requires a strategy×fold matrix — multiple competing
strategies evaluated across the same partitioning. Our promotion path
has a single candidate vs production, so the canonical PBO doesn't
apply. A scalar ``probability_backtest_overfitting`` helper is included
for *informational use* (e.g., when running a tournament over multiple
challengers later) but is NOT part of the production gate. This is the
right discipline: don't ship a degraded approximation as if it were the
real statistic.

References:
  * Bailey & López de Prado (2014), "The Deflated Sharpe Ratio"
  * López de Prado (2014), "The Probability of Backtest Overfitting"
    (https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2326253)

This module is intentionally pure-numeric and dependency-free.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class OverfittingDecision:
    """Outcome of the overfitting check."""

    pass_: bool
    pbo: float | None
    dsr: float | None
    reason: str


def probability_backtest_overfitting(fold_sharpes: list[float]) -> float | None:
    """López de Prado (2014) PBO via the combinatorial-symmetric procedure.

    Given a list of N >= 4 Sharpe ratios from CPCV folds (or any
    walk-forward partitioning), PBO estimates the probability that the
    in-sample-best fold underperforms OOS. The classic implementation
    enumerates all ``C(N, N/2)`` IS/OOS splits and counts the fraction
    where the IS-best fold's OOS rank is below median.

    For small N (N <= 16) we enumerate exhaustively; for larger N we
    sample 1000 random splits with a deterministic seed (PBO is a
    statistic, not a hash — sampling at this scale is well within
    standard practice and matches the original paper's recommendation).

    Returns ``None`` if fewer than 4 folds are provided (PBO is
    statistically meaningless below that threshold).
    """
    n = len(fold_sharpes)
    if n < 4:
        return None

    import itertools
    import random

    half = n // 2
    indices = list(range(n))

    def _split_pbo(is_idx: tuple[int, ...], oos_idx: tuple[int, ...]) -> int:
        """Return 1 if IS-best Sharpe ranks below OOS median, else 0.

        Simplified proxy for the canonical LdP statistic — see module
        docstring for the constraint that prevents using the full
        formulation here.
        """
        is_sharpes = [fold_sharpes[i] for i in is_idx]
        oos_sharpes = [fold_sharpes[i] for i in oos_idx]
        is_best_value = max(is_sharpes)
        below = sum(1 for v in oos_sharpes if v < is_best_value)
        rank_pct = below / max(len(oos_sharpes), 1)
        return 1 if rank_pct < 0.5 else 0

    if n <= 16:
        # Exhaustive enumeration of C(N, N/2) splits
        events = 0
        total = 0
        for is_idx in itertools.combinations(indices, half):
            oos_idx = tuple(i for i in indices if i not in is_idx)
            events += _split_pbo(is_idx, oos_idx)
            total += 1
        return events / total if total > 0 else None

    # Sample for larger N — deterministic seed ensures reproducibility.
    rng = random.Random(0xC0FFEE)
    n_samples = 1000
    events = 0
    for _ in range(n_samples):
        is_idx = tuple(rng.sample(indices, half))
        oos_idx = tuple(i for i in indices if i not in is_idx)
        events += _split_pbo(is_idx, oos_idx)
    return events / n_samples


def deflated_sharpe_ratio(
    sample_sharpe: float,
    n_observations: int,
    n_trials: int,
    skew: float = 0.0,
    kurtosis: float = 3.0,
) -> float | None:
    """Bailey & López de Prado (2014) Deflated Sharpe Ratio.

    Returns the probability the true Sharpe > 0 given the observed
    sample Sharpe and the number of trials searched. ``None`` for
    degenerate inputs (n_obs < 2, n_trials < 1).

    Implementation lifted from ``research.tournament.deflated_sharpe_ratio``;
    duplicated here to keep this module a self-contained gate utility.
    """
    if n_observations < 2 or n_trials < 1:
        return None
    if n_trials == 1:
        sr_zero = 0.0
    else:
        ln_n = math.log(n_trials)
        gamma = 0.5772156649  # Euler-Mascheroni
        denom = 2.0 * math.sqrt(2.0 * ln_n) if ln_n > 0 else 1.0
        sr_zero = math.sqrt(2.0 * ln_n) - (gamma + math.log(max(ln_n, 1e-9))) / denom
    var_sr = (1.0 - skew * sample_sharpe + (kurtosis - 1) / 4.0 * sample_sharpe**2) / (
        n_observations - 1
    )
    if var_sr <= 0:
        return 1.0 if sample_sharpe > sr_zero else 0.0
    z = (sample_sharpe - sr_zero) / math.sqrt(var_sr)
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


def check_overfitting(
    *,
    cand_metrics: dict[str, object],
    dsr_threshold: float = 0.5,
) -> OverfittingDecision:
    """Apply the DSR gate to a candidate's metrics.

    Looks for these optional keys in ``cand_metrics``:
      * ``sharpe`` + ``n_observations`` + ``n_trials``: the inputs to
        DSR. If all present, DSR is computed and gated at
        ``dsr_threshold`` (must be >= threshold).

    The ``cpcv_fold_sharpes`` key is also supported for future use —
    if present, PBO is computed and reported as informational data,
    but is NOT used for the pass/fail decision (see module docstring).

    Missing DSR inputs → the gate passes automatically (treated as
    "evidence not available, defer to the canary gate"). The returned
    ``reason`` string lists what was checked and what was skipped.
    """
    pbo: float | None = None
    dsr: float | None = None
    reasons: list[str] = []

    fold_sharpes_raw = cand_metrics.get("cpcv_fold_sharpes")
    if isinstance(fold_sharpes_raw, list) and len(fold_sharpes_raw) >= 4:
        try:
            fold_sharpes = [float(x) for x in fold_sharpes_raw]
            pbo = probability_backtest_overfitting(fold_sharpes)
        except (TypeError, ValueError):
            reasons.append("cpcv_fold_sharpes contained non-numeric values; PBO skipped")

    sharpe_raw = cand_metrics.get("sharpe")
    n_obs_raw = cand_metrics.get("n_observations")
    n_trials_raw = cand_metrics.get("n_trials")
    if sharpe_raw is not None and n_obs_raw is not None and n_trials_raw is not None:
        try:
            dsr = deflated_sharpe_ratio(
                sample_sharpe=float(sharpe_raw),  # type: ignore[arg-type,call-overload]
                n_observations=int(n_obs_raw),  # type: ignore[arg-type,call-overload]
                n_trials=int(n_trials_raw),  # type: ignore[arg-type,call-overload]
            )
        except (TypeError, ValueError):
            reasons.append("DSR inputs not numeric; DSR skipped")

    dsr_pass = dsr is None or dsr >= dsr_threshold

    if not dsr_pass:
        reasons.append(f"REJECT: DSR {dsr:.3f} < {dsr_threshold} (selection bias)")
    elif dsr is not None:
        reasons.append(f"DSR {dsr:.3f} >= {dsr_threshold} (ok)")

    if pbo is not None:
        reasons.append(f"PBO {pbo:.3f} (informational, not gating)")

    if dsr is None:
        reasons.append("DSR inputs unavailable; skipped")

    return OverfittingDecision(
        pass_=dsr_pass,
        pbo=pbo,
        dsr=dsr,
        reason="; ".join(reasons),
    )
