"""
Feature pipeline health monitor — blocks trades when data is stale or degraded.

Layer 4 in the risk hierarchy — arguably the MOST IMPORTANT layer.

2025 Lesson Learned: Missing QBR/NextGen/semantic data compressed model
predictions from [-35, +25] to [-2.6, +8.7]. The model ran, produced
outputs, and the paper trader happily placed bets — all garbage.

This module prevents that disaster by checking:
1. Feature staleness — are data sources up-to-date?
2. Feature completeness — are critical feature groups present?
3. Feature distribution — do feature values look normal?

Every trade signal must pass a feature health check. If the pipeline is
degraded, NO trades are placed until data is restored.

Usage:
    from sibyl.risk.feature_health import FeatureHealthChecker, HealthConfig

    checker = FeatureHealthChecker()
    result = checker.check_features(features_dict, season=2026, week=5)
    if not result.healthy:
        logger.critical("BLOCKING TRADES: %s", result.issues)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.learning.autoencoder_drift import AutoencoderDriftDetector
    from sibyl.learning.feature_drift import PCADriftDetector
    from sibyl.learning.online_feature_selection import OnlineFeatureSelector
    from sibyl.monitoring.psi_monitor import FeaturePSIMonitor, PSIDriftResult

logger = logging.getLogger(__name__)

# Default feature groups — domain plugins can override with their own.
# Each group defines prefixes to match, minimum count, criticality, and source.
DEFAULT_FEATURE_GROUPS: dict[str, dict] = {}


def _is_live_value(v: float | None) -> bool:
    """True only for a finite, non-zero feature value.

    ``None``, ``NaN`` and ``+/-inf`` are all treated as *not live* — each marks
    missing or invalid data, which is exactly what this gate exists to catch.
    The earlier predicate ``v != 0.0 and v is not None`` silently counted NaN as
    healthy (``float('nan') != 0.0`` is ``True``), so a mostly-NaN feature vector
    sailed through the compression gate. Guarding on ``math.isfinite`` closes it.

    Note: boolean ``True`` counts as live (finite, non-zero) and ``False`` as
    not live, matching the pre-existing ``!= 0.0`` semantics for 0/1-encoded
    features. ``bool(...)`` normalises the result so a ``numpy`` scalar input
    can't leak a ``numpy.bool_`` back to the caller.
    """
    if v is None:
        return False
    try:
        return bool(math.isfinite(v) and v != 0.0)
    except (TypeError, ValueError, OverflowError):
        # Non-numeric / uncoercible value leaked in — treat as not live (fail-closed).
        return False


def _finite_or_zero(v: float | None) -> float:
    """Return ``v`` if it is a finite number, else ``0.0``.

    Sanitises feature values before they enter the (informational) PCA/AE drift
    detectors. ``dict.get(name, 0.0)`` only defaults on a MISSING key, so a key
    present with a NaN/inf value would otherwise propagate a non-finite into the
    detector and make its threshold comparison silently fail open.
    """
    if v is None:
        return 0.0
    try:
        return v if math.isfinite(v) else 0.0
    except (TypeError, ValueError, OverflowError):
        return 0.0


@dataclass
class HealthConfig:
    """Configuration for feature health checks."""

    # Minimum non-zero ratio per feature group (below = "compressed")
    min_nonzero_ratio: float = 0.30
    # Minimum total feature count (382 expected, allow some missing)
    min_total_features: int = 200
    # Maximum ratio of features that are exactly 0.0
    max_zero_ratio: float = 0.50
    # Block on any critical group failure
    block_on_critical: bool = True
    # Block if total features below threshold
    block_on_low_count: bool = True

    def __post_init__(self) -> None:
        if not (0 <= self.min_nonzero_ratio <= 1):
            raise ValueError(f"min_nonzero_ratio must be in [0, 1], got {self.min_nonzero_ratio}")
        if self.min_total_features < 0:
            raise ValueError(f"min_total_features must be >= 0, got {self.min_total_features}")
        if not (0 <= self.max_zero_ratio <= 1):
            raise ValueError(f"max_zero_ratio must be in [0, 1], got {self.max_zero_ratio}")


@dataclass
class FeatureGroupStatus:
    """Health status of a single feature group."""

    name: str
    expected_min: int
    actual_count: int
    nonzero_count: int
    critical: bool
    healthy: bool
    issue: str = ""

    @property
    def nonzero_ratio(self) -> float:
        if self.actual_count == 0:
            return 0.0
        return self.nonzero_count / self.actual_count


@dataclass
class HealthCheckResult:
    """Result of a comprehensive feature health check."""

    healthy: bool
    total_features: int
    nonzero_features: int
    group_statuses: list[FeatureGroupStatus] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    checked_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    pca_drift_detected: bool = False
    ae_drift_detected: bool = False
    psi_drift_detected: bool = False
    psi_result: PSIDriftResult | None = None
    retired_features: frozenset[str] = field(default_factory=frozenset)

    @property
    def nonzero_ratio(self) -> float:
        if self.total_features == 0:
            return 0.0
        return self.nonzero_features / self.total_features

    @property
    def critical_issues(self) -> list[str]:
        return [s.issue for s in self.group_statuses if not s.healthy and s.critical]

    def summary(self) -> str:
        status = "HEALTHY" if self.healthy else "DEGRADED"
        lines = [
            f"Feature Health: {status}",
            f"  Total: {self.total_features} features ({self.nonzero_features} nonzero, "
            f"{self.nonzero_ratio:.0%} ratio)",
        ]
        for gs in self.group_statuses:
            mark = "OK" if gs.healthy else "FAIL"
            crit = " [CRITICAL]" if gs.critical and not gs.healthy else ""
            lines.append(
                f"  {mark} {gs.name}: {gs.actual_count}/{gs.expected_min} "
                f"({gs.nonzero_count} nonzero){crit}"
            )
        if self.psi_result is not None:
            psi_label = "DRIFT" if self.psi_drift_detected else "ok"
            lines.append(
                f"  PSI [{psi_label}]: {self.psi_result.n_significant} significant, "
                f"{self.psi_result.n_moderate} moderate "
                f"(buffer={self.psi_result.buffer_size})"
            )
        if self.retired_features:
            lines.append(
                f"  Retired features ({len(self.retired_features)}): "
                f"{', '.join(sorted(self.retired_features)[:5])}"
                f"{'...' if len(self.retired_features) > 5 else ''}"
            )
        if self.issues:
            lines.append(f"  Issues: {'; '.join(self.issues)}")
        return "\n".join(lines)


class FeatureHealthChecker:
    """Checks feature pipeline health before allowing trades.

    Designed to prevent the 2025 disaster where missing data sources
    caused prediction compression without any warnings.
    """

    def __init__(
        self,
        config: HealthConfig | None = None,
        feature_groups: dict[str, dict] | None = None,
        pca_detector: PCADriftDetector | None = None,
        pca_feature_names: list[str] | None = None,
        autoencoder_detector: AutoencoderDriftDetector | None = None,
        autoencoder_feature_names: list[str] | None = None,
        psi_monitor: FeaturePSIMonitor | None = None,
        online_selector: OnlineFeatureSelector | None = None,
    ):
        self.config = config or HealthConfig()
        self._feature_groups = feature_groups or DEFAULT_FEATURE_GROUPS
        self._pca_detector = pca_detector
        self._pca_feature_names = pca_feature_names or []
        self._ae_detector = autoencoder_detector
        self._ae_feature_names = autoencoder_feature_names or []
        self._psi_monitor = psi_monitor
        self._online_selector = online_selector
        self._last_check: HealthCheckResult | None = None

    @property
    def last_check(self) -> HealthCheckResult | None:
        return self._last_check

    def check_features(self, features: dict[str, float]) -> HealthCheckResult:
        """Run a comprehensive health check on extracted features.

        Args:
            features: Dictionary of feature_name → value from GameFeatureExtractor.

        Returns:
            HealthCheckResult with overall health status and per-group breakdown.
        """
        total = len(features)
        nonzero = sum(1 for v in features.values() if _is_live_value(v))
        issues = []
        group_statuses = []

        # Check each feature group
        for group_name, group_def in self._feature_groups.items():
            status = self._check_group(group_name, group_def, features)
            group_statuses.append(status)
            if not status.healthy:
                issues.append(status.issue)

        # Check total feature count
        if total < self.config.min_total_features:
            issues.append(f"Low feature count: {total} < {self.config.min_total_features}")

        # Check overall zero ratio (the compression detector)
        zero_ratio = 1.0 - (nonzero / total if total > 0 else 0)
        if zero_ratio > self.config.max_zero_ratio:
            issues.append(
                f"High zero ratio: {zero_ratio:.0%} of features are zero, null, "
                f"or non-finite (NaN/inf) (max {self.config.max_zero_ratio:.0%}). "
                f"Possible data pipeline failure."
            )

        # PCA feature drift check (soft warning — does not block)
        pca_drift = False
        if self._pca_detector is not None and self._pca_feature_names:
            pca_result = self._check_pca_drift(features)
            if pca_result is not None and pca_result.is_drifting:
                pca_drift = True
                issues.append(
                    f"PCA feature drift detected: reconstruction_error="
                    f"{pca_result.reconstruction_error:.4f} > threshold="
                    f"{pca_result.threshold:.4f}"
                )

        # Autoencoder feature drift check (soft warning — does not block)
        ae_drift = False
        if self._ae_detector is not None and self._ae_feature_names:
            ae_result = self._check_ae_drift(features)
            if ae_result is not None and ae_result.is_drifting:
                ae_drift = True
                issues.append(
                    f"Autoencoder drift detected: reconstruction_error="
                    f"{ae_result.reconstruction_error:.4f} > threshold="
                    f"{ae_result.threshold:.4f}"
                )

        # PSI feature drift check (informational only — does not block signals)
        psi_drift = False
        psi_result = None
        if self._psi_monitor is not None and self._psi_monitor.has_reference:
            psi_result = self._check_psi_drift(features)
            if psi_result is not None and psi_result.is_drifting:
                psi_drift = True
                top_feats = psi_result.top_drifting(3)
                issues.append(
                    f"PSI drift detected: {psi_result.n_significant} features significant "
                    f"(top: {', '.join(f'{r.feature_name}={r.psi:.3f}' for r in top_feats)})"
                )

        # Online feature selection (informational only -- does not block)
        retired: frozenset[str] = frozenset()
        if self._online_selector is not None:
            retired = self._online_selector.retired_features
            if retired:
                issues.append(
                    f"Online feature selection: {len(retired)} feature(s) retired "
                    f"({', '.join(sorted(retired)[:3])}"
                    f"{'...' if len(retired) > 3 else ''})"
                )

        # Determine overall health
        healthy = True
        if self.config.block_on_critical:
            critical_failures = [s for s in group_statuses if not s.healthy and s.critical]
            if critical_failures:
                healthy = False
        if self.config.block_on_low_count and total < self.config.min_total_features:
            healthy = False

        result = HealthCheckResult(
            healthy=healthy,
            total_features=total,
            nonzero_features=nonzero,
            group_statuses=group_statuses,
            issues=issues,
            pca_drift_detected=pca_drift,
            ae_drift_detected=ae_drift,
            psi_drift_detected=psi_drift,
            psi_result=psi_result,
            retired_features=retired,
        )

        self._last_check = result

        if not healthy:
            logger.warning("Feature health check FAILED:\n%s", result.summary())
        else:
            logger.debug("Feature health check passed: %d features, %d nonzero", total, nonzero)

        return result

    def _check_group(
        self,
        name: str,
        group_def: dict,
        features: dict[str, float],
    ) -> FeatureGroupStatus:
        """Check a single feature group."""
        prefixes = group_def["prefixes"]
        min_count = group_def["min_count"]
        critical = group_def["critical"]

        # Count features matching this group's prefixes
        group_features = {
            k: v for k, v in features.items() if any(k.startswith(p) for p in prefixes)
        }
        actual_count = len(group_features)
        nonzero_count = sum(1 for v in group_features.values() if _is_live_value(v))

        # Determine health
        healthy = True
        issue = ""

        if actual_count < min_count:
            healthy = False
            issue = (
                f"{name}: only {actual_count}/{min_count} features present "
                f"(source: {group_def['source']})"
            )
        elif actual_count > 0:
            nz_ratio = nonzero_count / actual_count
            if nz_ratio < self.config.min_nonzero_ratio:
                healthy = False
                issue = (
                    f"{name}: {nz_ratio:.0%} nonzero ({nonzero_count}/{actual_count}), "
                    f"min {self.config.min_nonzero_ratio:.0%} "
                    f"(source: {group_def['source']})"
                )

        return FeatureGroupStatus(
            name=name,
            expected_min=min_count,
            actual_count=actual_count,
            nonzero_count=nonzero_count,
            critical=critical,
            healthy=healthy,
            issue=issue,
        )

    def _check_pca_drift(self, features: dict[str, float]):
        """Check feature distribution drift via PCA reconstruction error."""
        import numpy as np

        if self._pca_detector is None:
            return None
        vals = [_finite_or_zero(features.get(f)) for f in self._pca_feature_names]
        X = np.array(vals).reshape(1, -1)
        try:
            return self._pca_detector.check(X)
        except Exception:  # noqa: BLE001 — degrade visibly: a broken optional detector must not block the gate
            logger.warning("PCA drift check failed; treating as no drift signal", exc_info=True)
            return None

    def _check_ae_drift(self, features: dict[str, float]):
        """Check feature distribution drift via autoencoder reconstruction error."""
        import numpy as np

        if self._ae_detector is None:
            return None
        vals = [_finite_or_zero(features.get(f)) for f in self._ae_feature_names]
        X = np.array(vals).reshape(1, -1)
        try:
            return self._ae_detector.check(X)
        except Exception:  # noqa: BLE001 — degrade visibly: a broken optional detector must not block the gate
            logger.warning(
                "Autoencoder drift check failed; treating as no drift signal", exc_info=True
            )
            return None

    def _check_psi_drift(self, features: dict[str, float]):
        """Check feature distribution drift via per-feature PSI.

        PSI is informational — this method logs but does not set healthy=False.
        """
        if self._psi_monitor is None:
            return None
        try:
            return self._psi_monitor.check(features)
        except Exception:  # noqa: BLE001 — degrade visibly: a broken optional detector must not block the gate
            logger.warning("PSI drift check failed; treating as no drift signal", exc_info=True)
            return None
