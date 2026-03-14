"""Predictor shrinkage for peer-reviewed vs data-mined features.

Academic cross-sectional predictors suffer from in-sample overfitting,
but the degree of decay differs by provenance.  Peer-reviewed factors
retain more of their original predictive power than purely data-mined
signals.

Academic basis:
    McLean & Pontiff (2016) "Does Academic Research Destroy Stock Return
        Predictability?" (JF) — post-publication returns of peer-reviewed
        predictors decay ~26 %, whereas data-mined predictors decay ~58 %.

This module categorizes features as peer-reviewed, data-mined, or unknown
and applies differential importance shrinkage accordingly.

Usage::

    applier = PredictorShrinkageApplier()
    result = applier.apply_shrinkage({"momentum": 0.10, "obscure_signal": 0.05})
    print(result.shrunk_importances)
    # {"momentum": 0.10, "obscure_signal": 0.03}
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

import structlog

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Enum
# ---------------------------------------------------------------------------


class PredictorCategory(StrEnum):
    """Classification of a feature by its academic provenance."""

    PEER_REVIEWED = "peer_reviewed"
    DATA_MINED = "data_mined"
    UNKNOWN = "unknown"


# ---------------------------------------------------------------------------
# Config / Result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PredictorShrinkageConfig:
    """Configuration for differential predictor shrinkage.

    Attributes:
        peer_reviewed_shrink: Multiplier for peer-reviewed predictors.
        data_mined_shrink: Multiplier for data-mined predictors.
        unknown_shrink: Multiplier for features with unknown provenance.
        min_importance: Floor applied after shrinkage (avoids exact zero).
    """

    peer_reviewed_shrink: float = 1.0
    data_mined_shrink: float = 0.6
    unknown_shrink: float = 0.8
    min_importance: float = 1e-6


@dataclass
class ShrinkageResult:
    """Output of :meth:`PredictorShrinkageApplier.apply_shrinkage`.

    Attributes:
        original_importances: Raw importance scores keyed by feature name.
        shrunk_importances: Importance scores after category-based shrinkage.
        categories: Assigned :class:`PredictorCategory` per feature.
        n_peer_reviewed: Count of peer-reviewed features.
        n_data_mined: Count of data-mined features.
        n_unknown: Count of uncategorized features.
    """

    original_importances: dict[str, float] = field(default_factory=dict)
    shrunk_importances: dict[str, float] = field(default_factory=dict)
    categories: dict[str, PredictorCategory] = field(default_factory=dict)
    n_peer_reviewed: int = 0
    n_data_mined: int = 0
    n_unknown: int = 0


# ---------------------------------------------------------------------------
# Static catalog of well-known, peer-reviewed predictors
# ---------------------------------------------------------------------------

PEER_REVIEWED_PREDICTORS: frozenset[str] = frozenset(
    {
        "momentum",
        "book_to_market",
        "earnings_yield",
        "dividend_yield",
        "market_cap",
        "beta",
        "volatility",
        "accruals",
        "asset_growth",
        "investment",
        "profitability",
        "gross_profit",
        "roe",
        "roa",
        "current_ratio",
        "debt_to_equity",
        "revenue_growth",
        "eps_growth",
        "share_turnover",
        "short_interest",
        "analyst_revision",
        "earnings_surprise",
        "payout_ratio",
        "net_income_margin",
        "operating_margin",
        "free_cash_flow_yield",
        "price_to_earnings",
        "price_to_book",
        "price_to_sales",
    }
)


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------


class PredictorShrinkageApplier:
    """Apply McLean-Pontiff differential shrinkage to feature importances.

    Features whose names contain a substring matching a well-known academic
    predictor are classified as *peer-reviewed* and retain a larger share
    of their importance.  All others are classified as *data-mined* and
    shrunk more aggressively.
    """

    def __init__(self, config: PredictorShrinkageConfig | None = None) -> None:
        self._config = config or PredictorShrinkageConfig()

    # -- public API ---------------------------------------------------------

    def categorize_features(
        self, feature_names: list[str]
    ) -> dict[str, PredictorCategory]:
        """Classify features by substring match against the peer-reviewed catalog.

        A feature is ``PEER_REVIEWED`` if its lowercased name contains any
        entry in :data:`PEER_REVIEWED_PREDICTORS`.  Otherwise it is
        ``DATA_MINED``.

        Args:
            feature_names: Iterable of feature name strings.

        Returns:
            Mapping of feature name to :class:`PredictorCategory`.
        """
        categories: dict[str, PredictorCategory] = {}
        for name in feature_names:
            lower = name.lower()
            matched = any(pred in lower for pred in PEER_REVIEWED_PREDICTORS)
            categories[name] = (
                PredictorCategory.PEER_REVIEWED
                if matched
                else PredictorCategory.DATA_MINED
            )
        return categories

    def apply_shrinkage(
        self,
        importances: dict[str, float],
        categories: dict[str, PredictorCategory] | None = None,
    ) -> ShrinkageResult:
        """Shrink importance scores based on predictor category.

        Each importance value is multiplied by its category's shrinkage
        factor and then floored at ``config.min_importance``.

        Args:
            importances: Raw feature importance scores.
            categories: Optional pre-computed categories.  If ``None``,
                :meth:`categorize_features` is called automatically.

        Returns:
            A :class:`ShrinkageResult` with both original and shrunk values.
        """
        if categories is None:
            categories = self.categorize_features(list(importances.keys()))

        shrunk: dict[str, float] = {}
        n_pr = 0
        n_dm = 0
        n_unk = 0

        for name, imp in importances.items():
            cat = categories.get(name, PredictorCategory.UNKNOWN)
            multiplier = self._multiplier_for(cat)
            shrunk_val = max(imp * multiplier, self._config.min_importance)
            shrunk[name] = shrunk_val

            if cat == PredictorCategory.PEER_REVIEWED:
                n_pr += 1
            elif cat == PredictorCategory.DATA_MINED:
                n_dm += 1
            else:
                n_unk += 1

        logger.debug(
            "applied_predictor_shrinkage",
            n_features=len(importances),
            n_peer_reviewed=n_pr,
            n_data_mined=n_dm,
            n_unknown=n_unk,
        )

        return ShrinkageResult(
            original_importances=dict(importances),
            shrunk_importances=shrunk,
            categories=dict(categories),
            n_peer_reviewed=n_pr,
            n_data_mined=n_dm,
            n_unknown=n_unk,
        )

    def get_effective_weights(
        self, feature_names: list[str]
    ) -> dict[str, float]:
        """Return the shrinkage multiplier for each feature.

        This is a convenience method that does *not* require importance
        values — it simply returns the shrinkage factor that would be
        applied to each feature.

        Args:
            feature_names: Iterable of feature name strings.

        Returns:
            Mapping of feature name to its shrinkage multiplier.
        """
        categories = self.categorize_features(feature_names)
        return {
            name: self._multiplier_for(cat) for name, cat in categories.items()
        }

    # -- private helpers ----------------------------------------------------

    def _multiplier_for(self, category: PredictorCategory) -> float:
        """Look up the shrinkage multiplier for *category*."""
        if category == PredictorCategory.PEER_REVIEWED:
            return self._config.peer_reviewed_shrink
        if category == PredictorCategory.DATA_MINED:
            return self._config.data_mined_shrink
        return self._config.unknown_shrink
