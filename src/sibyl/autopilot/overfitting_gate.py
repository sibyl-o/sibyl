"""Overfitting-aware gating: DSR for the candidate-promotion path.

Existing ``promotion_gate.decide()`` checks IC / Sharpe / hit-rate
against production. That catches *underperformance* but not
*selection bias* — a candidate that wins on average can still be the
lucky-of-N from a hyperparameter sweep. The Deflated Sharpe Ratio
(Bailey & López de Prado 2014) corrects for that by deflating the
observed Sharpe by the expected max-of-N standard normal.

NOTE on PBO: the canonical Probability of Backtest Overfitting (López
de Prado 2014) requires a strategy×fold matrix — multiple competing
strategies evaluated across the same partitioning. With a *single*
candidate vs production (``n_trials <= 1``) the canonical PBO doesn't
apply, so PBO is reported as *informational only*. Once selection is
actually happening (``n_trials > 1`` — a sweep or tournament) PBO is
promoted to a hard gate alongside DSR: a candidate carrying a real
CPCV ``pbo`` >= the threshold is rejected. The scalar
``probability_backtest_overfitting`` helper estimates a proxy PBO from
fold Sharpes when no direct ``pbo`` is supplied.

FAIL-CLOSED (ADR-021 Phase 0): when the caller asserts that the
walk-forward *should* have emitted DSR inputs (``require_dsr_inputs``),
missing or degenerate inputs (no ``sharpe`` / ``n_observations`` /
``n_trials``, or ``n_observations < 2`` / ``n_trials < 1``) **reject
the candidate** instead of auto-passing. The autopilot equities path
previously rubber-stamped every candidate because these inputs were
never emitted — false rigor. The gate now refuses to certify a
Sharpe it cannot deflate.

FAIL-CLOSED on a VACUOUS PBO (2026-08-01 data-layer audit, "silent-empty"):
``CPCVSplitter.probability_of_backtest_overfit`` used to return ``0.0`` —
the single most favourable value — when *zero* folds were scorable, so a
total absence of evidence arrived here as a perfect overfit certificate.
The splitter now reports ``None``, but artifacts carrying the old ``0.0``
are already on disk, so this gate does not trust the number alone: in the
hard-gating regime (``n_trials > 1``) a ``pbo`` is only honoured when the
companion witness ``pbo_n_splits`` shows at least :data:`_MIN_PBO_SPLITS`
scored folds. A null ``pbo``, a missing witness, or a witness below the
floor **rejects**. ``pbo = 0.0`` over real folds still passes — "no
evidence" and "good evidence" are deliberately not conflated.

TRAINER VERDICT CONSUMER (2026-08-01, same audit): the equities trainer
runs its OWN fail-closed PBO gate at train time
(``sibyl.domains.equities.trainer.evaluate_pbo_gate``) and records the
verdict as ``pbo_gate_passed`` + ``pbo_gate_reason`` in the artifact.
Nothing read it back — a gate whose verdict has no consumer is not a
gate. :func:`pbo_verdict_reason` is that consumer: a FALSE verdict
rejects in the hard-gating regime, and with ``require_pbo_verdict`` an
ABSENT or unreadable verdict rejects too (absence of evidence is not a
pass). The verdict is checked in ADDITION to the raw ``pbo`` — the
trainer applies its own threshold and may fail a candidate this module's
numbers would wave through.

References:
  * Bailey & López de Prado (2014), "The Deflated Sharpe Ratio"
  * López de Prado (2014), "The Probability of Backtest Overfitting"
    (https://papers.ssrn.com/sol3/papers.cfm?abstract_id=2326253)

This module is intentionally pure-numeric and dependency-free.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

#: Fewest CPCV folds a reported ``pbo`` may rest on. Mirrors
#: ``sibyl.domains.shared.cpcv.MIN_PBO_SPLITS`` and the >= 4 floor this
#: module already imposes on the ``cpcv_fold_sharpes`` proxy. Duplicated
#: rather than imported to keep this module dependency-free.
_MIN_PBO_SPLITS = 4

#: Metric keys carrying the TRAINER-side PBO verdict. Written by
#: ``sibyl.domains.equities.trainer`` (which re-exports the same literals as
#: ``PBO_GATE_PASSED_KEY`` / ``PBO_GATE_REASON_KEY``); the two are bound by
#: ``tests/unit/domains/equities/test_pbo_gate.py::TestVerdictKeyContract`` so
#: a rename on either side reddens instead of silently disarming this gate.
PBO_VERDICT_KEY = "pbo_gate_passed"
PBO_VERDICT_REASON_KEY = "pbo_gate_reason"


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


def _coerce_float(value: object) -> float | None:
    """Best-effort finite-float coercion. ``None`` on failure / non-finite."""
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _coerce_int(value: object) -> int | None:
    """Best-effort int coercion via :func:`_coerce_float`. ``None`` on failure."""
    f = _coerce_float(value)
    return None if f is None else int(f)


def _coerce_verdict(value: object) -> bool | None:
    """Read a boolean verdict that may have survived a lossy round-trip.

    The verdict is written as a JSON ``true``/``false``, but the metrics dict
    reaching this gate may have passed through a float-coercing loader
    (``retrain_loop._read_metrics_json``), which turns ``True``/``False`` into
    ``1.0``/``0.0``. Both spellings must read the same, and — critically —
    ``0.0`` must read as FAIL rather than as "falsy, therefore ignore".

    Returns ``None`` for anything not interpretable as a verdict, which the
    caller treats as "no verdict" (a block under ``require``), never as a pass.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        f = _coerce_float(value)
        if f == 1.0:
            return True
        if f == 0.0:
            return False
        return None
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"true", "1", "yes", "pass", "passed"}:
            return True
        if token in {"false", "0", "no", "fail", "failed"}:
            return False
    return None


