"""Hierarchical Risk Parity portfolio allocation (Lopez de Prado 2016).

Numerically stable alternative to Black-Litterman for cross-domain capital
allocation.  Uses correlation-based hierarchical clustering followed by
recursive inverse-variance bisection -- no matrix inversion required.

Usage:
    allocator = HRPAllocator()
    result = allocator.allocate(returns_df)
    print(result.weights)  # {"crypto": 0.25, "nfl": 0.15, ...}
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
from scipy.cluster.hierarchy import linkage
from scipy.spatial.distance import squareform

logger = logging.getLogger(__name__)


@dataclass
class HRPConfig:
    """Configuration for HRP allocation."""

    domains: list[str] = field(
        default_factory=lambda: [
            "crypto",
            "nfl",
            "economics",
            "mlb",
            "nhl",
            "weather",
        ]
    )
    min_weight: float = 0.05
    max_weight: float = 0.60
    linkage_method: str = "single"
    min_history_days: int = 30
    # 7.2: IV-enhanced covariance
    use_iv_enhanced: bool = False
    # 7.3: HERC + Ledoit-Wolf
    method: str = "hrp"  # "hrp" or "herc"
    use_ledoit_wolf: bool = False
    # 7.4: Marchenko-Pastur denoising
    use_mp_denoising: bool = False


@dataclass(frozen=True)
class HRPResult:
    """Result of HRP allocation."""

    weights: dict[str, float]
    dendrogram_order: list[int]
    cluster_variances: dict[str, float]


class HRPAllocator:
    """Hierarchical Risk Parity allocator.

    Algorithm:
    1. Compute correlation distance matrix: d = sqrt((1 - corr) / 2)
    2. Hierarchical clustering via scipy linkage
    3. Quasi-diagonalize covariance using dendrogram leaf order
    4. Recursive bisection: at each branch, split weight inversely proportional
       to cluster variance
    5. Clip weights to [min_weight, max_weight] and normalize to sum=1.0
    """

    def __init__(self, config: HRPConfig | None = None) -> None:
        self._config = config or HRPConfig()

    def allocate(
        self,
        returns: pd.DataFrame,
        cov_override: np.ndarray | None = None,
    ) -> HRPResult:
        """Allocate weights across domains using HRP.

        Args:
            returns: DataFrame with domain names as columns, daily returns as rows.
                     Must have at least min_history_days rows.
            cov_override: Optional pre-computed covariance matrix (e.g.
                regime-adjusted). Must match the order of available domains.

        Returns:
            HRPResult with weights, dendrogram order, and cluster variances.

        Raises:
            ValueError: If insufficient history or columns don't match config.
        """
        if len(returns) < self._config.min_history_days:
            raise ValueError(
                f"Need >= {self._config.min_history_days} days of history, got {len(returns)}"
            )

        # Use only domains present in both config and data
        available = [d for d in self._config.domains if d in returns.columns]
        if len(available) < 2:
            raise ValueError(f"Need >= 2 domains in returns, found: {available}")

        ret = returns[available]

        # Use pre-computed covariance if provided (e.g. regime-adjusted)
        if cov_override is not None:
            cov = pd.DataFrame(cov_override, index=available, columns=available)
        elif self._config.use_ledoit_wolf:
            # 7.3: Ledoit-Wolf shrinkage
            cov_arr = self._ledoit_wolf_shrinkage(ret.values)
            cov = pd.DataFrame(cov_arr, index=available, columns=available)
        else:
            cov = ret.cov()

        # 7.4: Marchenko-Pastur denoising
        if self._config.use_mp_denoising:
            from sibyl.trading.covariance_denoising import denoise_covariance

            cov_arr = denoise_covariance(cov.values, n_observations=len(ret))
            cov = pd.DataFrame(cov_arr, index=available, columns=available)

        corr = ret.corr()
        # Fill NaN correlations (constant-return assets) with 0
        corr = corr.fillna(0.0)

        # Step 1: correlation distance
        dist = self._correlation_distance(corr.values)
        # Force symmetry (floating-point precision) and zero diagonal
        dist = (dist + dist.T) / 2
        np.fill_diagonal(dist, 0.0)

        # Step 2: hierarchical clustering
        condensed = squareform(dist)
        link = linkage(condensed, method=self._config.linkage_method)

        # Step 3: quasi-diagonalize
        sort_ix = self._get_quasi_diag(link)

        # Step 4: recursive bisection or HERC
        sorted_items = [available[i] for i in sort_ix]
        cov_sorted = cov.loc[sorted_items, sorted_items]

        if self._config.method == "herc":
            herc_weights = self._herc_allocate(cov_sorted.values, link)
            raw_weights = dict(zip(sorted_items, herc_weights))
        else:
            raw_weights = self._recursive_bisect(cov_sorted, sorted_items)

        # Step 5: clip and normalize
        weights = self._clip_weights(raw_weights)

        # Cluster variances for diagnostics
        cluster_vars = {d: float(cov.loc[d, d]) for d in available}

        return HRPResult(
            weights=weights,
            dendrogram_order=sort_ix,
            cluster_variances=cluster_vars,
        )

    @staticmethod
    def _correlation_distance(corr: np.ndarray) -> np.ndarray:
        """Convert correlation matrix to distance matrix.

        dist_ij = sqrt((1 - corr_ij) / 2), range [0, 1].
        """
        dist = np.sqrt((1.0 - corr) / 2.0)
        np.fill_diagonal(dist, 0.0)
        return dist

    @staticmethod
    def _get_quasi_diag(link: np.ndarray) -> list[int]:
        """Extract quasi-diagonal leaf order from linkage matrix.

        Walks the dendrogram tree to produce a leaf ordering that
        quasi-diagonalizes the covariance matrix.
        """
        n = int(link[-1, 3])  # Total number of items
        # Build a map: cluster_id -> [left, right]
        clusters: dict[int, list[int]] = {i: [i] for i in range(n)}
        for i, row in enumerate(link):
            left_id = int(row[0])
            right_id = int(row[1])
            new_id = n + i
            clusters[new_id] = clusters[left_id] + clusters[right_id]

        return clusters[n + len(link) - 1]

    @staticmethod
    def _recursive_bisect(
        cov: pd.DataFrame,
        items: list[str],
    ) -> dict[str, float]:
        """Recursive bisection using inverse variance at each node."""
        weights = pd.Series(1.0, index=items)
        cluster_items = [items]  # Start with all items in one cluster

        while cluster_items:
            next_round: list[list[str]] = []
            for subset in cluster_items:
                if len(subset) <= 1:
                    continue
                mid = len(subset) // 2
                left = subset[:mid]
                right = subset[mid:]

                left_var = HRPAllocator._cluster_var(cov, left)
                right_var = HRPAllocator._cluster_var(cov, right)

                # Inverse-variance allocation (guard against zero variance)
                left_inv = 1.0 / left_var if left_var > 1e-12 else 1e12
                right_inv = 1.0 / right_var if right_var > 1e-12 else 1e12
                total_inv = left_inv + right_inv
                alpha = left_inv / total_inv

                weights[left] *= alpha
                weights[right] *= 1.0 - alpha

                if len(left) > 1:
                    next_round.append(left)
                if len(right) > 1:
                    next_round.append(right)

            cluster_items = next_round

        return dict(weights)

    @staticmethod
    def _cluster_var(cov: pd.DataFrame, items: list[str]) -> float:
        """Compute variance of an equal-weight cluster.

        For items [A, B]: var = w' * Sigma * w where w = 1/n each.
        """
        sub_cov = cov.loc[items, items].values
        n = len(items)
        w = np.ones(n) / n
        return float(w @ sub_cov @ w)

    # -- 7.2: IV-enhanced covariance -----------------------------------------

    @staticmethod
    def _iv_enhanced_covariance(
        hist_cov: np.ndarray,
        implied_vols: dict[str, float],
        asset_names: list[str],
    ) -> np.ndarray:
        """Replace covariance diagonal with implied vol estimates."""
        hist_cov.shape[0]
        # Extract correlation from historical covariance
        std = np.sqrt(np.diag(hist_cov))
        std[std < 1e-10] = 1e-10
        corr = hist_cov / np.outer(std, std)
        np.fill_diagonal(corr, 1.0)
        # Build IV diagonal
        iv_std = np.array([implied_vols.get(name, std[i]) for i, name in enumerate(asset_names)])
        # Reconstruct: D @ C @ D
        return np.outer(iv_std, iv_std) * corr  # type: ignore[no-any-return]

    # -- 7.3: Ledoit-Wolf shrinkage + HERC -----------------------------------

    def _ledoit_wolf_shrinkage(self, returns: np.ndarray) -> np.ndarray:
        """Apply Ledoit-Wolf shrinkage to covariance matrix."""
        from sklearn.covariance import LedoitWolf

        lw = LedoitWolf().fit(returns)
        return lw.covariance_  # type: ignore[no-any-return]

    def _herc_allocate(self, cov: np.ndarray, link: np.ndarray) -> np.ndarray:
        """HERC: recurse into actual clusters instead of bisection."""
        from scipy.cluster.hierarchy import fcluster

        n = cov.shape[0]
        # Use fcluster to get actual cluster assignments
        labels = fcluster(link, t=2, criterion="maxclust")
        weights = np.ones(n) / n

        # Get inverse variance per asset within each cluster
        inv_var = 1.0 / np.diag(cov)
        inv_var = np.clip(inv_var, 1e-10, None)

        unique_clusters = np.unique(labels)
        cluster_weights = np.zeros(len(unique_clusters))

        for i, c in enumerate(unique_clusters):
            mask = labels == c
            cluster_var = np.mean(np.diag(cov)[mask])
            cluster_weights[i] = 1.0 / max(cluster_var, 1e-10)

        cluster_weights /= cluster_weights.sum()

        for i, c in enumerate(unique_clusters):
            mask = labels == c
            within = inv_var[mask]
            within /= within.sum()
            weights[mask] = cluster_weights[i] * within

        return weights  # type: ignore[no-any-return]

    def _clip_weights(self, weights: dict[str, float]) -> dict[str, float]:
        """Clip weights to [min_weight, max_weight] and renormalize to 1.0."""
        clipped = {
            k: max(self._config.min_weight, min(self._config.max_weight, v))
            for k, v in weights.items()
        }
        total = sum(clipped.values())
        if total > 0:
            clipped = {k: v / total for k, v in clipped.items()}
        return clipped
