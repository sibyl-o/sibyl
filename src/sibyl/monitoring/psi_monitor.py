"""Per-feature Population Stability Index (PSI) drift monitoring.

PSI quantifies distribution shift between a reference (training) distribution
and a current (production) distribution:

    PSI = sum_i (actual_pct_i - expected_pct_i) * ln(actual_pct_i / expected_pct_i)

Standard interpretation:
    PSI < 0.10  → stable      (no significant shift)
    0.10-0.25   → moderate    (monitor closely)
    >= 0.25     → significant (alert — likely retraining required)

PSI monitoring is **informational only** — it logs warnings and populates
drift metadata but does NOT block signals. This is by design: PSI is a
population-level metric that only becomes meaningful with enough samples,
and an alert should prompt human review, not an automatic circuit-breaker.

Usage:
    monitor = FeaturePSIMonitor(n_bins=10)
    monitor.set_reference(X_train_df)  # Set reference from training data
    monitor.save_reference("models/crypto_v1/psi_reference.npz")

    # At inference time (streaming, single obs):
    result = monitor.check({"feat_a": 0.5, "feat_b": -0.2, ...})
    if result.is_drifting:
        logger.warning("PSI drift: %d features significant", result.n_significant)

    # Or batch:
    result = monitor.check_batch(current_window_df)
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# PSI thresholds (industry standard — Basel II lineage)
_PSI_STABLE = 0.10
_PSI_SIGNIFICANT = 0.25

# Tiny epsilon to avoid log(0) when a bin is empty in actual or expected
_EPSILON = 1e-8


@dataclass
class FeaturePSI:
    """PSI result for a single feature."""

    feature_name: str
    psi: float
    status: str  # "stable", "moderate", or "significant"
    n_bins: int


@dataclass
class PSIDriftResult:
    """Aggregate PSI drift result across all features.

    Attributes:
        feature_results: Per-feature PSI details.
        n_significant: Count of features with PSI >= 0.25.
        n_moderate: Count of features with 0.10 <= PSI < 0.25.
        is_drifting: True when n_significant >= alert_threshold.
        timestamp: ISO-format UTC timestamp of the check.
        buffer_size: Number of observations used for the current check.
            Zero if not enough samples have accumulated yet.
    """

    feature_results: list[FeaturePSI]
    n_significant: int
    n_moderate: int
    is_drifting: bool
    timestamp: str
    buffer_size: int = 0

    @property
    def n_stable(self) -> int:
        return len(self.feature_results) - self.n_significant - self.n_moderate

    def top_drifting(self, n: int = 5) -> list[FeaturePSI]:
        """Return the top-n features by PSI value (highest first)."""
        return sorted(self.feature_results, key=lambda f: f.psi, reverse=True)[:n]


class FeaturePSIMonitor:
    """Per-feature PSI drift monitoring against a reference distribution.

    Uses percentile-based (equal-frequency) binning so skewed features are
    handled gracefully — each bin covers approximately the same mass in the
    reference distribution.

    Single-observation streaming mode:
        Values are accumulated in a rolling deque. PSI is only computed once
        ``min_samples`` observations have been collected. Until then, every
        ``check()`` call returns a zero-PSI result with ``buffer_size=0``.

    Batch mode:
        Call ``check_batch(df)`` for a more accurate one-shot calculation
        on a window of observations. Recommended over streaming when you
        have access to a recent window.

    Args:
        n_bins: Number of percentile bins (default: 10 → deciles).
        stable_threshold: PSI below this → "stable" (default: 0.10).
        significant_threshold: PSI at or above this → "significant" (default: 0.25).
        alert_threshold: Alert when this many features are "significant"
            (default: 3). Set to 0 to always compute PSI but never set
            ``is_drifting = True``.
        min_samples: Minimum buffer size before streaming PSI is computed
            (default: 50).
        buffer_maxlen: Maximum rolling buffer length for streaming mode
            (default: 200).
    """

    def __init__(
        self,
        n_bins: int = 10,
        stable_threshold: float = _PSI_STABLE,
        significant_threshold: float = _PSI_SIGNIFICANT,
        alert_threshold: int = 3,
        min_samples: int = 50,
        buffer_maxlen: int = 200,
    ) -> None:
        if n_bins < 2:
            raise ValueError(f"n_bins must be >= 2, got {n_bins}")
        if not (0 < stable_threshold < significant_threshold <= 1):
            raise ValueError(
                f"Thresholds must satisfy 0 < stable < significant <= 1, "
                f"got stable={stable_threshold}, significant={significant_threshold}"
            )

        self.n_bins = n_bins
        self.stable_threshold = stable_threshold
        self.significant_threshold = significant_threshold
        self.alert_threshold = alert_threshold
        self.min_samples = min_samples

        # Reference distributions: feature_name → (bin_edges, expected_fractions)
        # bin_edges has shape (n_bins - 1,) — the interior cut points.
        # expected_fractions has shape (n_bins,) — sum to 1.0.
        self._bin_edges: dict[str, np.ndarray] = {}
        self._expected_fractions: dict[str, np.ndarray] = {}
        self._feature_names: list[str] = []

        # Rolling buffer for streaming mode: feature_name → deque of floats
        self._buffer: dict[str, deque] = {}
        self._buffer_maxlen = buffer_maxlen

    # ------------------------------------------------------------------
    # Reference fitting
    # ------------------------------------------------------------------

    def set_reference(
        self,
        X: dict[str, list[float]] | pd.DataFrame,
    ) -> None:
        """Set reference distribution from training data.

        Computes percentile-based bin edges and expected fractions per feature
        from X. Rows with NaN in a feature are excluded from that feature's
        bin computation.

        Args:
            X: Training data as a DataFrame or dict of feature_name → values.
        """
        if isinstance(X, pd.DataFrame):
            data: dict[str, np.ndarray] = {
                col: X[col].dropna().to_numpy(dtype=float) for col in X.columns
            }
        elif isinstance(X, dict):
            data = {
                k: np.asarray([v for v in vals if v is not None and not np.isnan(v)], dtype=float)
                for k, vals in X.items()
            }
        else:
            raise TypeError(f"X must be a DataFrame or dict, got {type(X)}")

        self._bin_edges = {}
        self._expected_fractions = {}
        self._feature_names = []

        for feat, vals in data.items():
            if len(vals) < self.n_bins:
                logger.debug(
                    "PSI: feature %r has only %d values (< n_bins=%d), skipping",
                    feat,
                    len(vals),
                    self.n_bins,
                )
                continue

            edges, fracs = self._compute_bin_edges(vals)
            self._bin_edges[feat] = edges
            self._expected_fractions[feat] = fracs
            self._feature_names.append(feat)

        # Reset streaming buffer for the new reference features
        self._buffer = {f: deque(maxlen=self._buffer_maxlen) for f in self._feature_names}

        logger.info(
            "PSI reference set: %d features, %d bins each",
            len(self._feature_names),
            self.n_bins,
        )

    def _compute_bin_edges(self, vals: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Compute percentile-based interior bin edges and expected fractions.

        Returns:
            edges: Interior cut-points, shape (n_bins - 1,).
            fracs: Expected fraction per bin in reference, shape (n_bins,).
                   Sums to 1.0 (small deviations due to ties or NaN removal).
        """
        # Percentile cut-points: 10th, 20th, ... , 90th for n_bins=10
        percentiles = np.linspace(0, 100, self.n_bins + 1)[1:-1]  # exclude 0 and 100
        raw_edges = np.percentile(vals, percentiles)

        # Deduplicate edges to handle constant / low-cardinality features.
        # After dedup we may have fewer bins, which is fine.
        edges = np.unique(raw_edges)

        # Count how many reference values fall in each bin
        counts = np.histogram(vals, bins=np.concatenate([[-np.inf], edges, [np.inf]]))[0]
        total = counts.sum()
        fracs = (counts + _EPSILON) / (total + _EPSILON * len(counts))
        # Re-normalise to exactly 1.0
        fracs = fracs / fracs.sum()
        return edges, fracs

    # ------------------------------------------------------------------
    # Streaming check (single observation)
    # ------------------------------------------------------------------

    def check(self, X: dict[str, float]) -> PSIDriftResult:
        """Accumulate a single observation and compute PSI if buffer is full.

        Until ``min_samples`` values have been buffered, returns a zero-PSI
        result (``buffer_size=0``) — PSI is statistically meaningless on a
        handful of points.

        Args:
            X: Current feature dict (single observation).

        Returns:
            PSIDriftResult. ``is_drifting`` is always False while buffer
            is below ``min_samples``.
        """
        if not self._feature_names:
            return self._empty_result(buffer_size=0)

        # Accumulate into buffer
        for feat in self._feature_names:
            if feat in X and X[feat] is not None and not np.isnan(X[feat]):
                self._buffer[feat].append(float(X[feat]))

        # Count how many features have enough data (use the minimum, so all
        # features are evaluated on an equally-sized window)
        min_buf = min(len(self._buffer[f]) for f in self._feature_names)

        if min_buf < self.min_samples:
            return self._empty_result(buffer_size=min_buf)

        # Build a DataFrame from the buffer and delegate to batch logic
        buf_data: dict[str, list[float] | np.ndarray] = {
            f: list(self._buffer[f]) for f in self._feature_names
        }
        return self._compute_psi_from_arrays(buf_data, buffer_size=min_buf)

    # ------------------------------------------------------------------
    # Batch check
    # ------------------------------------------------------------------

    def check_batch(self, X: pd.DataFrame | dict[str, list[float]]) -> PSIDriftResult:
        """Check a batch of observations against the reference distribution.

        More accurate than the streaming ``check()`` because PSI is computed
        directly on the full batch rather than a rolling buffer.

        Args:
            X: Batch data as a DataFrame or dict of feature_name → values.

        Returns:
            PSIDriftResult with per-feature PSI values.
        """
        if not self._feature_names:
            return self._empty_result(buffer_size=0)

        if isinstance(X, pd.DataFrame):
            data = {
                feat: X[feat].dropna().to_numpy(dtype=float)
                for feat in self._feature_names
                if feat in X.columns
            }
        elif isinstance(X, dict):
            data = {
                feat: np.asarray(
                    [v for v in X.get(feat, []) if v is not None and not np.isnan(v)],
                    dtype=float,
                )
                for feat in self._feature_names
            }
        else:
            raise TypeError(f"X must be a DataFrame or dict, got {type(X)}")

        n_obs = max((len(v) for v in data.values()), default=0)
        return self._compute_psi_from_arrays(data, buffer_size=n_obs)

    # ------------------------------------------------------------------
    # Core PSI computation
    # ------------------------------------------------------------------

    def _compute_psi_from_arrays(
        self,
        data: dict[str, list[float] | np.ndarray],
        buffer_size: int,
    ) -> PSIDriftResult:
        """Compute per-feature PSI from actual value arrays."""
        feature_results: list[FeaturePSI] = []
        n_significant = 0
        n_moderate = 0

        for feat in self._feature_names:
            vals = data.get(feat)
            if vals is None or len(vals) == 0:
                # No current data — report as stable (informational, not a blocker)
                feature_results.append(
                    FeaturePSI(
                        feature_name=feat,
                        psi=0.0,
                        status="stable",
                        n_bins=len(self._expected_fractions[feat]),
                    )
                )
                continue

            actual_arr = np.asarray(vals, dtype=float)
            actual_arr = actual_arr[~np.isnan(actual_arr)]

            if len(actual_arr) == 0:
                feature_results.append(
                    FeaturePSI(
                        feature_name=feat,
                        psi=0.0,
                        status="stable",
                        n_bins=len(self._expected_fractions[feat]),
                    )
                )
                continue

            psi_val = self._compute_feature_psi(
                feat,
                actual_arr,
                self._bin_edges[feat],
                self._expected_fractions[feat],
            )
            status = self._classify(psi_val)

            feature_results.append(
                FeaturePSI(
                    feature_name=feat,
                    psi=psi_val,
                    status=status,
                    n_bins=len(self._expected_fractions[feat]),
                )
            )

            if status == "significant":
                n_significant += 1
            elif status == "moderate":
                n_moderate += 1

        # Scale alert threshold with feature count: alert when >10% of features
        # exceed the significance threshold, with a minimum of alert_threshold (default 3).
        n_features = len(self._feature_names)
        pct_threshold = max(self.alert_threshold, int(n_features * 0.10) + 1)
        is_drifting = n_significant >= pct_threshold and self.alert_threshold > 0

        if is_drifting:
            top = sorted(feature_results, key=lambda f: f.psi, reverse=True)[:5]
            logger.warning(
                "PSI drift detected: %d/%d features significant (alert_threshold=%d). "
                "Top features: %s",
                n_significant,
                len(feature_results),
                self.alert_threshold,
                ", ".join(f"{r.feature_name}={r.psi:.3f}" for r in top),
            )
        elif n_moderate > 0:
            logger.info(
                "PSI moderate drift: %d features in moderate range (0.10-0.25)",
                n_moderate,
            )

        return PSIDriftResult(
            feature_results=feature_results,
            n_significant=n_significant,
            n_moderate=n_moderate,
            is_drifting=is_drifting,
            timestamp=datetime.now(UTC).isoformat(),
            buffer_size=buffer_size,
        )

    def _compute_feature_psi(
        self,
        feature_name: str,
        actual: np.ndarray,
        edges: np.ndarray,
        expected_fracs: np.ndarray,
    ) -> float:
        """Compute PSI for a single feature.

        Uses the same bin edges computed from the reference distribution.
        Adds epsilon to avoid log(0) on empty bins.
        """
        bins = np.concatenate([[-np.inf], edges, [np.inf]])
        actual_counts = np.histogram(actual, bins=bins)[0]
        total_actual = actual_counts.sum()

        if total_actual == 0:
            return 0.0

        actual_fracs = (actual_counts + _EPSILON) / (total_actual + _EPSILON * len(actual_counts))
        actual_fracs = actual_fracs / actual_fracs.sum()

        # PSI = sum( (A - E) * ln(A/E) )
        psi = float(np.sum((actual_fracs - expected_fracs) * np.log(actual_fracs / expected_fracs)))

        # Clamp to zero: numerical noise can produce tiny negatives
        return max(0.0, psi)

    def _classify(self, psi: float) -> str:
        """Classify a PSI value into stable / moderate / significant."""
        if psi < self.stable_threshold:
            return "stable"
        if psi < self.significant_threshold:
            return "moderate"
        return "significant"

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------

    def save_reference(self, path: str | Path) -> None:
        """Save reference distribution (bin edges + expected fractions) to .npz.

        The saved file can be loaded back via ``FeaturePSIMonitor.load_reference()``.

        Args:
            path: Destination path. The ``.npz`` extension is appended if absent.
        """
        if not self._feature_names:
            raise RuntimeError(
                "Cannot save: no reference distribution set. Call set_reference() first."
            )

        path = Path(path)
        feat_arr = np.array(self._feature_names)

        # Pad edges/fracs to a 2-D array (features × max_bins) because
        # deduplication may produce different edge counts per feature.
        max_edge_len = max(len(e) for e in self._bin_edges.values())
        max_frac_len = max(len(f) for f in self._expected_fractions.values())

        # Store as object arrays — numpy allows ragged via allow_pickle for object
        # But for clean portability (allow_pickle=False on load), we pad with NaN
        edges_padded = np.full((len(self._feature_names), max_edge_len), np.nan)
        fracs_padded = np.full((len(self._feature_names), max_frac_len), np.nan)
        edge_lens = np.zeros(len(self._feature_names), dtype=np.int32)
        frac_lens = np.zeros(len(self._feature_names), dtype=np.int32)

        for i, feat in enumerate(self._feature_names):
            e = self._bin_edges[feat]
            f = self._expected_fractions[feat]
            edges_padded[i, : len(e)] = e
            fracs_padded[i, : len(f)] = f
            edge_lens[i] = len(e)
            frac_lens[i] = len(f)

        np.savez(
            str(path),
            feature_names=feat_arr,
            edges_padded=edges_padded,
            fracs_padded=fracs_padded,
            edge_lens=edge_lens,
            frac_lens=frac_lens,
            params=np.array(
                [
                    self.n_bins,
                    self.stable_threshold,
                    self.significant_threshold,
                    float(self.alert_threshold),
                    float(self.min_samples),
                    float(self._buffer_maxlen),
                ]
            ),
        )
        logger.info("PSI reference saved to %s (%d features)", path, len(self._feature_names))

    @classmethod
    def load_reference(cls, path: str | Path) -> FeaturePSIMonitor:
        """Load a previously saved reference distribution.

        Args:
            path: Path to the .npz file saved by ``save_reference()``.

        Returns:
            A ``FeaturePSIMonitor`` with the reference distribution pre-loaded.
            The internal streaming buffer is initialised but empty.
        """
        data = np.load(str(path), allow_pickle=False)

        params = data["params"]
        monitor = cls(
            n_bins=int(params[0]),
            stable_threshold=float(params[1]),
            significant_threshold=float(params[2]),
            alert_threshold=int(params[3]),
            min_samples=int(params[4]),
            buffer_maxlen=int(params[5]),
        )

        feature_names: list[str] = list(data["feature_names"])
        edges_padded: np.ndarray = data["edges_padded"]
        fracs_padded: np.ndarray = data["fracs_padded"]
        edge_lens: np.ndarray = data["edge_lens"]
        frac_lens: np.ndarray = data["frac_lens"]

        monitor._feature_names = feature_names
        for i, feat in enumerate(feature_names):
            monitor._bin_edges[feat] = edges_padded[i, : edge_lens[i]].copy()
            monitor._expected_fractions[feat] = fracs_padded[i, : frac_lens[i]].copy()

        monitor._buffer = {f: deque(maxlen=monitor._buffer_maxlen) for f in feature_names}

        logger.info("PSI reference loaded from %s (%d features)", path, len(feature_names))
        return monitor

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _empty_result(self, buffer_size: int) -> PSIDriftResult:
        """Return an all-stable result used before reference is set or buffer fills."""
        return PSIDriftResult(
            feature_results=[],
            n_significant=0,
            n_moderate=0,
            is_drifting=False,
            timestamp=datetime.now(UTC).isoformat(),
            buffer_size=buffer_size,
        )

    @property
    def feature_names(self) -> list[str]:
        """Features for which a reference distribution is available."""
        return list(self._feature_names)

    @property
    def has_reference(self) -> bool:
        """True if ``set_reference()`` has been called and produced >= 1 feature."""
        return len(self._feature_names) > 0


