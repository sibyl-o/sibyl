"""Causal-regime portfolio allocator for equities.

Combines PC algorithm causal graph discovery with regime-aware allocation.
Assets identified as causal parents of the target receive higher weight
(causal shrinkage), while detected regimes modulate overall risk posture.

The causal graph is discovered via the PC algorithm (Spirtes, Glymour &
Scheines 2000) using partial correlation with Fisher z-transform for
conditional independence testing.  Regime detection uses simple
centroid-based clustering on return/volatility features, keeping the module
self-contained (no HMM dependency).

References:
    Spirtes, P., Glymour, C. & Scheines, R. (2000). *Causation,
    Prediction, and Search*. MIT Press.
    DeMiguel, Garlappi & Uppal (2009). Optimal Versus Naive
    Diversification. *RFS*.
"""

from __future__ import annotations

import itertools
import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import scipy.stats

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration & result dataclasses
# ---------------------------------------------------------------------------

REGIME_NAMES = ("normal", "stress", "expansion")


@dataclass(frozen=True)
class CausalRegimeConfig:
    """Configuration for causal-regime portfolio allocation.

    Attributes:
        pc_alpha: Significance threshold for PC algorithm CI tests.
        max_parents: Maximum conditioning set size for CI tests.
        n_regimes: Number of regimes for centroid clustering.
        min_regime_obs: Minimum observations per regime for valid fit.
        portfolio_method: ``"causal_shrink"`` (default) or ``"equal_weight"``.
        shrinkage_strength: How aggressively to shrink non-causal assets
            toward zero.  Higher values = more aggressive.
    """

    pc_alpha: float = 0.05
    max_parents: int = 5
    n_regimes: int = 3
    min_regime_obs: int = 50
    portfolio_method: str = "causal_shrink"
    shrinkage_strength: float = 0.5


@dataclass
class CausalRegimeResult:
    """Result of causal-regime allocation.

    Attributes:
        dag_edges: Directed edges discovered by the PC algorithm.
        regime: Name of the detected regime (``"normal"``, ``"stress"``,
            or ``"expansion"``).
        regime_probs: Probability (proximity-based) for each regime.
        weights: Asset name -> portfolio weight mapping (sums to 1.0).
        causal_drivers: Assets with a directed edge to the target.
        n_observations: Number of observations used for fitting.
    """

    dag_edges: list[tuple[str, str]] = field(default_factory=list)
    regime: str = "normal"
    regime_probs: dict[str, float] = field(default_factory=dict)
    weights: dict[str, float] = field(default_factory=dict)
    causal_drivers: list[str] = field(default_factory=list)
    n_observations: int = 0


# ---------------------------------------------------------------------------
# Helper functions (PC algorithm primitives)
# ---------------------------------------------------------------------------


def _partial_correlation(
    data: np.ndarray, i: int, j: int, cond: list[int]
) -> float:
    """Partial correlation between columns *i* and *j* given *cond*."""
    idx = [i, j, *cond]
    sub = data[:, idx]
    cov = np.cov(sub, rowvar=False)
    if cov.ndim == 0:
        return 0.0
    det = np.linalg.det(cov)
    if abs(det) < 1e-15:
        if len(cond) == 0:
            si, sj = np.std(data[:, i]), np.std(data[:, j])
            if si < 1e-15 or sj < 1e-15:
                return 0.0
            return float(np.corrcoef(data[:, i], data[:, j])[0, 1])
        return 0.0
    try:
        prec = np.linalg.inv(cov)
    except np.linalg.LinAlgError:
        return 0.0
    denom = np.sqrt(abs(prec[0, 0] * prec[1, 1]))
    if denom < 1e-15:
        return 0.0
    return float(np.clip(-prec[0, 1] / denom, -1.0, 1.0))


def _fisher_z_test(rho: float, n: int, cond_size: int) -> float:
    """Fisher z-transform test for partial correlation significance."""
    dof = n - cond_size - 3
    if dof <= 0:
        return 1.0
    rho_c = np.clip(rho, -0.9999, 0.9999)
    z = 0.5 * np.log((1.0 + rho_c) / (1.0 - rho_c))
    z_stat = abs(z) * np.sqrt(dof)
    return float(2.0 * (1.0 - scipy.stats.norm.cdf(z_stat)))


# ---------------------------------------------------------------------------
# Main allocator
# ---------------------------------------------------------------------------


