"""Cluster-based Mean Decrease in Accuracy (cMDA) feature selector.

Standard MDA/SHAP is unstable across random seeds. cMDA clusters
correlated features, then permutes entire clusters to measure importance.
Rankings are stable across seeds ("almost never change" under 100 seeds).

Reference: Ernie Chan #7 — cMDA AUC 0.779 vs MDA 0.716.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class ClusterMDAConfig:
    """Configuration for cluster-based MDA selection."""

    n_clusters: int = 10
    n_permutations: int = 5
    random_state: int = 42


@dataclass
class ClusterMDAResult:
    """Result of cluster-based MDA feature selection."""

    cluster_labels: np.ndarray
    cluster_importances: dict[int, float]
    selected_features: list[str]
    baseline_auc: float


class ClusterMDASelector:
    """Cluster-based MDA feature selector.

    1. Cluster features by correlation (AgglomerativeClustering).
    2. For each cluster: permute ALL features simultaneously, measure AUC drop.
    3. Rank clusters by importance (AUC drop).
    4. Select features from top-K clusters.
    """

    def __init__(self, config: ClusterMDAConfig | None = None) -> None:
        self._config = config or ClusterMDAConfig()

    def select(
        self,
        X: np.ndarray,
        y: np.ndarray,
        feature_names: list[str],
        max_features: int = 30,
    ) -> list[str]:
        """Select top features via cMDA.

        Args:
            X: (N, P) feature matrix.
            y: (N,) binary target.
            feature_names: P feature names.
            max_features: Maximum features to return.

        Returns:
            Selected feature names sorted by cluster importance.
        """
        result = self.fit(X, y, feature_names)

        # Return up to max_features from result
        return result.selected_features[:max_features]

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        feature_names: list[str],
    ) -> ClusterMDAResult:
        """Fit cMDA and compute cluster importances."""
        from sklearn.cluster import AgglomerativeClustering

        n_features = X.shape[1]
        n_clusters = min(self._config.n_clusters, n_features)

        # Correlation-based distance matrix
        corr = np.corrcoef(X.T)
        corr = np.nan_to_num(corr, nan=0.0)
        distance = np.sqrt(0.5 * (1.0 - corr))
        np.fill_diagonal(distance, 0.0)

        # Cluster features
        clustering = AgglomerativeClustering(
            n_clusters=n_clusters,
            metric="precomputed",
            linkage="average",
        )
        labels = clustering.fit_predict(distance)

        # Baseline AUC
        baseline = self._eval_auc(X, y)

        # Measure importance per cluster
        rng = np.random.default_rng(self._config.random_state)
        importances: dict[int, float] = {}

        for cluster_id in range(n_clusters):
            cluster_mask = labels == cluster_id
            if not cluster_mask.any():
                importances[cluster_id] = 0.0
                continue

            drops = []
            for _ in range(self._config.n_permutations):
                X_perm = X.copy()
                # Permute all features in this cluster simultaneously
                perm_idx = rng.permutation(X.shape[0])
                X_perm[:, cluster_mask] = X_perm[perm_idx][:, cluster_mask]
                perm_auc = self._eval_auc(X_perm, y)
                drops.append(baseline - perm_auc)

            importances[cluster_id] = float(np.mean(drops))

        # Select features from top clusters by importance
        sorted_clusters = sorted(
            importances.keys(),
            key=lambda c: importances[c],
            reverse=True,
        )
        selected: list[str] = []
        for cluster_id in sorted_clusters:
            cluster_features = [
                feature_names[i] for i in range(n_features) if labels[i] == cluster_id
            ]
            selected.extend(cluster_features)

        logger.info(
            "cMDA: baseline AUC=%.4f, %d clusters, %d features selected",
            baseline,
            n_clusters,
            len(selected),
        )

        return ClusterMDAResult(
            cluster_labels=labels,
            cluster_importances=importances,
            selected_features=selected,
            baseline_auc=baseline,
        )

    @staticmethod
    def _eval_auc(X: np.ndarray, y: np.ndarray) -> float:
        """Evaluate AUC using a quick XGBoost model."""
        try:
            import xgboost as xgb
            from sklearn.model_selection import cross_val_score

            model = xgb.XGBClassifier(
                n_estimators=50,
                max_depth=3,
                use_label_encoder=False,
                eval_metric="logloss",
                verbosity=0,
            )
            scores = cross_val_score(
                model,
                X,
                y,
                cv=3,
                scoring="roc_auc",
            )
            return float(scores.mean())
        except Exception:
            return 0.5
