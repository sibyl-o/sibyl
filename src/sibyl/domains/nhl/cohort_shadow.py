"""NHL cohort shadow runner — thin wrapper over the shared runner.

W5.3 (2026-05-20) — mirrors the NFL + MLB pattern from W5.2's shared
extract. Reuses :class:`sibyl.domains.shared.cohort_runner.TabularCohortShadowRunner`
configured for ``domain="nhl"`` and default ``strategy="nhl_cohort_shadow"``.

Cohort members typically: ``nhl_v1`` (production XGBoost), ``nhl_v2``
(candidate XGBoost), ``nhl_bayesian_v1`` (hierarchical brms). The
``NHLFuturesModel`` (Elo + 10k MC bracket for Cup/conference) is NOT
a cohort member — it predicts bracket outcomes not binary game
contracts, so it has its own evaluation path.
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
    "NHLCohortRecordResult",
    "NHLCohortShadowRunner",
    "NHLCohortShadowStats",
]

NHLCohortRecordResult = CohortRecordResult
NHLCohortShadowStats = CohortShadowStats


class NHLCohortShadowRunner(TabularCohortShadowRunner):
    """NHL-flavored TabularCohortShadowRunner.

    Fixes ``domain="nhl"`` and default ``strategy="nhl_cohort_shadow"``.
    """

    def __init__(
        self,
        *,
        predictors: list[TabularSingleExpertPredictor],
        decisions_path: str | Path | None = None,
    ) -> None:
        super().__init__(
            domain="nhl",
            predictors=predictors,
            decisions_path=decisions_path,
        )

    def record_contract(
        self,
        *,
        contract_id: str,
        features: dict[str, dict[str, float]],
        base_signal: dict,
        strategy: str = "nhl_cohort_shadow",
        orient: Callable[[float], float] | None = None,
    ) -> list[CohortRecordResult]:
        return super().record_contract(
            contract_id=contract_id,
            features=features,
            base_signal=base_signal,
            strategy=strategy,
            orient=orient,
        )