class CausalRegimeAllocator:
    """Portfolio allocator combining PC-algorithm DAG discovery with regime detection.

    Workflow:
        1. ``fit()`` — learn DAG and regime centroids from historical returns.
        2. ``allocate()`` — given per-asset scores and a regime, produce
           regime-aware, causally-shrunk weights.

    The DAG identifies which assets causally drive the target (e.g. market
    return). Causal parents receive higher allocation; non-causal assets
    are shrunk toward zero by ``shrinkage_strength``.

    Regime detection uses K-Means-style centroid clustering on two features:
    mean return and rolling volatility of the most recent window.
    """

    def __init__(self, config: CausalRegimeConfig | None = None) -> None:
        self._config = config or CausalRegimeConfig()
        self._fitted = False
        self._dag_edges: list[tuple[str, str]] = []
        self._causal_parents: list[str] = []
        self._var_names: list[str] = []
        # Regime centroids: (n_regimes, 2) — [mean_return, volatility]
        self._centroids: np.ndarray | None = None
        self._regime_names: list[str] = []

    @property
    def config(self) -> CausalRegimeConfig:
        return self._config

    @property
    def fitted(self) -> bool:
        return self._fitted

    # ------------------------------------------------------------------
    # Fitting
    # ------------------------------------------------------------------

    def fit(
        self,
        returns_df: pd.DataFrame,
        regime_labels: np.ndarray | None = None,
    ) -> None:
        """Fit DAG and regime centroids on historical data.

        Parameters
        ----------
        returns_df : pd.DataFrame
            Columns = asset names, rows = time periods.  The **last column**
            is treated as the target variable (e.g. market return).
        regime_labels : np.ndarray | None
            Pre-computed integer regime labels (0..n_regimes-1) per row.
            If ``None``, regimes are discovered via centroid clustering.
        """
        if returns_df.empty:
            raise ValueError("returns_df must not be empty")
        n_obs, n_vars = returns_df.shape
        if n_vars < 2:
            raise ValueError("Need at least 2 columns (assets + target)")

        self._var_names = list(returns_df.columns)
        data = returns_df.values.astype(float)

        # --- DAG discovery ---
        self._dag_edges = self.discover_dag(data, self._var_names)
        target = self._var_names[-1]
        self._causal_parents = [
            src for src, dst in self._dag_edges if dst == target
        ]
        # Also check reverse direction for undirected edges stored as (target, src)
        for src, dst in self._dag_edges:
            if src == target and dst not in self._causal_parents:
                self._causal_parents.append(dst)

        # --- Regime clustering ---
        self._fit_regimes(data, regime_labels)

        self._fitted = True
        logger.info(
            "CausalRegimeAllocator fit: %d obs, %d vars, %d DAG edges, "
            "%d causal parents of '%s'",
            n_obs,
            n_vars,
            len(self._dag_edges),
            len(self._causal_parents),
            target,
        )

    # ------------------------------------------------------------------
    # DAG discovery (PC algorithm)
    # ------------------------------------------------------------------

    def discover_dag(
        self, data: np.ndarray, var_names: list[str]
    ) -> list[tuple[str, str]]:
        """Discover a DAG from data using the PC algorithm.

        Parameters
        ----------
        data : np.ndarray
            (n_samples, n_vars) observation matrix.
        var_names : list[str]
            Variable names matching columns of *data*.

        Returns
        -------
        list[tuple[str, str]]
            Directed edges as ``(source, destination)`` name pairs.
        """
        n_samples, n_vars = data.shape
        if n_samples < 4 or n_vars < 2:
            return []

        alpha = self._config.pc_alpha
        max_cond = min(self._config.max_parents, n_vars - 2)

        # Phase 1: skeleton (complete graph, remove CI edges)
        adj = np.ones((n_vars, n_vars), dtype=int)
        np.fill_diagonal(adj, 0)
        sep_sets: dict[tuple[int, int], set[int]] = {}

        for cond_size in range(max_cond + 1):
            for i in range(n_vars):
                for j in range(i + 1, n_vars):
                    if adj[i, j] == 0:
                        continue
                    nbrs = [
                        k
                        for k in range(n_vars)
                        if adj[i, k] == 1 and k != j
                    ]
                    if len(nbrs) < cond_size:
                        continue
                    for cond_set in itertools.combinations(nbrs, cond_size):
                        cond_list = list(cond_set)
                        rho = _partial_correlation(data, i, j, cond_list)
                        p = _fisher_z_test(rho, n_samples, len(cond_list))
                        if p > alpha:
                            adj[i, j] = 0
                            adj[j, i] = 0
                            sep_sets[(i, j)] = set(cond_list)
                            sep_sets[(j, i)] = set(cond_list)
                            break

        # Phase 2: orient v-structures
        dag = adj.copy()
        for k in range(n_vars):
            nbrs = [n for n in range(n_vars) if dag[k, n] == 1]
            for a, b in itertools.combinations(nbrs, 2):
                if dag[a, b] == 1 or dag[b, a] == 1:
                    continue
                sep = sep_sets.get((a, b), sep_sets.get((b, a)))
                if sep is not None and k not in sep:
                    dag[a, k] = 1
                    dag[k, a] = 0
                    dag[b, k] = 1
                    dag[k, b] = 0

        # Phase 3: Meek R1 — propagate orientations
        changed = True
        while changed:
            changed = False
            for i in range(n_vars):
                for j in range(n_vars):
                    if i == j:
                        continue
                    if not (dag[i, j] == 1 and dag[j, i] == 1):
                        continue
                    # R1: k -> i - j, k !adj j => i -> j
                    for k in range(n_vars):
                        if k == i or k == j:
                            continue
                        if (
                            dag[k, i] == 1
                            and dag[i, k] == 0
                            and dag[k, j] == 0
                            and dag[j, k] == 0
                        ):
                            dag[i, j] = 1
                            dag[j, i] = 0
                            changed = True
                            break

        # Extract edges: directed (i->j) and undirected (i-j, stored as i->j)
        edges: list[tuple[str, str]] = []
        seen: set[tuple[int, int]] = set()
        for i in range(n_vars):
            for j in range(n_vars):
                if i == j:
                    continue
                if dag[i, j] == 1 and dag[j, i] == 0:
                    # Directed edge i -> j
                    edges.append((var_names[i], var_names[j]))
                    seen.add((i, j))
                elif (
                    dag[i, j] == 1
                    and dag[j, i] == 1
                    and (i, j) not in seen
                    and (j, i) not in seen
                ):
                    # Undirected edge: include as i -> j (lower index first)
                    edges.append((var_names[i], var_names[j]))
                    seen.add((i, j))
                    seen.add((j, i))
        return edges

    # ------------------------------------------------------------------
    # Regime detection
    # ------------------------------------------------------------------

    def _fit_regimes(
        self,
        data: np.ndarray,
        regime_labels: np.ndarray | None,
    ) -> None:
        """Fit regime centroids via simple centroid clustering.

        Uses two features per observation: mean cross-sectional return and
        rolling volatility (std of the last column over a 20-period window).
        """
        n_obs = data.shape[0]
        n_reg = self._config.n_regimes

        # Compute features: mean return + rolling vol of target (last col)
        target_col = data[:, -1]
        window = min(20, n_obs)
        rolling_vol = np.array([
            np.std(target_col[max(0, t - window + 1) : t + 1])
            for t in range(n_obs)
        ])
        features = np.column_stack([target_col, rolling_vol])

        if regime_labels is not None and len(regime_labels) == n_obs:
            labels = regime_labels.astype(int)
        else:
            # Simple K-Means (3 iterations suffice for centroids)
            labels = self._kmeans(features, n_reg, n_iter=10)

        # Compute centroids
        unique = sorted(set(labels))
        centroids = []
        names = []
        for lab in unique:
            mask = labels == lab
            if mask.sum() < max(1, self._config.min_regime_obs):
                continue
            centroids.append(features[mask].mean(axis=0))
            names.append(REGIME_NAMES[min(lab, len(REGIME_NAMES) - 1)])

        if not centroids:
            # Fallback: single "normal" centroid
            centroids = [features.mean(axis=0)]
            names = ["normal"]

        self._centroids = np.array(centroids)
        self._regime_names = names

    @staticmethod
    def _kmeans(
        X: np.ndarray, k: int, n_iter: int = 10
    ) -> np.ndarray:
        """Minimal K-Means clustering (no sklearn dependency)."""
        n = X.shape[0]
        if n <= k:
            return np.arange(n)

        rng = np.random.RandomState(42)
        idx = rng.choice(n, size=k, replace=False)
        centroids = X[idx].copy()

        labels = np.zeros(n, dtype=int)
        for _ in range(n_iter):
            # Assign
            dists = np.array([
                np.linalg.norm(X - c, axis=1) for c in centroids
            ])  # (k, n)
            labels = dists.argmin(axis=0)
            # Update
            for c_idx in range(k):
                mask = labels == c_idx
                if mask.any():
                    centroids[c_idx] = X[mask].mean(axis=0)
        return labels

    def detect_regime(
        self, recent_data: np.ndarray
    ) -> tuple[str, dict[str, float]]:
        """Detect current regime from recent observations.

        Parameters
        ----------
        recent_data : np.ndarray
            Recent target-column values (1D).  Uses mean and std as features.

        Returns
        -------
        tuple[str, dict[str, float]]
            (regime_name, {regime_name: probability}).
        """
        if self._centroids is None or len(self._regime_names) == 0:
            return "normal", {"normal": 1.0}

        mean_ret = float(np.mean(recent_data))
        vol = float(np.std(recent_data)) if len(recent_data) > 1 else 0.0
        point = np.array([mean_ret, vol])

        dists = np.array([
            np.linalg.norm(point - c) for c in self._centroids
        ])

        # Convert distances to probabilities (inverse distance weighting)
        if np.all(dists < 1e-15):
            probs = np.ones(len(dists)) / len(dists)
        else:
            inv = 1.0 / (dists + 1e-10)
            probs = inv / inv.sum()

        best_idx = int(np.argmax(probs))
        regime_name = self._regime_names[best_idx]
        regime_probs = {
            name: float(probs[i]) for i, name in enumerate(self._regime_names)
        }
        return regime_name, regime_probs

    # ------------------------------------------------------------------
    # Allocation
    # ------------------------------------------------------------------

    def allocate(
        self, scores: dict[str, float], regime: str | None = None
    ) -> dict[str, float]:
        """Produce portfolio weights from alpha scores and regime.

        Parameters
        ----------
        scores : dict[str, float]
            Asset name -> alpha score.
        regime : str | None
            Current regime name.  If ``None``, defaults to ``"normal"``.

        Returns
        -------
        dict[str, float]
            Asset name -> weight (sums to 1.0).

        Raises
        ------
        RuntimeError
            If ``fit()`` has not been called.
        """
        if not self._fitted:
            raise RuntimeError("Must call fit() before allocate()")

        if not scores:
            return {}

        assets = list(scores.keys())
        raw = np.array([scores[a] for a in assets], dtype=float)

        if self._config.portfolio_method == "equal_weight":
            weights = np.ones(len(assets)) / len(assets)
        else:
            # Score-proportional base weights (absolute values)
            abs_scores = np.abs(raw)
            total = abs_scores.sum()
            if total < 1e-15:
                weights = np.ones(len(assets)) / len(assets)
            else:
                weights = abs_scores / total

            # Apply causal shrinkage
            weights = self.causal_shrinkage(
                weights, self._dag_edges, assets
            )

        # Regime scaling: stress -> reduce concentration, expansion -> allow it
        regime = regime or "normal"
        if regime == "stress":
            # Shrink toward equal weight in stress
            eq = np.ones(len(assets)) / len(assets)
            weights = 0.5 * weights + 0.5 * eq
        elif regime == "expansion":
            # Sharpen toward highest-conviction picks
            weights = weights ** 1.5
            total = weights.sum()
            if total > 1e-15:
                weights = weights / total

        # Final normalization
        total = weights.sum()
        if total > 1e-15:
            weights = weights / total

        return {a: float(weights[i]) for i, a in enumerate(assets)}

    def causal_shrinkage(
        self,
        weights: np.ndarray,
        dag: list[tuple[str, str]],
        assets: list[str],
    ) -> np.ndarray:
        """Shrink non-causal asset weights toward zero.

        Assets that are causal parents of the target (last fitted variable)
        retain their weight.  Non-causal assets are multiplied by
        ``(1 - shrinkage_strength)``.

        Parameters
        ----------
        weights : np.ndarray
            Raw portfolio weights (non-negative, not necessarily summing to 1).
        dag : list[tuple[str, str]]
            Directed edges as ``(source, destination)`` pairs.
        assets : list[str]
            Asset names corresponding to *weights*.

        Returns
        -------
        np.ndarray
            Shrunk weights (re-normalized to sum to 1).
        """
        strength = self._config.shrinkage_strength
        target = self._var_names[-1] if self._var_names else ""
        causal_set = {src for src, dst in dag if dst == target}

        adjusted = weights.copy()
        for i, asset in enumerate(assets):
            if asset not in causal_set:
                adjusted[i] *= 1.0 - strength

        total = adjusted.sum()
        if total > 1e-15:
            adjusted = adjusted / total
        return adjusted

    # ------------------------------------------------------------------
    # Convenience: full pipeline
    # ------------------------------------------------------------------

    def fit_and_allocate(
        self,
        returns_df: pd.DataFrame,
        scores: dict[str, float],
        recent_window: int = 20,
    ) -> CausalRegimeResult:
        """One-shot fit + detect regime + allocate.

        Parameters
        ----------
        returns_df : pd.DataFrame
            Historical return matrix (columns = assets, last col = target).
        scores : dict[str, float]
            Current alpha scores per asset.
        recent_window : int
            Number of trailing observations for regime detection.

        Returns
        -------
        CausalRegimeResult
        """
        self.fit(returns_df)

        target_col = returns_df.iloc[:, -1].values
        recent = target_col[-recent_window:]
        regime, regime_probs = self.detect_regime(recent)

        weights = self.allocate(scores, regime=regime)

        return CausalRegimeResult(
            dag_edges=self._dag_edges,
            regime=regime,
            regime_probs=regime_probs,
            weights=weights,
            causal_drivers=list(self._causal_parents),
            n_observations=len(returns_df),
        )
