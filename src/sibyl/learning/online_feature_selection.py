"""Online feature selection via per-feature ADWIN importance drift detection.

Monitors SHAP-based feature importance streams using River's ADWIN algorithm.
When a feature's importance drifts downward AND stays below a minimum threshold
for a configurable number of settlements, it is "retired" (informational only).

This is a SettlementBus subscriber: ``on_settlement()`` increments the internal
settlement counter and evaluates retirement candidates. On retirement, the
selector publishes a ``drift_detected`` anomaly event through the module-level
``AnomalyToTicketSubscriber`` (when registered via
``learning.anomaly_to_ticket.set_subscriber``) so the research_queue picks up a
HYPOTHESIS ticket per retired feature.

**v1 is informational only** -- the ``feature_mask`` and ``retired_features``
properties are exposed for monitoring but do NOT auto-remove features from the
model input (doing so would crash models expecting a fixed feature shape).

Usage:
    from sibyl.learning.online_feature_selection import (
        OnlineFeatureSelector,
        OnlineFeatureSelectorConfig,
    )

    selector = OnlineFeatureSelector()
    selector.update_shap_values(shap_array, feature_names)
    settlement_bus.subscribe(selector)

    # After settlements ...
    if selector.retired_features:
        logger.info("Retired features: %s", selector.retired_features)
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
from river.drift import ADWIN

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


@dataclass
class OnlineFeatureSelectorConfig:
    """Configuration for online feature selection."""

    # ADWIN sensitivity -- lower = more sensitive to drift
    delta: float = 0.002
    # Minimum SHAP observations before evaluating drift
    shap_window: int = 50
    # Features with mean |SHAP| below this are retirement candidates
    min_importance_threshold: float = 0.001
    # Number of settlements that must pass with drift + low importance
    # before a feature is actually retired
    retirement_cooldown_settlements: int = 20

    def __post_init__(self) -> None:
        if self.delta <= 0:
            raise ValueError(f"delta must be > 0, got {self.delta}")
        if self.shap_window < 1:
            raise ValueError(f"shap_window must be >= 1, got {self.shap_window}")
        if self.min_importance_threshold < 0:
            raise ValueError(
                f"min_importance_threshold must be >= 0, got {self.min_importance_threshold}"
            )
        if self.retirement_cooldown_settlements < 0:
            raise ValueError(
                f"retirement_cooldown_settlements must be >= 0, "
                f"got {self.retirement_cooldown_settlements}"
            )


class OnlineFeatureSelector:
    """ADWIN-based online feature importance drift detector.

    Maintains a per-feature ADWIN stream fed with ``|SHAP|`` values.
    When ADWIN detects a distributional shift (importance drift) AND the
    running mean importance is below ``min_importance_threshold`` AND this
    persists for ``retirement_cooldown_settlements`` settlements, the feature
    is marked as retired.

    Implements the ``SettlementSubscriber`` protocol for SettlementBus.
    """

    def __init__(self, config: OnlineFeatureSelectorConfig | None = None) -> None:
        self._config = config or OnlineFeatureSelectorConfig()
        # Per-feature ADWIN drift detectors
        self._adwin_streams: dict[str, ADWIN] = {}
        # Running sum / count for mean importance (avoids full history storage)
        self._importance_sum: dict[str, float] = {}
        self._observation_counts: dict[str, int] = {}
        # Settlement count when drift was first detected for a feature
        self._drift_detected_at: dict[str, int] = {}
        # Monotonically increasing settlement counter
        self._settlement_count: int = 0
        # Retired features (once retired, stays retired)
        self._retired: set[str] = set()
        # All feature names we've ever seen (ordered by first appearance)
        self._all_features: list[str] = []
        self._feature_index: dict[str, int] = {}

    # -- Public API: SHAP value ingestion ------------------------------------

    def update_shap_values(
        self,
        shap_values: np.ndarray,
        feature_names: list[str],
    ) -> None:
        """Ingest a batch of SHAP values (one row per sample, one col per feature).

        For a single prediction, pass a 1-D array or a (1, n_features) 2-D array.

        Args:
            shap_values: Array of shape ``(n_samples, n_features)`` or ``(n_features,)``.
            feature_names: Feature name per column, same order as shap_values columns.
        """
        arr = np.asarray(shap_values, dtype=float)

        # Normalize to 2-D
        if arr.ndim == 1:
            arr = arr.reshape(1, -1)
        if arr.ndim != 2:
            raise ValueError(f"shap_values must be 1-D or 2-D, got {arr.ndim}-D")
        if arr.shape[1] != len(feature_names):
            raise ValueError(
                f"shap_values has {arr.shape[1]} columns but "
                f"{len(feature_names)} feature_names were given"
            )

        # Register any new features
        for fname in feature_names:
            if fname not in self._feature_index:
                self._feature_index[fname] = len(self._all_features)
                self._all_features.append(fname)

        # Feed |SHAP| into per-feature ADWIN streams
        for col_idx, fname in enumerate(feature_names):
            if fname in self._retired:
                continue  # Already retired, skip updates

            # Lazily create ADWIN stream
            if fname not in self._adwin_streams:
                self._adwin_streams[fname] = ADWIN(delta=self._config.delta)
                self._importance_sum[fname] = 0.0
                self._observation_counts[fname] = 0

            adwin = self._adwin_streams[fname]
            for row_idx in range(arr.shape[0]):
                val = float(abs(arr[row_idx, col_idx]))
                adwin.update(val)
                self._importance_sum[fname] += val
                self._observation_counts[fname] += 1

                # Track first drift detection
                if adwin.drift_detected and fname not in self._drift_detected_at:
                    self._drift_detected_at[fname] = self._settlement_count
                    logger.info(
                        "ADWIN drift detected for feature '%s' (observation #%d, settlement #%d)",
                        fname,
                        self._observation_counts[fname],
                        self._settlement_count,
                    )

    # -- SettlementSubscriber protocol ---------------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        """Process a settlement event -- increment counter and evaluate retirements."""
        self._settlement_count += 1
        self._evaluate_retirements(domain=getattr(event, "domain", None))

    # -- Properties ----------------------------------------------------------

    @property
    def feature_mask(self) -> np.ndarray | None:
        """Boolean mask over all known features: True=keep, False=retired.

        Returns None if no features have been retired (avoids unnecessary masking).
        """
        if not self._retired or not self._all_features:
            return None
        mask = np.ones(len(self._all_features), dtype=bool)
        for fname in self._retired:
            idx = self._feature_index.get(fname)
            if idx is not None:
                mask[idx] = False
        return mask

    @property
    def retired_features(self) -> frozenset[str]:
        """Set of feature names that have been retired (immutable view)."""
        return frozenset(self._retired)

    @property
    def settlement_count(self) -> int:
        """Number of settlement events processed."""
        return self._settlement_count

    @property
    def n_features(self) -> int:
        """Total number of features tracked."""
        return len(self._all_features)

    @property
    def n_retired(self) -> int:
        """Number of retired features."""
        return len(self._retired)

    # -- Diagnostics ---------------------------------------------------------

    def mean_importance(self, feature_name: str) -> float | None:
        """Return running mean |SHAP| for a feature, or None if unseen."""
        count = self._observation_counts.get(feature_name, 0)
        if count == 0:
            return None
        return self._importance_sum[feature_name] / count

    def is_drift_candidate(self, feature_name: str) -> bool:
        """True if feature has had drift detected but not yet retired."""
        return feature_name in self._drift_detected_at and feature_name not in self._retired

    def status(self) -> dict[str, object]:
        """Return a diagnostic summary dict."""
        return {
            "n_features": self.n_features,
            "n_retired": self.n_retired,
            "settlement_count": self._settlement_count,
            "drift_candidates": sorted(
                f for f in self._drift_detected_at if f not in self._retired
            ),
            "retired": sorted(self._retired),
        }

    # -- Persistence ---------------------------------------------------------

    def save(self, path: Path) -> None:
        """Save selector state to JSON (lightweight -- excludes ADWIN internals)."""
        data = {
            "config": asdict(self._config),
            "settlement_count": self._settlement_count,
            "retired": sorted(self._retired),
            "all_features": self._all_features,
            "importance_sum": self._importance_sum,
            "observation_counts": self._observation_counts,
            "drift_detected_at": self._drift_detected_at,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> OnlineFeatureSelector:
        """Load selector state from JSON.

        Note: ADWIN internal state is NOT restored (streams restart fresh).
        Retirement decisions already made are preserved.
        """
        data = json.loads(path.read_text())
        config = OnlineFeatureSelectorConfig(**data["config"])
        selector = cls(config=config)
        selector._settlement_count = data["settlement_count"]
        selector._retired = set(data["retired"])
        selector._all_features = data["all_features"]
        selector._feature_index = {f: i for i, f in enumerate(data["all_features"])}
        selector._importance_sum = {k: float(v) for k, v in data["importance_sum"].items()}
        selector._observation_counts = {k: int(v) for k, v in data["observation_counts"].items()}
        selector._drift_detected_at = {k: int(v) for k, v in data["drift_detected_at"].items()}
        return selector

    # -- Internal ------------------------------------------------------------

    def _evaluate_retirements(self, *, domain: str | None = None) -> None:
        """Check all drift candidates and retire features that meet criteria.

        ``domain`` (when provided by the settlement event) is forwarded
        to the anomaly publish payload so HYPOTHESIS tickets carry it.
        """
        cfg = self._config
        newly_retired: list[tuple[str, float]] = []  # (fname, mean_imp)

        for fname, drift_at in list(self._drift_detected_at.items()):
            if fname in self._retired:
                continue

            # Criterion 1: Enough observations
            count = self._observation_counts.get(fname, 0)
            if count < cfg.shap_window:
                continue

            # Criterion 2: Mean importance below threshold
            mean_imp = self._importance_sum.get(fname, 0.0) / max(count, 1)
            if mean_imp >= cfg.min_importance_threshold:
                # Importance recovered -- clear drift marker
                del self._drift_detected_at[fname]
                logger.debug(
                    "Feature '%s' importance recovered (mean=%.6f >= threshold=%.6f), "
                    "clearing drift marker",
                    fname,
                    mean_imp,
                    cfg.min_importance_threshold,
                )
                continue

            # Criterion 3: Cooldown elapsed since drift detection
            settlements_since_drift = self._settlement_count - drift_at
            if settlements_since_drift < cfg.retirement_cooldown_settlements:
                continue

            # All criteria met -- retire
            self._retired.add(fname)
            newly_retired.append((fname, mean_imp))
            logger.warning(
                "RETIRED feature '%s': mean_importance=%.6f < threshold=%.6f, "
                "drift persisted for %d settlements (cooldown=%d)",
                fname,
                mean_imp,
                cfg.min_importance_threshold,
                settlements_since_drift,
                cfg.retirement_cooldown_settlements,
            )

        if newly_retired:
            logger.info(
                "Online feature selection: %d feature(s) retired this cycle: %s "
                "(total retired: %d/%d)",
                len(newly_retired),
                [fn for fn, _ in newly_retired],
                len(self._retired),
                len(self._all_features),
            )
            self._publish_retirements(newly_retired, domain=domain)

    def _publish_retirements(
        self,
        retired: list[tuple[str, float]],
        *,
        domain: str | None,
    ) -> None:
        """Publish one ``drift_detected`` anomaly per newly retired feature.

        Best-effort. If no AnomalyToTicketSubscriber is registered, or
        domain is unavailable, the publish is silently skipped — the
        router requires both ``domain`` and ``feature`` to be non-empty.
        Subscriber dedup window keeps repeated retirement signals from
        flooding the queue.
        """
        if not domain:
            return  # router would drop these; don't waste a turn
        try:
            from sibyl.learning.anomaly_to_ticket import get_subscriber
        except Exception:
            return
        subscriber = get_subscriber()
        if subscriber is None:
            return
        for fname, mean_imp in retired:
            # ADR-021 P0-F (real drift→ticket, no fabricated number): retirement
            # is driven by SHAP-importance decay over a multi-criteria cooldown,
            # NOT by a population-stability computation, so we have NO real PSI to
            # report. The previous hardcoded psi=0.31 existed only to clear the
            # anomaly_router's `psi > 0.3` gate and lied about drift severity. We
            # emit no PSI (psi=None) and instead carry the REAL signal: a
            # confirmed retirement (`drift_confirmed=True`) plus the measured
            # `mean_importance` for observability. `drift_route` gates a ticket on
            # `drift_confirmed` when no numeric PSI is present, so a genuine
            # retirement fires a HYPOTHESIS ticket again — without the lie.
            # severity="unknown" is honest: magnitude unquantified, router decides.
            payload = {
                "domain": domain,
                "feature": fname,
                "psi": None,  # honest: no PSI measured for importance-decay retirement
                "drift_confirmed": True,  # REAL signal: multi-criteria retirement confirmed
                "severity": "unknown",  # magnitude unquantified; router decides ticket policy
                "mean_importance": mean_imp,
                "origin": "online_feature_retirement",
            }
            try:
                subscriber.handle("drift_detected", payload)
            except Exception:
                logger.debug("anomaly publish failed for feature %s", fname, exc_info=True)


# ── Module singleton (P3E) ───────────────────────────────────────────
#
# Mirrors the AnomalyToTicketSubscriber.set_subscriber/get_subscriber
# pattern (sibyl/learning/anomaly_to_ticket.py). Lets per-domain
# prediction paths feed the running selector without dependency-injecting
# it through every model.predict() call:
#
#   from sibyl.learning.online_feature_selection import get_online_selector
#   selector = get_online_selector()
#   if selector is not None:
#       selector.update_shap_values(importances, feature_names)
#
# The factory wires this when --online-feature-selection is enabled in
# config; tests can use set_online_selector(None) to clear, or
# reset_online_selector() to drop entirely between runs.

_SELECTOR: OnlineFeatureSelector | None = None


def get_online_selector() -> OnlineFeatureSelector | None:
    """Return the registered selector singleton, or None if unwired."""
    return _SELECTOR


def set_online_selector(s: OnlineFeatureSelector | None) -> None:
    """Register (or clear) the process-wide selector singleton."""
    global _SELECTOR  # noqa: PLW0603
    _SELECTOR = s


def reset_online_selector() -> None:
    """Drop the singleton (test-only)."""
    global _SELECTOR  # noqa: PLW0603
    _SELECTOR = None
