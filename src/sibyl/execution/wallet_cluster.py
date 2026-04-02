"""Behavioral clustering for copy trading wallets.

Groups leader wallets into behavioral clusters based on observable
trading features (win rate, trade size, frequency, domain concentration,
holding period).  Uses StandardScaler + Ward-linkage agglomerative
clustering.

The cluster_concentration_discount() complements
LeaderCorrelationTracker.convergence_discount() — correlation measures
*outcome* similarity, while clustering measures *behavioral* similarity.
When active leaders cluster in the same behavioral group, the position
size is discounted to avoid style concentration risk.

Persistence: parquet for assignments, sidecar JSON for centroids.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from sibyl.domains.crypto.data.polymarket_wallet_monitor import WalletProfile

logger = logging.getLogger(__name__)


@dataclass
class WalletClusterConfig:
    """Configuration for wallet behavioral clustering."""

    n_clusters: int = 8
    linkage: str = "ward"
    feature_columns: tuple[str, ...] = (
        "win_rate",
        "avg_trade_size_usd",
        "trade_frequency_per_day",
        "domain_concentration",
        "avg_holding_period_hours",
    )
    data_path: Path = field(default_factory=lambda: Path("data/wallet_clusters.parquet"))


@dataclass
class WalletClusterResult:
    """Cluster assignment for a single wallet."""

    wallet: str
    cluster_id: int


@dataclass
class ClusterCentroid:
    """Centroid summary for a single cluster."""

    cluster_id: int
    n_members: int
    centroid: dict[str, float]  # feature_name -> mean value


class WalletClusterer:
    """Cluster wallet profiles by behavioral features.

    1. Extract feature vector per wallet from WalletProfile attributes.
    2. Standardize features (critical: avg_trade_size_usd ~1000s vs win_rate ~0.5).
    3. AgglomerativeClustering with Ward linkage.
    4. Persist assignments + centroids for downstream use.
    """

    def __init__(self, config: WalletClusterConfig | None = None) -> None:
        self.config = config or WalletClusterConfig()

    def fit(
        self, profiles: dict[str, WalletProfile]
    ) -> tuple[list[WalletClusterResult], list[ClusterCentroid]]:
        """Cluster wallet profiles by behavioral features.

        Uses StandardScaler + AgglomerativeClustering (Ward linkage).
        Returns cluster assignments and centroids.
        """
        from sklearn.cluster import AgglomerativeClustering
        from sklearn.preprocessing import StandardScaler

        wallets = list(profiles.keys())
        if len(wallets) < 2:
            # Can't cluster 0 or 1 wallets
            results = [WalletClusterResult(wallet=w, cluster_id=0) for w in wallets]
            centroids: list[ClusterCentroid] = []
            if wallets:
                p = profiles[wallets[0]]
                centroids = [
                    ClusterCentroid(
                        cluster_id=0,
                        n_members=1,
                        centroid={
                            col: getattr(p, col, 0.0)
                            for col in self.config.feature_columns
                        },
                    )
                ]
            return results, centroids

        # Build feature matrix
        feature_matrix = []
        for w in wallets:
            p = profiles[w]
            row = [getattr(p, col, 0.0) for col in self.config.feature_columns]
            feature_matrix.append(row)

        X = np.array(feature_matrix, dtype=np.float64)

        # Standardize features
        scaler = StandardScaler()
        X_scaled = scaler.fit_transform(X)

        # Cluster — cap n_clusters at wallet count
        n_clusters = min(self.config.n_clusters, len(wallets))
        clustering = AgglomerativeClustering(
            n_clusters=n_clusters,
            linkage=self.config.linkage,
        )
        labels = clustering.fit_predict(X_scaled)

        # Build results
        results = [
            WalletClusterResult(wallet=w, cluster_id=int(lbl))
            for w, lbl in zip(wallets, labels)
        ]

        # Compute centroids in original feature space (not scaled)
        centroids = []
        for cid in range(n_clusters):
            members = [i for i, lbl in enumerate(labels) if lbl == cid]
            if not members:
                continue
            centroid = {}
            for j, col in enumerate(self.config.feature_columns):
                centroid[col] = float(np.mean([X[i, j] for i in members]))
            centroids.append(
                ClusterCentroid(
                    cluster_id=cid,
                    n_members=len(members),
                    centroid=centroid,
                )
            )

        logger.info(
            "Clustered %d wallets into %d groups",
            len(wallets),
            len(centroids),
        )

        return results, centroids

    @staticmethod
    def cluster_concentration_discount(
        signal_wallet: str,
        active_wallets: list[str],
        cluster_assignments: dict[str, int],
    ) -> float:
        """Discount when active leaders cluster in same behavioral group.

        Formula: K_distinct_clusters / N_active_wallets, clamped to [0.5, 1.0].
        Complementary to LeaderCorrelationTracker.convergence_discount() which
        measures outcome correlation -- this measures behavioral similarity.
        """
        if not active_wallets:
            return 1.0

        # Only count wallets with known cluster assignments
        known = [w for w in active_wallets if w in cluster_assignments]
        if len(known) < 2:
            return 1.0

        clusters = set(cluster_assignments[w] for w in known)
        k = len(clusters)
        n = len(known)

        # 1.0 if all different clusters, 1/n if all same cluster
        discount = k / n
        return max(0.5, min(1.0, discount))

    def save(
        self,
        results: list[WalletClusterResult],
        centroids: list[ClusterCentroid],
    ) -> None:
        """Persist cluster assignments and centroids to parquet."""
        # Save assignments
        rows = [{"wallet": r.wallet, "cluster_id": r.cluster_id} for r in results]
        if rows:
            df = pd.DataFrame(rows)
            self.config.data_path.parent.mkdir(parents=True, exist_ok=True)
            df.to_parquet(self.config.data_path, index=False)

        # Save centroids as sidecar JSON
        centroid_path = self.config.data_path.with_suffix(".centroids.json")
        with open(centroid_path, "w") as f:
            json.dump(
                [
                    {
                        "cluster_id": c.cluster_id,
                        "n_members": c.n_members,
                        "centroid": c.centroid,
                    }
                    for c in centroids
                ],
                f,
                indent=2,
            )

        logger.info(
            "Saved %d cluster assignments + %d centroids",
            len(results),
            len(centroids),
        )

    def load(self) -> tuple[dict[str, int], list[ClusterCentroid]]:
        """Load cluster assignments and centroids from disk."""
        assignments: dict[str, int] = {}
        centroids: list[ClusterCentroid] = []

        if self.config.data_path.exists():
            df = pd.read_parquet(self.config.data_path)
            for _, row in df.iterrows():
                assignments[row["wallet"]] = int(row["cluster_id"])

        centroid_path = self.config.data_path.with_suffix(".centroids.json")
        if centroid_path.exists():
            with open(centroid_path) as f:
                data = json.load(f)
            centroids = [
                ClusterCentroid(
                    cluster_id=c["cluster_id"],
                    n_members=c["n_members"],
                    centroid=c["centroid"],
                )
                for c in data
            ]

        return assignments, centroids
