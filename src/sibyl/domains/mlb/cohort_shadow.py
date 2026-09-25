"""MLB cohort shadow runner — thin wrapper over the shared runner.

W5.3 (2026-05-20) — mirrors the NFL pattern from W5.2's shared extract.
Reuses :class:`sibyl.domains.shared.cohort_runner.TabularCohortShadowRunner`
configured for ``domain="mlb"`` and default ``strategy="mlb_cohort_shadow"``.

Cohort members typically: ``mlb_v1`` (production XGBoost), ``mlb_v3``
(candidate XGBoost), ``mlb_bayesian_v1`` (hierarchical brms). Operator
seeds them via ``scripts/seed_mlb_cohort.py`` + supplies the live
``MLBMarketScanner`` + ``MLBFeatureExtractor`` via the daemon's CLI
script.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from sibyl.domains.shared.cohort_runner import (
    COHORT_DECISION_TAG,
    CohortRecordResult,
    CohortShadowStats,
    TabularCohortShadowRunner,
)

if TYPE_CHECKING:
    from pathlib import Path

    from sibyl.domains.shared.tabular_single_expert import (
        TabularSingleExpertPredictor,
    )


__all__ = [
    "COHORT_DECISION_TAG",
    "MLBCohortRecordResult",
    "MLBCohortShadowRunner",
    "MLBCohortShadowStats",
]

MLBCohortRecordResult = CohortRecordResult
MLBCohortShadowStats = CohortShadowStats


class MLBCohortShadowRunner(TabularCohortShadowRunner):
    """MLB-flavored TabularCohortShadowRunner.

    Fixes ``domain="mlb"`` and default ``strategy="mlb_cohort_shadow"``.
    All other behavior comes from the shared runner.
    """

    def __init__(
        self,
        *,
        predictors: list[TabularSingleExpertPredictor],
        decisions_path: str | Path | None = None,
    ) -> None:
        super().__init__(
            domain="mlb",
            predictors=predictors,
            decisions_path=decisions_path,
        )

    def record_contract(
        self,
        *,
        contract_id: str,
        features: dict[str, dict[str, float]],
        base_signal: dict,
        strategy: str = "mlb_cohort_shadow",
        orient: Callable[[float], float] | None = None,
    ) -> list[CohortRecordResult]:
        # Forwarded for the base signature. The MLB DAEMON deliberately passes none until
        # #2315 flips MLBModel and this cohort together (see mlb/cohort_shadow_daemon.py).
        return super().record_contract(
            contract_id=contract_id,
            features=features,
            base_signal=base_signal,
            strategy=strategy,
            orient=orient,
        )