# ── trainer/model B2 helpers ────────────────────────────────────────────────
# Shared write/read of a domain's drift reference, so the NFL/NHL/MLB/equities
# trainers and models reuse one code path instead of copying the inline blocks
# crypto shipped first. All fail-soft: a PSI failure never blocks training or
# prediction — drift monitoring is purely additive.


def save_psi_reference(
    output_dir: str | Path,
    train_df: pd.DataFrame,
    feature_names: list[str],
) -> None:
    """Fit + save a :class:`FeaturePSIMonitor` reference (roadmap B2 rollout).

    Writes ``<output_dir>/psi_reference.npz`` from the named feature columns
    present in ``train_df``. The next time the model ``load()``s, drift-aware
    Kelly de-levering activates (until then it is an exact no-op). Silently skips
    on any error so a PSI failure never blocks model saving.
    """
    try:
        available = [f for f in feature_names if f in train_df.columns]
        if not available:
            logger.debug("PSI reference: no feature columns in train_df, skipping")
            return
        monitor = FeaturePSIMonitor()
        monitor.set_reference(train_df[available])
        path = Path(output_dir) / "psi_reference.npz"
        monitor.save_reference(path)
        logger.info("PSI reference saved to %s (%d features)", path, len(available))
    except Exception:
        logger.warning("PSI reference save failed (non-critical), skipping", exc_info=True)


def load_psi_monitor(model_dir: str | Path) -> FeaturePSIMonitor | None:
    """Load ``<model_dir>/psi_reference.npz`` into a monitor, or ``None``.

    Fail-soft: returns ``None`` when the file is absent (the steady state until a
    domain's trainer writes one) or unreadable, so drift monitoring is opt-in and
    never blocks model loading.
    """
    try:
        path = Path(model_dir) / "psi_reference.npz"
        if not path.exists():
            return None
        return FeaturePSIMonitor.load_reference(str(path))
    except Exception:
        logger.warning("PSI reference load failed (drift disabled)", exc_info=True)
        return None
