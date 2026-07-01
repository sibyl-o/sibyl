"""Binary-domain backtest promotion gate (ADR-021 flywheel — crypto first).

The equities entry gate (:mod:`sibyl.research.gate_eval`) trains an E0-embargoed
challenger variant per fold and scores its cross-sectional rank-IC. Binary domains
(crypto scalar-brackets, sports moneylines) don't work that way: their challengers'
predictions are ALREADY LOGGED at decision time in ``validator_outcomes.jsonl`` and
scored against the settled outcome. That makes the backtest gate both *simpler* and
*leakage-safe by construction*:

* no fold-training — a challenger is scored on the predictions it actually made, so
  there is no train-through-window to embargo (the equities E0 problem cannot arise);
* the metric is Brier-**skill** ``1 - brier`` (``score_round_for_binary_challenger``),
  which is higher-is-better exactly like rank-IC, so the Δ-vs-incumbent machinery in
  :mod:`sibyl.research.backtest_gate` (effective-sample lower bound over overlapping
  folds + BH-FDR) applies *unchanged* — no sign flip.

So this module is only the fold ORCHESTRATION: for each overlapping window it scores
the challenger AND the frozen incumbent over the same ``validator_outcomes`` window
(each filtered to its OWN ``model_id`` so distinct predictions score distinctly — the
binary analog of the equities clone-guard: a challenger with no distinct logged
predictions scores the same Brier as the incumbent → Δ≈0 → HELD), and hands the Δ
series to ``backtest_gate.evaluate_delta_ic``.

Folds do NOT use the equities forward-realization anchor: binary outcomes in a window
are already settled, so the latest fold is ``as_of_end`` itself, stepping back
``step_days``. Overlapping windows share settled outcomes, so ``effective_n_folds``
(``horizon_days = window_days``) still de-inflates the independent-observation count.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import pandas as pd

from sibyl.research.backtest_gate import (
    DEFAULT_IC_DELTA_MARGIN,
    DEFAULT_MIN_FOLDS,
    DeltaICVerdict,
    evaluate_delta_ic,
)

logger = logging.getLogger(__name__)

DEFAULT_WINDOW_DAYS = 30
DEFAULT_N_FOLDS = 6
DEFAULT_STEP_DAYS = 30  # non-overlapping monthly windows by default (crypto settles daily)


@dataclass(frozen=True)
class BinaryFoldOutcome:
    fold_as_of: str
    challenger_skill: float | None  # 1 - brier (higher better)
    incumbent_skill: float | None
    delta_skill: float | None  # challenger - incumbent (positive = challenger better)
    n_obs: int
    note: str = ""


@dataclass(frozen=True)
class BinaryChallengerGateReport:
    challenger_id: str
    incumbent_id: str
    domain: str
    folds: list[BinaryFoldOutcome]
    verdict: DeltaICVerdict

    @property
    def promote_to_shadow(self) -> bool:
        """Point-pass ONLY (pre-FDR) — the caller applies the family BH-FDR budget."""
        return self.verdict.point_pass

    def to_dict(self) -> dict[str, Any]:
        return {
            "challenger_id": self.challenger_id,
            "incumbent_id": self.incumbent_id,
            "domain": self.domain,
            "n_folds": self.verdict.n_folds,
            "n_effective_folds": self.verdict.n_effective_folds,
            "mean_delta_skill": self.verdict.mean_delta_ic,
            "ci_low": self.verdict.ci_low,
            "p_value": self.verdict.p_value,
            "point_pass": self.verdict.point_pass,
            "reason": self.verdict.reason,
            "folds": [
                {"as_of": f.fold_as_of, "delta_skill": f.delta_skill, "n_obs": f.n_obs}
                for f in self.folds
            ],
        }


def _binary_folds(as_of_end: str, n_folds: int, step_days: int) -> list[str]:
    """Fold window-end dates, most-recent first, stepping back ``step_days``.

    Unlike the equities gate there is NO forward-realization offset: binary outcomes in
    a trailing window are already settled, so the latest fold ends at ``as_of_end``.
    """
    end = pd.Timestamp(as_of_end).normalize()
    return [(end - pd.Timedelta(days=step_days * i)).date().isoformat() for i in range(n_folds)]


def evaluate_binary_fold(
    challenger_id: str,
    incumbent_id: str,
    *,
    fold_as_of: str,
    domain: str = "crypto",
    window_days: int = DEFAULT_WINDOW_DAYS,
    outcomes_path: str = "data/validator_outcomes.jsonl",
    _score_fn: Any = None,
) -> BinaryFoldOutcome:
    """Score challenger vs frozen incumbent Brier-skill over one settled window.

    Each is scored on its OWN ``model_id`` (``model_id_filter``) so distinct predictions
    score distinctly. Fail-closed: any scoring error → ``delta_skill=None`` (fold dropped,
    never scored as the incumbent). ``_score_fn`` is an injectable test seam (default:
    the real ``score_round_for_binary_challenger``).
    """
    if _score_fn is None:
        from sibyl.research.tournament import score_round_for_binary_challenger as _score_fn
    try:
        chal = _score_fn(
            challenger_name=challenger_id,
            as_of=fold_as_of,
            domain=domain,
            window_days=window_days,
            outcomes_path=outcomes_path,
            model_id_filter=challenger_id,
        )
        inc = _score_fn(
            challenger_name=incumbent_id,
            as_of=fold_as_of,
            domain=domain,
            window_days=window_days,
            outcomes_path=outcomes_path,
            model_id_filter=incumbent_id,
        )
    except Exception as exc:  # noqa: BLE001 — a fold that can't be scored is DROPPED
        logger.warning("binary gate fold %s for %s failed: %s", fold_as_of, challenger_id, exc)
        return BinaryFoldOutcome(fold_as_of, None, None, None, 0, note=f"fold_error: {exc}")

    c_skill = chal.ic
    i_skill = inc.ic
    delta = (c_skill - i_skill) if (c_skill is not None and i_skill is not None) else None
    n_obs = min(int(chal.n_observations or 0), int(inc.n_observations or 0))
    return BinaryFoldOutcome(fold_as_of, c_skill, i_skill, delta, n_obs)


def evaluate_binary_challenger_gate(
    challenger_id: str,
    incumbent_id: str,
    *,
    as_of_end: str,
    domain: str = "crypto",
    window_days: int = DEFAULT_WINDOW_DAYS,
    n_folds: int = DEFAULT_N_FOLDS,
    step_days: int = DEFAULT_STEP_DAYS,
    margin: float = DEFAULT_IC_DELTA_MARGIN,
    min_folds: int = DEFAULT_MIN_FOLDS,
    outcomes_path: str = "data/validator_outcomes.jsonl",
    _fold_fn: Any = None,
) -> BinaryChallengerGateReport:
    """Run the challenger over overlapping settled windows → Δ-skill series → verdict.

    The verdict's ``promote_to_shadow`` is the POINT-pass only; the caller applies the
    family BH-FDR + pre-registration budget. ``_fold_fn`` is an injectable test seam.
    """
    fold_fn = _fold_fn or evaluate_binary_fold
    folds = _binary_folds(as_of_end, n_folds, step_days)
    outcomes: list[BinaryFoldOutcome] = [
        fold_fn(
            challenger_id,
            incumbent_id,
            fold_as_of=f,
            domain=domain,
            window_days=window_days,
            outcomes_path=outcomes_path,
        )
        for f in folds
    ]
    verdict = evaluate_delta_ic(
        [o.delta_skill for o in outcomes],
        step_days=step_days,
        horizon_days=window_days,  # overlapping windows share settled outcomes → de-inflate
        margin=margin,
        min_folds=min_folds,
    )
    logger.info(
        "binary gate: %s vs %s (%s) folds=%d valid=%d mean_Δskill=%s ci_low=%s pass=%s",
        challenger_id,
        incumbent_id,
        domain,
        len(outcomes),
        verdict.n_folds,
        f"{verdict.mean_delta_ic:.4f}" if verdict.mean_delta_ic is not None else "None",
        f"{verdict.ci_low:.4f}" if verdict.ci_low is not None else "None",
        verdict.point_pass,
    )
    return BinaryChallengerGateReport(challenger_id, incumbent_id, domain, outcomes, verdict)
