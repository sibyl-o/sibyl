"""Pitch biomechanics feature extractor for MLB game prediction.

Computes pitch-type prediction features from biomechanical data:
release point clustering, velocity profiles, spin axis patterns,
pitch mix entropy, and tunneling scores.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

# Minimum pitches required for meaningful biomechanics features.
_MIN_PITCHES = 20


@dataclass(frozen=True)
class BiomechanicsConfig:
    """Configuration for biomechanics feature extraction."""

    n_clusters: int = 5
    lookback_pitches: int = 500
    release_point_dims: int = 3  # x, y, z
    kmeans_max_iter: int = 50


@dataclass
class PitchProfile:
    """Summary of a pitcher's biomechanical profile."""

    pitcher_id: str
    n_pitches: int
    release_cluster_entropy: float
    velocity_trend: float
    spin_axis_consistency: float
    pitch_mix_entropy: float
    tunneling_score: float


class BiomechanicsCalculator:
    """Extract biomechanical features from Statcast pitch-level data."""

    def __init__(self, config: BiomechanicsConfig | None = None) -> None:
        self._config = config or BiomechanicsConfig()

    def compute_release_clusters(self, release_points: np.ndarray) -> np.ndarray:
        """K-means clustering on release points (N x dims).

        Simple implementation: initialize centroids from evenly-spaced
        indices, iterate assignment + update. Returns cluster labels.
        """
        n = len(release_points)
        k = min(self._config.n_clusters, n)
        if k <= 0:
            return np.zeros(0, dtype=int)
        if k == 1 or n <= k:
            return np.zeros(n, dtype=int)

        # Initialize centroids from evenly-spaced indices
        indices = np.linspace(0, n - 1, k, dtype=int)
        centroids = release_points[indices].astype(float).copy()

        labels = np.zeros(n, dtype=int)
        for _ in range(self._config.kmeans_max_iter):
            # Assignment: each point to nearest centroid
            dists = np.array(
                [np.sum((release_points - c) ** 2, axis=1) for c in centroids]
            )  # (k, n)
            new_labels = np.argmin(dists, axis=0)

            if np.array_equal(new_labels, labels):
                break
            labels = new_labels

            # Update centroids
            for j in range(k):
                mask = labels == j
                if np.any(mask):
                    centroids[j] = release_points[mask].mean(axis=0)

        return labels

    def release_point_entropy(self, cluster_labels: np.ndarray) -> float:
        """Shannon entropy of cluster distribution.

        High entropy = inconsistent release point.
        """
        if len(cluster_labels) == 0:
            return 0.0
        _, counts = np.unique(cluster_labels, return_counts=True)
        probs = counts / counts.sum()
        return float(-np.sum(probs * np.log(probs + 1e-12)))

    def velocity_trend(self, velocities: np.ndarray) -> float:
        """Linear slope of velocity over time (pitch sequence).

        Negative = fatigue signal. Uses simple OLS.
        """
        n = len(velocities)
        if n < 2:
            return 0.0
        x_mean = (n - 1) / 2.0
        y_mean = float(np.mean(velocities))
        x = np.arange(n, dtype=float)
        num = float(np.sum((x - x_mean) * (velocities - y_mean)))
        den = float(np.sum((x - x_mean) ** 2))
        if den == 0:
            return 0.0
        return num / den

    def spin_axis_consistency(self, spin_axes: np.ndarray) -> float:
        """Circular consistency of spin axes (in degrees).

        Uses mean resultant length: R = |mean(exp(i*theta))| .
        Returns R in [0, 1] where 1 = perfectly consistent.
        """
        if len(spin_axes) == 0:
            return 0.0
        theta = np.radians(spin_axes)
        r = float(np.abs(np.mean(np.exp(1j * theta))))
        return r

    def pitch_mix_entropy(self, pitch_types: list[str]) -> float:
        """Normalized Shannon entropy of pitch type distribution.

        Returns [0, 1] where 0 = single type, 1 = uniform mix.
        """
        if not pitch_types:
            return 0.0
        unique, counts = np.unique(pitch_types, return_counts=True)
        n_types = len(unique)
        if n_types <= 1:
            return 0.0
        probs = counts / counts.sum()
        raw_entropy = float(-np.sum(probs * np.log(probs)))
        max_entropy = math.log(n_types)
        return raw_entropy / max_entropy if max_entropy > 0 else 0.0

    def tunneling_score(
        self, release_points: np.ndarray, pitch_types: list[str]
    ) -> float:
        """Measure how well different pitch types share release points.

        Higher = better tunneling (harder to read pitches).
        Compute: 1 - (between_cluster_variance / total_variance)
        for release points grouped by pitch type.
        """
        if len(release_points) < 2 or len(pitch_types) < 2:
            return 0.0

        types_arr = np.array(pitch_types)
        unique_types = np.unique(types_arr)
        if len(unique_types) <= 1:
            return 1.0  # Single pitch type = perfect "tunneling" trivially

        overall_mean = release_points.mean(axis=0)
        total_var = float(np.sum((release_points - overall_mean) ** 2))
        if total_var < 1e-12:
            return 1.0  # All identical release points

        between_var = 0.0
        for ptype in unique_types:
            mask = types_arr == ptype
            group = release_points[mask]
            group_mean = group.mean(axis=0)
            between_var += len(group) * float(
                np.sum((group_mean - overall_mean) ** 2)
            )

        ratio = between_var / total_var
        return float(max(0.0, min(1.0, 1.0 - ratio)))

    def extract_features(
        self, statcast_df: pd.DataFrame, pitcher_id: str
    ) -> dict[str, float | None]:
        """Extract biomechanics features from Statcast-style data.

        Expected columns: pitcher, release_pos_x, release_pos_z,
        release_speed, release_spin_rate, spin_axis, pitch_type.

        Returns dict with keys: release_entropy, velocity_trend,
        spin_consistency, pitch_mix_entropy, tunneling_score, n_pitches.
        Returns None values if insufficient data (< 20 pitches).
        """
        feature_names = [
            "release_entropy",
            "velocity_trend",
            "spin_consistency",
            "pitch_mix_entropy",
            "tunneling_score",
            "n_pitches",
        ]
        none_result: dict[str, float | None] = {k: None for k in feature_names}

        if statcast_df is None or statcast_df.empty:
            return none_result

        # Filter to this pitcher
        pdf = statcast_df[statcast_df["pitcher"] == pitcher_id]
        if len(pdf) < _MIN_PITCHES:
            return none_result

        # Limit to lookback window
        pdf = pdf.tail(self._config.lookback_pitches)

        # Extract arrays, dropping rows with missing values
        required_cols = [
            "release_pos_x",
            "release_pos_z",
            "release_speed",
            "spin_axis",
            "pitch_type",
        ]
        for col in required_cols:
            if col not in pdf.columns:
                return none_result

        clean = pdf.dropna(subset=required_cols)
        if len(clean) < _MIN_PITCHES:
            return none_result

        release_points = clean[["release_pos_x", "release_pos_z"]].values.astype(
            float
        )
        velocities = clean["release_speed"].values.astype(float)
        spin_axes = clean["spin_axis"].values.astype(float)
        pitch_types = clean["pitch_type"].tolist()

        # Compute features
        cluster_labels = self.compute_release_clusters(release_points)
        rel_entropy = self.release_point_entropy(cluster_labels)
        vel_trend = self.velocity_trend(velocities)
        spin_cons = self.spin_axis_consistency(spin_axes)
        mix_entropy = self.pitch_mix_entropy(pitch_types)
        tunnel = self.tunneling_score(release_points, pitch_types)

        return {
            "release_entropy": rel_entropy,
            "velocity_trend": vel_trend,
            "spin_consistency": spin_cons,
            "pitch_mix_entropy": mix_entropy,
            "tunneling_score": tunnel,
            "n_pitches": float(len(clean)),
        }
