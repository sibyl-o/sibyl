"""Per-domain stagnation scorecard.

The flywheel can churn through retrains, anomalies, and tournament rounds
without producing genuinely new alpha — IC trends flat, the same features
keep getting promoted, the asymptote bites silently. This scorecard
makes "is the flywheel actually producing in domain X?" a single number
between 0 (fresh, churning) and 1 (stagnant, dead pool).

Inputs are all already-persisted state (no live correlation monitor
needed):

* :class:`ModelRegistry` — production model age (days since
  ``trained_at``).
* :class:`LessonsStore` — per-domain counts of ``auto_promotion``,
  ``auto_deprecation``, and ``anomaly`` lesson rows over a 7-day window.

Stagnation score (higher = more stagnant) is a weighted blend:

* **model_age_normalized** (40%): ``min(age_days / 90, 1.0)`` — a model
  that hasn't been retrained in 90+ days is fully aged.
* **promotion_drought** (40%): ``1.0`` if zero ``auto_promotion`` lessons
  in the last 7 days, else ``0.0``. Binary because the asymptote
  diagnosis says the bottleneck is *any* candidate reaching production,
  not the rate.
* **anomaly_density** (20%): ``min(n_anomalies_7d / 10, 1.0)``. Caps at
  10 anomalies/week. Lots of anomalies + zero promotions = drift detected
  but never resolved (the worst stagnation pattern).

Severity bands (red/yellow/green) align with the 4-week verification
gate: a domain that stays in red for 4 weeks is the next investment
target.

This is observability infrastructure for Wedge 2 of the 2026-04-30
alpha-discovery push (the asymptote-breaking plan); the auto-promotion
work in Wedge 3 will use this scorecard's per-domain output to validate
its decisions are actually moving the needle.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.learning.lessons import LessonsStore
    from sibyl.models.registry import ModelEntry, ModelRegistry

logger = logging.getLogger(__name__)

# Default canonical domains. Sports + crypto + macro + equities — the
# seven plugin domains. Order is deterministic so dashboard rendering
# is stable across runs.
DEFAULT_DOMAINS: tuple[str, ...] = (
    "equities",
    "crypto",
    "nfl",
    "mlb",
    "nhl",
    "weather",
    "economics",
)


@dataclass(frozen=True)
class DomainStagnationReport:
    """Per-domain rollup of stagnation indicators."""

    domain: str
    has_production_model: bool
    model_id: str | None
    model_version: int | None
    model_age_days: int | None
    n_features: int | None

    n_anomalies_7d: int
    n_auto_promotions_7d: int
    n_auto_deprecations_7d: int

    # Score components (each in [0, 1]).
    model_age_component: float
    promotion_drought_component: float
    anomaly_density_component: float

    # Composite score in [0, 1]. Higher = more stagnant.
    stagnation_score: float
    severity: str  # 'red' | 'yellow' | 'green'

    contributors: list[str] = field(default_factory=list)


# Component weights — sum to 1.0. See module docstring for rationale.
_WEIGHTS = {
    "age": 0.40,
    "promotion": 0.40,
    "anomaly": 0.20,
}

# Severity thresholds.
_RED_THRESHOLD = 0.75
_YELLOW_THRESHOLD = 0.50

# Score-component caps (anything above maps to 1.0).
_AGE_CAP_DAYS = 90
_ANOMALY_CAP_COUNT = 10

# Frozen-model age exemption (W4-3a).
#
# A deliberately-frozen canonical production model — e.g. equities v7, frozen
# per ADR-002 — must NOT alarm on model-age staleness: its age is policy, not
# neglect. We detect frozen by EITHER a ``frozen``/``canonical`` registry tag
# (preferred, future-proof — ``ModelEntry.tags`` already serializes) OR an
# explicit allow-list. As of 2026-06-23 no production registry entry actually
# carries such a tag, so the allow-list is the load-bearing path; the tag check
# rides alongside so any later tagging Just Works without a code change.
#
# This exempts ONLY the age component — promotion_drought and anomaly_density
# still bite, because a frozen model that stops promoting challengers or drowns
# in anomalies is still stagnant.
_FROZEN_TAGS = frozenset({"frozen", "canonical"})
_FROZEN_DOMAINS = frozenset({"equities"})


class StagnationScorecard:
    """Compute per-domain stagnation reports.

    Args:
        registry: ModelRegistry to query for production model age.
            Falls back to lazy ``ModelRegistry()`` construction.
        lessons: LessonsStore for per-domain lesson counts.
            Falls back to lazy ``LessonsStore()`` construction.
        domains: Domains to score. Defaults to :data:`DEFAULT_DOMAINS`.
        window_days: Lesson lookback window. Default 7.
        now: Reference timestamp (injectable for testing).
    """

    def __init__(
        self,
        registry: ModelRegistry | None = None,
        lessons: LessonsStore | None = None,
        *,
        domains: tuple[str, ...] = DEFAULT_DOMAINS,
        window_days: int = 7,
        now: datetime | None = None,
    ) -> None:
        self._registry = registry
        self._lessons = lessons
        self._domains = tuple(domains)
        self._window_days = window_days
        self._now = now or datetime.now(UTC)

    def _get_registry(self) -> ModelRegistry:
        if self._registry is None:
            from sibyl.models.registry import ModelRegistry

            self._registry = ModelRegistry()
        return self._registry

    def _get_lessons(self) -> LessonsStore:
        if self._lessons is None:
            from sibyl.learning.lessons import LessonsStore

            self._lessons = LessonsStore()
        return self._lessons

    def score_all(self) -> list[DomainStagnationReport]:
        """Return one report per configured domain, in order."""
        return [self.score_domain(d) for d in self._domains]

    def score_domain(self, domain: str) -> DomainStagnationReport:
        """Compute stagnation for a single domain."""
        registry = self._get_registry()
        lessons = self._get_lessons()

        prod = registry.get_production(domain)
        age_days = _model_age_days(prod, self._now) if prod else None
        n_features = prod.n_features if prod else None

        # A deliberately-frozen canonical model (e.g. equities v7) is exempt
        # from the model-age alarm — its age is policy, not stagnation (W4-3a).
        is_frozen = _is_frozen_model(domain, prod)

        # Lesson counts — never block scorecard on a lessons-side outage.
        try:
            anomalies = lessons.list_recent(
                kinds=["anomaly"],
                domain=domain,
                days=self._window_days,
                limit=500,
            )
            promotions = lessons.list_recent(
                kinds=["auto_promotion"],
                domain=domain,
                days=self._window_days,
                limit=500,
            )
            deprecations = lessons.list_recent(
                kinds=["auto_deprecation"],
                domain=domain,
                days=self._window_days,
                limit=500,
            )
        except Exception:
            logger.warning(
                "stagnation_scorecard: lessons query failed for %s, falling back to zero counts",
                domain,
                exc_info=True,
            )
            anomalies = []
            promotions = []
            deprecations = []

        n_anomalies = len(anomalies)
        n_promotions = len(promotions)
        n_deprecations = len(deprecations)

        # Score components.
        if is_frozen:
            # Frozen-model age exemption: age never drives the score.
            # promotion_drought / anomaly_density are deliberately untouched.
            age_component = 0.0
        elif age_days is None:
            age_component = 1.0  # No production model = maximally stagnant.
        else:
            age_component = min(age_days / _AGE_CAP_DAYS, 1.0)

        promotion_component = 1.0 if n_promotions == 0 else 0.0
        anomaly_component = min(n_anomalies / _ANOMALY_CAP_COUNT, 1.0)

        score = (
            _WEIGHTS["age"] * age_component
            + _WEIGHTS["promotion"] * promotion_component
            + _WEIGHTS["anomaly"] * anomaly_component
        )

        if score >= _RED_THRESHOLD:
            severity = "red"
        elif score >= _YELLOW_THRESHOLD:
            severity = "yellow"
        else:
            severity = "green"

        contributors = _identify_contributors(
            age_component,
            promotion_component,
            anomaly_component,
            suppress_age=is_frozen,
        )

        return DomainStagnationReport(
            domain=domain,
            has_production_model=prod is not None,
            model_id=prod.model_id if prod else None,
            model_version=int(prod.version) if prod else None,
            model_age_days=age_days,
            n_features=n_features,
            n_anomalies_7d=n_anomalies,
            n_auto_promotions_7d=n_promotions,
            n_auto_deprecations_7d=n_deprecations,
            model_age_component=round(age_component, 4),
            promotion_drought_component=round(promotion_component, 4),
            anomaly_density_component=round(anomaly_component, 4),
            stagnation_score=round(score, 4),
            severity=severity,
            contributors=contributors,
        )

    def to_dict(self, report: DomainStagnationReport) -> dict[str, Any]:
        """JSON-serializable rollup for portal endpoints."""
        return {
            "domain": report.domain,
            "has_production_model": report.has_production_model,
            "model_id": report.model_id,
            "model_version": report.model_version,
            "model_age_days": report.model_age_days,
            "n_features": report.n_features,
            "n_anomalies_7d": report.n_anomalies_7d,
            "n_auto_promotions_7d": report.n_auto_promotions_7d,
            "n_auto_deprecations_7d": report.n_auto_deprecations_7d,
            "components": {
                "model_age": report.model_age_component,
                "promotion_drought": report.promotion_drought_component,
                "anomaly_density": report.anomaly_density_component,
            },
            "stagnation_score": report.stagnation_score,
            "severity": report.severity,
            "contributors": list(report.contributors),
        }


def _is_frozen_model(domain: str, entry: ModelEntry | None) -> bool:
    """True if ``domain``'s production model is deliberately frozen.

    Frozen = exempt from the model-age stagnation alarm (W4-3a). Detected by
    a ``frozen``/``canonical`` registry tag on a ``production`` entry, OR by
    membership in the explicit :data:`_FROZEN_DOMAINS` allow-list (the
    load-bearing path today — no registry entry carries the tag yet).
    """
    if entry is not None and getattr(entry, "status", None) == "production":
        tags = getattr(entry, "tags", None) or []
        if any(t in _FROZEN_TAGS for t in tags):
            return True
    return domain in _FROZEN_DOMAINS


def _model_age_days(entry: ModelEntry, now: datetime) -> int | None:
    """Days since ``entry.trained_at``. Returns ``None`` on parse failure."""
    if not entry.trained_at:
        return None
    try:
        trained = datetime.fromisoformat(entry.trained_at)
    except ValueError:
        return None
    if trained.tzinfo is None:
        trained = trained.replace(tzinfo=UTC)
    delta = now - trained
    return max(delta.days, 0)


def _identify_contributors(
    age: float,
    promotion: float,
    anomaly: float,
    *,
    suppress_age: bool = False,
) -> list[str]:
    """Human-readable list of which components are pushing the score up.

    Used by the dashboard to render "why is this domain red?" tooltips.
    Order matches contribution magnitude.

    ``suppress_age`` drops the ``model_old``/``model_aging`` contributors for a
    deliberately-frozen model (W4-3a) — its age must not read as a problem.
    """
    items: list[tuple[float, str]] = []
    if not suppress_age:
        if age >= 0.75:
            items.append((age, "model_old"))
        elif age >= 0.50:
            items.append((age, "model_aging"))
    if promotion >= 0.99:
        items.append((promotion, "no_promotions_7d"))
    if anomaly >= 0.50:
        items.append((anomaly, "high_anomaly_density"))
    items.sort(reverse=True)
    return [label for _, label in items]
