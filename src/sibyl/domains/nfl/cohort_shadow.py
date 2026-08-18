"""NFL cohort shadow runner — thin wrapper over the shared runner.

W5.1 (2026-05-18) shipped the orchestration here. W5.2 (2026-05-20)
lifted it into ``sibyl.domains.shared.cohort_runner`` so MLB + NHL
get the same wiring. This module now re-exports the shared
``TabularCohortShadowRunner`` configured for ``domain="nfl"`` and
preserves the original class/result names for backward-compat with
existing callers (daemon, seed script, tests).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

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


# Backward-compat aliases. Existing callers import these names; the
# shared module is the new authoritative source.
__all__ = [
    "COHORT_DECISION_TAG",
    "NFLCohortRecordResult",
    "NFLCohortShadowRunner",
    "NFLCohortShadowStats",
]

NFLCohortRecordResult = CohortRecordResult
NFLCohortShadowStats = CohortShadowStats


class NFLCohortShadowRunner(TabularCohortShadowRunner):
    """NFL-flavored TabularCohortShadowRunner.

    Fixes ``domain="nfl"`` and default ``strategy="nfl_cohort_shadow"``.
    All other behavior comes from the shared runner.
    """

    def __init__(
        self,
        *,
        predictors: list[TabularSingleExpertPredictor],
        decisions_path: str | Path | None = None,
        alpha_ledger: Any | None = None,
        model_versions: dict[str, int] | None = None,
    ) -> None:
        super().__init__(
            domain="nfl",
            predictors=predictors,
            decisions_path=decisions_path,
            alpha_ledger=alpha_ledger,
            model_versions=model_versions,
        )

    def record_contract(
        self,
        *,
        contract_id: str,
        features: dict[str, dict[str, float]],
        base_signal: dict,
        strategy: str = "nfl_cohort_shadow",
    ) -> list[CohortRecordResult]:
        return super().record_contract(
            contract_id=contract_id,
            features=features,
            base_signal=base_signal,
            strategy=strategy,
        )