def pbo_verdict_reason(cand_metrics: dict[str, object], *, require: bool = False) -> str | None:
    """Why the TRAINER's own PBO verdict blocks this candidate — ``None`` if it does not.

    The equities trainer already runs a fail-closed PBO gate at train time and
    stamps ``pbo_gate_passed`` / ``pbo_gate_reason`` into the artifact. This is
    the read-back:

    * verdict present and FALSE (in any spelling, including a float-coerced
      ``0.0``) → block, quoting the trainer's own reason;
    * verdict present but unreadable → block (an uninterpretable verdict is
      not a verdict);
    * verdict ABSENT → block **only when** ``require`` — the fail-closed
      stance for domains whose training path is asked to produce one. Without
      ``require`` an absent verdict is a no-op, so domains that never write
      one (crypto) are completely unaffected.

    Pure and dependency-free; the caller decides what to do with the string.
    """
    if PBO_VERDICT_KEY not in cand_metrics:
        if require:
            return (
                f"{PBO_VERDICT_KEY} absent from the candidate's metrics — the "
                "trainer-side PBO gate left no verdict to check, and an "
                "unrecorded gate is not a passed gate"
            )
        return None

    verdict = _coerce_verdict(cand_metrics.get(PBO_VERDICT_KEY))
    if verdict is None:
        return (
            f"{PBO_VERDICT_KEY} not interpretable as a verdict "
            f"({cand_metrics.get(PBO_VERDICT_KEY)!r})"
        )
    if verdict:
        return None

    trainer_reason = cand_metrics.get(PBO_VERDICT_REASON_KEY)
    detail = f": {trainer_reason}" if isinstance(trainer_reason, str) and trainer_reason else ""
    return f"trainer PBO gate reported {PBO_VERDICT_KEY}=False{detail}"


def _vacuous_pbo_reason(cand_metrics: dict[str, object]) -> str | None:
    """Why a supplied ``pbo`` rests on no evidence — ``None`` if it does not.

    Three shapes mean "no evidence", all of which used to read as a pass:

    * ``pbo`` present but null — the splitter's explicit insufficient-data
      signal (fewer than :data:`_MIN_PBO_SPLITS` scorable folds).
    * ``pbo_n_splits`` present and below the floor — including the ``0``
      of a run whose folds were all emptied by the purge. This also covers
      metrics loaders that drop a null ``pbo`` during float coercion and
      would otherwise leave no trace of the failed run.
    * ``pbo`` present numerically with no ``pbo_n_splits`` witness — the
      pre-fix artifact shape, in which a vacuous ``0.0`` is
      indistinguishable from a measured one.

    Note the asymmetry: the ``cpcv_fold_sharpes`` proxy is NOT covered,
    because :func:`probability_backtest_overfitting` already refuses to
    return a value below its own 4-fold floor.
    """
    has_pbo_key = "pbo" in cand_metrics
    n_splits_raw = cand_metrics.get("pbo_n_splits")
    n_splits = _coerce_int(n_splits_raw)

    if has_pbo_key and cand_metrics.get("pbo") is None:
        return "pbo reported as null (CPCV produced no scorable folds)"
    if n_splits_raw is not None:
        if n_splits is None:
            return f"pbo_n_splits not numeric ({n_splits_raw!r})"
        if n_splits < _MIN_PBO_SPLITS:
            return (
                f"pbo rests on {n_splits} scorable CPCV fold(s), "
                f"below the {_MIN_PBO_SPLITS} required"
            )
    elif has_pbo_key:
        return f"pbo supplied without a pbo_n_splits witness (need >= {_MIN_PBO_SPLITS})"
    return None


