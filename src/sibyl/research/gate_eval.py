"""Fold orchestration for the equities backtest gate (ADR-021 flywheel).

Produces the per-fold Δ-IC series that :mod:`sibyl.research.backtest_gate` scores. This
is the SLOW, I/O + training half (the stats live in ``backtest_gate``): for each
overlapping fold it trains a fold-scoped challenger variant embargoed at the fold date
(E0) and scores BOTH the challenger and the FROZEN incumbent (v7) on the same fold, so
the promotion criterion is an incumbent-beating Δ-IC on identical cross-sections — not
a comparison to a stale static baseline (LEAK #2).

Two properties that make the Δ-IC trustworthy despite the equities pipeline's known
non-PIT shared context (regime fit / survivorship universe):
* the leak is COMMON-MODE — challenger and incumbent share the same shared context on
  the same fold, so it cancels in ``challenger_ic - incumbent_ic``; and
* each fold's variant is trained with ``data_end_date=fold_as_of`` (E0 embargo), so the
  variant never trains through the window it is scored on.

Cost: one challenger train per fold (~minutes each), so callers budget the fold count
and the number of challengers per cycle. Fold variants cache under
``models/_gate/<name>@<fold>`` (the dir name encodes the embargo, so a cached variant is
never reused at the wrong cutoff).

REFINEMENT (documented, deferred): ``score_round_for_challenger`` builds its adjusted
target over each model's own scored cohort. Challenger and incumbent score the same
universe with the same PIT prices and differ only on the handful of tickers where the
extra feature makes ``build_features`` return None, so the two cohorts (and thus the
targets) are ~identical and the Δ-IC is accurate. A future ``_assemble_fold_vectors``
extraction would inner-join the cohorts and build ONE shared target for an exact Δ-IC.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sibyl.research.backtest_gate import (
    DEFAULT_IC_DELTA_MARGIN,
    DEFAULT_MIN_FOLDS,
    DeltaICVerdict,
    evaluate_delta_ic,
    select_overlapping_folds,
)

logger = logging.getLogger(__name__)

DEFAULT_INCUMBENT_DIR = "models/equities_v7"
DEFAULT_GATE_CACHE_ROOT = "models/_gate"
DEFAULT_N_FOLDS = 6
DEFAULT_STEP_DAYS = 63


@dataclass(frozen=True)
class FoldOutcome:
    fold_as_of: str
    challenger_ic: float | None
    incumbent_ic: float | None
    delta_ic: float | None
    n_obs: int
    note: str = ""


@dataclass(frozen=True)
class ChallengerGateReport:
    challenger_name: str
    folds: list[FoldOutcome]
    verdict: DeltaICVerdict

    @property
    def promote_to_shadow(self) -> bool:
        """Point-pass ONLY (pre-FDR). The family-level BH-FDR + pre-registration
        budget are applied by the caller across the candidate family."""
        return self.verdict.point_pass

    def to_dict(self) -> dict[str, Any]:
        return {
            "challenger_name": self.challenger_name,
            "n_folds": self.verdict.n_folds,
            "n_effective_folds": self.verdict.n_effective_folds,
            "mean_delta_ic": self.verdict.mean_delta_ic,
            "ci_low": self.verdict.ci_low,
            "p_value": self.verdict.p_value,
            "point_pass": self.verdict.point_pass,
            "reason": self.verdict.reason,
            "folds": [
                {"as_of": f.fold_as_of, "delta_ic": f.delta_ic, "n_obs": f.n_obs}
                for f in self.folds
            ],
        }


def evaluate_fold(
    spec: Any,
    *,
    fold_as_of: str,
    incumbent_dir: str = DEFAULT_INCUMBENT_DIR,
    horizon_days: int = 252,
    data_dir: str = "data/equities",
    gate_cache_root: str = DEFAULT_GATE_CACHE_ROOT,
    _train_fn: Any = None,
    _score_fn: Any = None,
) -> FoldOutcome:
    """Train a fold-embargoed variant and score challenger vs frozen incumbent on it.

    ``_train_fn`` / ``_score_fn`` are injectable seams for unit tests (default to the
    real ``train_challenger_model`` / ``score_round_for_challenger``). Fail-closed: any
    train/score error yields ``delta_ic=None`` (the fold is dropped, NEVER scored as the
    parent baseline).
    """
    if _train_fn is None:
        from sibyl.domains.equities.challenger_trainer import train_challenger_model as _train_fn
    if _score_fn is None:
        from sibyl.research.tournament import score_round_for_challenger as _score_fn

    name = str(getattr(spec, "name", "") or "")
    variant_dir = Path(gate_cache_root) / f"{name}@{fold_as_of}"
    try:
        # Fold-scoped variant, embargoed at the fold date (E0). The @fold dir name IS
        # the cutoff key, so a cached variant is never reused at the wrong window.
        if not (variant_dir / "feature_names.json").exists():
            _train_fn(
                spec=spec,
                parent_model_dir=incumbent_dir,
                output_dir=str(variant_dir),
                data_dir=data_dir,
                data_end_date=fold_as_of,
            )
        chal = _score_fn(
            challenger_name=name,
            model_dir=str(variant_dir),
            as_of=fold_as_of,
            horizon_days=horizon_days,
            data_dir=data_dir,
        )
        inc = _score_fn(
            challenger_name="equities_v7",
            model_dir=incumbent_dir,
            as_of=fold_as_of,
            horizon_days=horizon_days,
            data_dir=data_dir,
        )
    except Exception as exc:  # noqa: BLE001 — a fold that can't be trained/scored is DROPPED
        logger.warning("gate fold %s for %s failed: %s", fold_as_of, name, exc)
        return FoldOutcome(fold_as_of, None, None, None, 0, note=f"fold_error: {exc}")

    c_ic = chal.ic
    i_ic = inc.ic
    delta = (c_ic - i_ic) if (c_ic is not None and i_ic is not None) else None
    n_obs = min(int(chal.n_observations or 0), int(inc.n_observations or 0))
    return FoldOutcome(fold_as_of, c_ic, i_ic, delta, n_obs)


def evaluate_challenger_gate(
    spec: Any,
    *,
    as_of_end: str,
    n_folds: int = DEFAULT_N_FOLDS,
    step_days: int = DEFAULT_STEP_DAYS,
    horizon_days: int = 252,
    margin: float = DEFAULT_IC_DELTA_MARGIN,
    min_folds: int = DEFAULT_MIN_FOLDS,
    incumbent_dir: str = DEFAULT_INCUMBENT_DIR,
    data_dir: str = "data/equities",
    gate_cache_root: str = DEFAULT_GATE_CACHE_ROOT,
    _fold_fn: Any = None,
) -> ChallengerGateReport:
    """Run the challenger over overlapping folds → Δ-IC series → the stats-core verdict.

    ``_fold_fn`` is an injectable seam for unit tests (defaults to :func:`evaluate_fold`).
    The returned report's ``promote_to_shadow`` is the POINT-pass only; the caller
    applies BH-FDR across the candidate family + the pre-registration budget.
    """
    fold_fn = _fold_fn or evaluate_fold
    folds = select_overlapping_folds(
        as_of_end=as_of_end, n_folds=n_folds, horizon_days=horizon_days, step_days=step_days
    )
    outcomes: list[FoldOutcome] = [
        fold_fn(
            spec,
            fold_as_of=f,
            incumbent_dir=incumbent_dir,
            horizon_days=horizon_days,
            data_dir=data_dir,
            gate_cache_root=gate_cache_root,
        )
        for f in folds
    ]
    verdict = evaluate_delta_ic(
        [o.delta_ic for o in outcomes],
        step_days=step_days,
        horizon_days=horizon_days,
        margin=margin,
        min_folds=min_folds,
    )
    logger.info(
        "gate: challenger=%s folds=%d valid=%d mean_Δic=%s ci_low=%s point_pass=%s",
        getattr(spec, "name", "?"),
        len(outcomes),
        verdict.n_folds,
        f"{verdict.mean_delta_ic:.4f}" if verdict.mean_delta_ic is not None else "None",
        f"{verdict.ci_low:.4f}" if verdict.ci_low is not None else "None",
        verdict.point_pass,
    )
    return ChallengerGateReport(str(getattr(spec, "name", "") or ""), outcomes, verdict)