def check_overfitting(
    *,
    cand_metrics: dict[str, object],
    dsr_threshold: float = 0.5,
    pbo_threshold: float = 0.5,
    require_dsr_inputs: bool = False,
    require_pbo_verdict: bool = False,
) -> OverfittingDecision:
    """Apply the overfitting (DSR + PBO) gate to a candidate's metrics.

    Looks for these keys in ``cand_metrics``:
      * ``sharpe`` + ``n_observations`` + ``n_trials``: the inputs to
        DSR. If all present (and ``n_observations`` >= 2, ``n_trials``
        >= 1), DSR is computed and gated at ``dsr_threshold`` (must be
        >= threshold).
      * ``pbo``: a directly-supplied Probability of Backtest Overfitting
        (e.g. the real CPCV value the equities trainer writes to
        ``metrics.json``). Preferred over the ``cpcv_fold_sharpes``
        proxy when present.
      * ``pbo_n_splits``: how many CPCV folds that ``pbo`` was computed
        from — its evidence witness (see :func:`_vacuous_pbo_reason`).
      * ``cpcv_fold_sharpes``: a list of >= 4 fold Sharpes from which a
        proxy PBO is estimated when no direct ``pbo`` is supplied.
      * ``pbo_gate_passed`` / ``pbo_gate_reason``: the TRAINER's own
        fail-closed PBO verdict (see :func:`pbo_verdict_reason`). A FALSE
        verdict rejects in the hard-gating regime; with
        ``require_pbo_verdict`` an absent/unreadable verdict rejects too.

    Gating semantics:
      * **DSR** always gates when computable (DSR < ``dsr_threshold`` →
        REJECT).
      * **PBO** is *promoted to a hard gate when* ``n_trials > 1`` — the
        multiple-testing regime where selection bias is real (PBO >=
        ``pbo_threshold`` → REJECT). With ``n_trials <= 1`` (a single
        head-to-head candidate, no selection matrix) PBO stays
        informational, matching the canonical LdP constraint.
      * A **vacuous PBO** (null, or fewer than :data:`_MIN_PBO_SPLITS`
        folds behind it, or no witness at all) REJECTS in that same hard
        gating regime rather than being read as a low PBO.
      * The **trainer's PBO verdict** rejects independently of the raw
        number: FALSE always blocks in the hard-gating regime, and
        ``require_pbo_verdict=True`` additionally blocks on an absent or
        unreadable verdict *in any regime* (the caller has asserted the
        training path was asked to produce one).

    Fail-closed (``require_dsr_inputs=True``): if the DSR inputs are
    missing, non-numeric, or degenerate (``n_observations < 2`` /
    ``n_trials < 1`` / zero), DSR cannot be computed and the candidate is
    **REJECTED** rather than waved through. This is the rigor the audit
    requires: a Sharpe-based promotion that can't be validated against
    selection bias must not pass. When ``require_dsr_inputs=False``
    (default) missing inputs skip the DSR sub-gate (backwards compatible
    — preserves the old auto-pass for callers/domains that don't emit a
    Sharpe).
    """
    pbo: float | None = None
    dsr: float | None = None
    reasons: list[str] = []

    n_trials = _coerce_int(cand_metrics.get("n_trials"))

    # PBO: prefer the directly-supplied (real CPCV) value, else the proxy.
    # ``vacuous`` records WHY a supplied pbo carries no evidence — the
    # value may still be reported (informationally) but must never gate.
    vacuous: str | None = _vacuous_pbo_reason(cand_metrics)
    pbo_direct = cand_metrics.get("pbo")
    if pbo_direct is not None:
        pbo = _coerce_float(pbo_direct)
        if pbo is None:
            reasons.append("pbo not numeric; ignored")
    if pbo is None and vacuous is None:
        fold_sharpes_raw = cand_metrics.get("cpcv_fold_sharpes")
        if isinstance(fold_sharpes_raw, list) and len(fold_sharpes_raw) >= 4:
            try:
                fold_sharpes = [float(x) for x in fold_sharpes_raw]
                # The proxy enforces its own >= 4-fold floor, so a value
                # it returns is self-witnessing.
                pbo = probability_backtest_overfitting(fold_sharpes)
            except (TypeError, ValueError):
                reasons.append("cpcv_fold_sharpes contained non-numeric values; PBO skipped")

    # DSR inputs.
    sharpe = _coerce_float(cand_metrics.get("sharpe"))
    n_obs = _coerce_int(cand_metrics.get("n_observations"))
    if sharpe is not None and n_obs is not None and n_trials is not None:
        dsr = deflated_sharpe_ratio(
            sample_sharpe=sharpe,
            n_observations=n_obs,
            n_trials=n_trials,
        )

    # Fail-closed: required DSR evidence absent or degenerate.
    if require_dsr_inputs and dsr is None:
        reasons.append(
            "REJECT (fail-closed): DSR inputs missing or degenerate "
            f"(sharpe={cand_metrics.get('sharpe')!r}, "
            f"n_observations={cand_metrics.get('n_observations')!r}, "
            f"n_trials={cand_metrics.get('n_trials')!r}) — "
            "cannot validate Sharpe against selection bias"
        )
        return OverfittingDecision(pass_=False, pbo=pbo, dsr=None, reason="; ".join(reasons))

    # DSR gate.
    dsr_pass = dsr is None or dsr >= dsr_threshold
    if not dsr_pass:
        reasons.append(f"REJECT: DSR {dsr:.3f} < {dsr_threshold} (selection bias)")
    elif dsr is not None:
        reasons.append(f"DSR {dsr:.3f} >= {dsr_threshold} (ok)")

    # PBO gate — only bites in the multiple-testing regime (n_trials > 1).
    pbo_pass = True
    hard_gating = n_trials is not None and n_trials > 1
    if vacuous is not None and hard_gating:
        pbo_pass = False
        reasons.append(
            f"REJECT (fail-closed): {vacuous} — no evidence is not a passing PBO "
            f"(n_trials={n_trials})"
        )
    elif vacuous is not None:
        reasons.append(f"PBO carries no evidence ({vacuous}); informational, not gating")
    elif pbo is not None and hard_gating:
        pbo_pass = pbo < pbo_threshold
        if pbo_pass:
            reasons.append(f"PBO {pbo:.3f} < {pbo_threshold} (ok, n_trials={n_trials})")
        else:
            reasons.append(
                f"REJECT: PBO {pbo:.3f} >= {pbo_threshold} (overfit, n_trials={n_trials})"
            )
    elif pbo is not None:
        reasons.append(f"PBO {pbo:.3f} (informational, not gating)")

    # Trainer-side PBO verdict — a SEPARATE gate from the raw number above.
    # The trainer applies its own threshold and evidence floor, so its FALSE
    # can reject a candidate whose bare `pbo` reads fine here. Blocks whenever
    # the caller requires a verdict, or (verdict present and false) in the
    # same multiple-testing regime the raw PBO gates in.
    verdict_block = pbo_verdict_reason(cand_metrics, require=require_pbo_verdict)
    verdict_pass = True
    if verdict_block is not None and (require_pbo_verdict or hard_gating):
        verdict_pass = False
        reasons.append(f"REJECT (fail-closed): {verdict_block}")
    elif verdict_block is not None:
        reasons.append(f"trainer PBO verdict adverse ({verdict_block}); informational, not gating")

    if dsr is None and not require_dsr_inputs:
        reasons.append("DSR inputs unavailable; skipped")

    return OverfittingDecision(
        pass_=dsr_pass and pbo_pass and verdict_pass,
        pbo=pbo,
        dsr=dsr,
        reason="; ".join(reasons),
    )
