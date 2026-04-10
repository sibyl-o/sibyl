"""Causal feature selection via the PC algorithm.

Uses constraint-based causal discovery (PC algorithm) to identify features
with genuine causal relationships to the target variable, filtering out
spurious correlations that may pass standard importance tests.

The PC algorithm (Spirtes, Glymour & Scheines 2000) discovers a DAG skeleton
by iteratively testing conditional independence between variable pairs,
then orients edges using v-structure detection and Meek's orientation rules.

Features with a directed edge *to* the target in the learned DAG are
classified as "causal"; all others are "spurious" (may be confounded,
mediated, or independent).

No external causal library required — implements the PC algorithm from
scratch using partial correlation with Fisher z-transform for CI testing.

References:
    - Spirtes, P., Glymour, C. & Scheines, R. (2000). *Causation,
      Prediction, and Search*. MIT Press.
    - Meek, C. (1995). Causal inference and causal explanation with
      background knowledge. UAI.
    - Fisher, R. A. (1921). On the "probable error" of a coefficient of
      correlation deduced from a small sample. *Metron*, 1, 3-32.

Dependencies: ``numpy``, ``scipy``, ``pandas`` (all in default sibyl install).
"""

from __future__ import annotations

import itertools
import logging
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import scipy.stats

logger = logging.getLogger(__name__)


@dataclass
class TemporalTierConfig:
    """Temporal tier assignments for causal discovery constraints.

    Features in lower tiers CANNOT be caused by features in higher tiers.
    This encodes the assumption that slow-moving variables (e.g. macro
    indicators) cannot be caused by fast-moving variables (e.g. intraday
    microstructure).

    Typical tier assignments:
        - Tier 0: macro / slow-moving (e.g. FRED series, VIX regime)
        - Tier 1: daily features (e.g. returns, volume)
        - Tier 2: intraday / microstructure (e.g. VPIN, spread)
        - Tier 3: target variable (always highest tier)

    Attributes:
        feature_tiers: Mapping from feature name to tier number.
            Features not in the mapping are assigned ``default_tier``.
        default_tier: Tier for features not explicitly assigned.
        target_tier: Tier for the target variable (must be >= all others).
    """

    feature_tiers: dict[str, int] = field(default_factory=dict)
    default_tier: int = 1
    target_tier: int = 3


@dataclass
class CausalSelectorConfig:
    """Configuration for PC-algorithm causal feature selection.

    Attributes:
        alpha: Significance threshold for conditional independence tests.
            Lower values are more conservative (fewer edges removed).
        max_cond_set_size: Maximum size of conditioning sets in CI tests.
            Larger values are more thorough but exponentially slower.
        min_samples: Minimum number of samples required to run.
        temporal_tiers: Optional temporal tier constraints.  When set,
            edges violating the tier ordering (high→low) are removed
            after orientation.  None = no tier constraints.
    """

    alpha: float = 0.05
    max_cond_set_size: int = 3
    min_samples: int = 50
    temporal_tiers: TemporalTierConfig | None = None

    def __post_init__(self) -> None:
        if self.alpha <= 0.0 or self.alpha >= 1.0:
            raise ValueError(f"alpha must be in (0, 1), got {self.alpha}")
        if self.max_cond_set_size < 0:
            raise ValueError(f"max_cond_set_size must be >= 0, got {self.max_cond_set_size}")
        if self.min_samples < 2:
            raise ValueError(f"min_samples must be >= 2, got {self.min_samples}")


@dataclass
class CausalResult:
    """Result of PC-algorithm causal feature selection.

    Attributes:
        causal_features: Features with a directed edge to the target.
        spurious_features: Features without a directed causal path to target.
        adjacency_matrix: Binary adjacency matrix (directed where oriented).
            Rows/cols correspond to all variables (features + target, target last).
        dag_edges: List of directed edges as ``(source, dest)`` name tuples.
        p_values: CI test p-values for each tested pair ``(name_i, name_j)``.
    """

    causal_features: list[str]
    spurious_features: list[str]
    adjacency_matrix: np.ndarray
    dag_edges: list[tuple[str, str]]
    p_values: dict[tuple[str, str], float] = field(default_factory=dict)

    @property
    def selected(self) -> list[str]:
        """Alias for causal_features (consistent with BorutaResult)."""
        return list(self.causal_features)

    @property
    def n_causal(self) -> int:
        return len(self.causal_features)

    @property
    def n_spurious(self) -> int:
        return len(self.spurious_features)


def partial_correlation(
    data: np.ndarray,
    i: int,
    j: int,
    cond: list[int],
) -> float:
    """Compute partial correlation between columns *i* and *j* given *cond*.

    Uses the recursive formula via precision matrix (inverse covariance)
    for the submatrix ``[i, j] + cond``.

    Args:
        data: (n_samples, n_vars) data matrix.
        i: Index of first variable.
        j: Index of second variable.
        cond: Indices of conditioning variables (may be empty).

    Returns:
        Partial correlation coefficient in [-1, 1].
    """
    idx = [i, j] + list(cond)
    sub = data[:, idx]

    # Covariance matrix of the subset
    cov = np.cov(sub, rowvar=False)
    if cov.ndim == 0:
        # Single variable edge case
        return 0.0

    # Check for singular covariance (constant or collinear columns)
    det = np.linalg.det(cov)
    if abs(det) < 1e-15:
        # Near-singular: fall back to simple correlation if no conditioning
        if len(cond) == 0:
            std_i = np.std(data[:, i])
            std_j = np.std(data[:, j])
            if std_i < 1e-15 or std_j < 1e-15:
                return 0.0
            return float(np.corrcoef(data[:, i], data[:, j])[0, 1])
        return 0.0

    # Precision matrix (inverse covariance)
    try:
        prec = np.linalg.inv(cov)
    except np.linalg.LinAlgError:
        return 0.0

    # Partial correlation from precision matrix:
    # rho_{ij|S} = -P_{ij} / sqrt(P_{ii} * P_{jj})
    denom = np.sqrt(abs(prec[0, 0] * prec[1, 1]))
    if denom < 1e-15:
        return 0.0
    rho = -prec[0, 1] / denom
    # Clamp to [-1, 1] for numerical safety
    return float(np.clip(rho, -1.0, 1.0))


def fisher_z_test(
    rho: float,
    n: int,
    cond_size: int,
) -> float:
    """Fisher z-transform test for partial correlation significance.

    Tests H0: rho = 0 using the Fisher z-transform:
        z = 0.5 * ln((1+r)/(1-r))
        z ~ N(0, 1/sqrt(n - |S| - 3))  under H0

    Args:
        rho: Partial correlation coefficient.
        n: Number of samples.
        cond_size: Size of the conditioning set.

    Returns:
        Two-sided p-value.

    Reference:
        Fisher, R. A. (1921). On the "probable error" of a coefficient
        of correlation deduced from a small sample.
    """
    dof = n - cond_size - 3
    if dof <= 0:
        # Not enough degrees of freedom — cannot reject H0
        return 1.0

    # Clamp rho to avoid log(0)
    rho_clamped = np.clip(rho, -0.9999, 0.9999)
    z = 0.5 * np.log((1.0 + rho_clamped) / (1.0 - rho_clamped))
    z_stat = abs(z) * np.sqrt(dof)
    p_value = 2.0 * (1.0 - scipy.stats.norm.cdf(z_stat))
    return float(p_value)


class CausalFeatureSelector:
    """Causal feature selection using the PC algorithm.

    Discovers a DAG from observational data via constraint-based causal
    discovery, then classifies features by whether they have a directed
    edge to the target variable.

    Algorithm (PC, Spirtes, Glymour & Scheines 2000):
        1. Start with a complete undirected graph over all variables.
        2. **Skeleton discovery**: For each pair ``(X_i, X_j)``, test
           conditional independence given subsets of adjacent nodes of
           increasing size. Remove edges where CI test passes.
        3. **V-structure orientation**: For each unshielded triple
           ``X - Z - Y`` (where X and Y are non-adjacent), orient
           ``X -> Z <- Y`` if Z was *not* in the separating set of
           ``(X, Y)``.
        4. **Meek's rules**: Propagate orientations to avoid new
           v-structures and directed cycles.
        5. Features with a directed edge to the target are "causal".

    Usage::

        selector = CausalFeatureSelector()
        result = selector.select(X, y)
        causal = result.causal_features

    Reference:
        Spirtes, P., Glymour, C. & Scheines, R. (2000).
        *Causation, Prediction, and Search*. MIT Press.
    """

    def __init__(self, config: CausalSelectorConfig | None = None) -> None:
        self._config = config or CausalSelectorConfig()

    @property
    def config(self) -> CausalSelectorConfig:
        return self._config

    def select(self, X: pd.DataFrame, y: pd.Series) -> CausalResult:
        """Run PC algorithm and classify features as causal or spurious.

        Args:
            X: Feature matrix (n_samples, n_features) with column names.
            y: Target variable (n_samples,).

        Returns:
            CausalResult with causal/spurious classification and DAG.

        Raises:
            ValueError: If data has too few samples or incompatible shapes.
        """
        n_samples, n_features = X.shape
        if n_samples < self._config.min_samples:
            raise ValueError(f"Need at least {self._config.min_samples} samples, got {n_samples}")
        if len(y) != n_samples:
            raise ValueError(f"X has {n_samples} rows but y has {len(y)} elements")
        if n_features == 0:
            return CausalResult(
                causal_features=[],
                spurious_features=[],
                adjacency_matrix=np.zeros((1, 1), dtype=int),
                dag_edges=[],
                p_values={},
            )

        feature_names = list(X.columns)
        target_name = y.name if y.name is not None else "__target__"
        all_names = feature_names + [target_name]
        n_vars = len(all_names)

        # Combine into a single data matrix (features + target as last col)
        data = np.column_stack([X.values.astype(float), y.values.astype(float)])

        # Handle constant columns: filter them out (constant features provide
        # no causal information and cause singular covariance matrices).
        constant_cols = set()
        for col in range(data.shape[1]):
            if np.std(data[:, col]) < 1e-15:
                if col < len(feature_names):
                    logger.warning(
                        "Variable %s is constant — removing from causal analysis",
                        all_names[col],
                    )
                    constant_cols.add(col)
                # Don't remove the target column (last column)

        constant_feature_names: list[str] = []
        if constant_cols:
            constant_feature_names = [all_names[c] for c in sorted(constant_cols)]
            keep_cols = [c for c in range(data.shape[1]) if c not in constant_cols]
            data = data[:, keep_cols]
            all_names = [all_names[c] for c in keep_cols]
            feature_names = [n for n in feature_names if n in all_names]
            n_vars = len(all_names)

        # --- Phase 1: Skeleton discovery ---
        adj, sep_sets, p_values = self._discover_skeleton(data, n_vars, all_names)

        # --- Phase 2: Orient v-structures ---
        dag = self._orient_v_structures(adj, sep_sets, n_vars)

        # --- Phase 3: Apply Meek's rules ---
        dag = self._apply_meek_rules(dag, n_vars)

        # --- Phase 3b: Enforce temporal tier constraints ---
        if self._config.temporal_tiers is not None:
            dag = self._enforce_temporal_tiers(dag, all_names)

        # --- Phase 4: Classify features ---
        target_idx = n_vars - 1
        causal_features: list[str] = []
        spurious_features: list[str] = []

        for i, name in enumerate(feature_names):
            # Check if there is a directed edge from feature i to target
            if dag[i, target_idx] == 1 and dag[target_idx, i] == 0:
                causal_features.append(name)
            # Also count undirected edges to target as causal (conservative)
            elif dag[i, target_idx] == 1 and dag[target_idx, i] == 1:
                causal_features.append(name)
            else:
                spurious_features.append(name)

        # Constant features removed earlier are always spurious
        spurious_features.extend(constant_feature_names)

        # Build edge list
        dag_edges: list[tuple[str, str]] = []
        for i in range(n_vars):
            for j in range(n_vars):
                if dag[i, j] == 1 and dag[j, i] == 0:
                    dag_edges.append((all_names[i], all_names[j]))

        logger.info(
            "PC algorithm complete: %d causal, %d spurious features (alpha=%.3f, max_cond=%d)",
            len(causal_features),
            len(spurious_features),
            self._config.alpha,
            self._config.max_cond_set_size,
        )

        return CausalResult(
            causal_features=causal_features,
            spurious_features=spurious_features,
            adjacency_matrix=dag,
            dag_edges=dag_edges,
            p_values=p_values,
        )

    def _discover_skeleton(
        self,
        data: np.ndarray,
        n_vars: int,
        all_names: list[str],
    ) -> tuple[
        np.ndarray,
        dict[tuple[int, int], set[int]],
        dict[tuple[str, str], float],
    ]:
        """Phase 1: Discover the undirected skeleton via CI tests.

        Starts with a complete undirected graph, then removes edges
        where conditional independence is detected.

        Returns:
            adj: Symmetric adjacency matrix (undirected skeleton).
            sep_sets: Separating sets for each removed edge.
            p_values: P-values keyed by variable name pairs.
        """
        n_samples = data.shape[0]

        # Start with complete undirected graph
        adj = np.ones((n_vars, n_vars), dtype=int)
        np.fill_diagonal(adj, 0)

        # Separating sets: for each removed edge (i, j), record
        # which conditioning set made them independent
        sep_sets: dict[tuple[int, int], set[int]] = {}
        p_values: dict[tuple[str, str], float] = {}

        for cond_size in range(self._config.max_cond_set_size + 1):
            # For each pair with an edge, test CI given subsets of size cond_size
            pairs_to_test: list[tuple[int, int]] = []
            for i in range(n_vars):
                for j in range(i + 1, n_vars):
                    if adj[i, j] == 1:
                        pairs_to_test.append((i, j))

            for i, j in pairs_to_test:
                if adj[i, j] == 0:
                    continue  # Already removed

                # Neighbors of i (excluding j)
                neighbors_i = [k for k in range(n_vars) if adj[i, k] == 1 and k != j]

                if len(neighbors_i) < cond_size:
                    continue

                # Test all conditioning subsets of the given size
                found_independent = False
                for cond_set in itertools.combinations(neighbors_i, cond_size):
                    cond_list = list(cond_set)

                    rho = partial_correlation(data, i, j, cond_list)
                    p = fisher_z_test(rho, n_samples, len(cond_list))

                    key = (all_names[i], all_names[j])
                    # Store the MAXIMUM p-value (strongest independence evidence).
                    # In the PC algorithm, we remove an edge when ANY conditioning
                    # set yields p > alpha (CI detected). The max p-value
                    # represents the strongest evidence for conditional independence
                    # found across all conditioning sets tested for this edge.
                    if key not in p_values or p > p_values[key]:
                        p_values[key] = p

                    if p > self._config.alpha:
                        # CI detected — remove edge
                        adj[i, j] = 0
                        adj[j, i] = 0
                        sep_sets[(i, j)] = set(cond_list)
                        sep_sets[(j, i)] = set(cond_list)
                        found_independent = True
                        logger.debug(
                            "Removed edge %s -- %s | %s (p=%.4f)",
                            all_names[i],
                            all_names[j],
                            [all_names[k] for k in cond_list],
                            p,
                        )
                        break  # CI found — no need to test more conditioning sets

        return adj, sep_sets, p_values

    def _orient_v_structures(
        self,
        adj: np.ndarray,
        sep_sets: dict[tuple[int, int], set[int]],
        n_vars: int,
    ) -> np.ndarray:
        """Phase 2: Orient v-structures (colliders).

        For each unshielded triple ``i - k - j`` where i and j are
        non-adjacent, orient as ``i -> k <- j`` if k is NOT in the
        separating set of (i, j).

        Returns:
            dag: Partially directed adjacency matrix.
        """
        dag = adj.copy()

        for k in range(n_vars):
            # Find pairs of nodes adjacent to k
            neighbors = [n for n in range(n_vars) if dag[k, n] == 1]
            for i, j in itertools.combinations(neighbors, 2):
                # Check if i and j are non-adjacent (unshielded triple)
                if dag[i, j] == 1 or dag[j, i] == 1:
                    continue

                # Check if k is NOT in the separating set of (i, j)
                sep = sep_sets.get((i, j), sep_sets.get((j, i), None))
                if sep is not None and k not in sep:
                    # Orient as i -> k <- j
                    dag[i, k] = 1
                    dag[k, i] = 0
                    dag[j, k] = 1
                    dag[k, j] = 0
                    logger.debug(
                        "V-structure: %d -> %d <- %d",
                        i,
                        k,
                        j,
                    )

        return dag

    def _apply_meek_rules(
        self,
        dag: np.ndarray,
        n_vars: int,
    ) -> np.ndarray:
        """Phase 3: Apply Meek's orientation rules (R1-R3).

        Iteratively applies three rules until no more edges can be oriented:

        R1: If ``i -> j - k`` and i, k non-adjacent, orient ``j -> k``.
        R2: If ``i -> k -> j`` and ``i - j``, orient ``i -> j``.
        R3: If ``i - k -> j``, ``i - l -> j``, k and l non-adjacent,
            and ``i - j``, orient ``i -> j``.

        Reference:
            Meek, C. (1995). Causal inference and causal explanation
            with background knowledge. UAI.
        """
        changed = True
        while changed:
            changed = False

            for i in range(n_vars):
                for j in range(n_vars):
                    if i == j:
                        continue
                    # Only consider undirected edges i - j
                    if not (dag[i, j] == 1 and dag[j, i] == 1):
                        continue

                    # Rule 1: exists k such that k -> i and k, j non-adjacent
                    if self._meek_r1(dag, i, j, n_vars):
                        dag[i, j] = 1
                        dag[j, i] = 0
                        changed = True
                        continue

                    # Rule 2: exists k such that i -> k -> j
                    if self._meek_r2(dag, i, j, n_vars):
                        dag[i, j] = 1
                        dag[j, i] = 0
                        changed = True
                        continue

                    # Rule 3: exists k, l such that k -> j, l -> j,
                    # k - i, l - i, k and l non-adjacent
                    if self._meek_r3(dag, i, j, n_vars):
                        dag[i, j] = 1
                        dag[j, i] = 0
                        changed = True
                        continue

        return dag

    @staticmethod
    def _meek_r1(dag: np.ndarray, i: int, j: int, n_vars: int) -> bool:
        """R1: k -> i - j, k and j non-adjacent => orient i -> j."""
        for k in range(n_vars):
            if k == i or k == j:
                continue
            # k -> i (directed)
            if dag[k, i] == 1 and dag[i, k] == 0:
                # k and j non-adjacent
                if dag[k, j] == 0 and dag[j, k] == 0:
                    return True
        return False

    @staticmethod
    def _meek_r2(dag: np.ndarray, i: int, j: int, n_vars: int) -> bool:
        """R2: i -> k -> j and i - j => orient i -> j."""
        for k in range(n_vars):
            if k == i or k == j:
                continue
            # i -> k (directed)
            if dag[i, k] == 1 and dag[k, i] == 0:
                # k -> j (directed)
                if dag[k, j] == 1 and dag[j, k] == 0:
                    return True
        return False

    @staticmethod
    def _meek_r3(dag: np.ndarray, i: int, j: int, n_vars: int) -> bool:
        """R3: k -> j, l -> j, k - i, l - i, k !adj l => orient i -> j."""
        # Collect nodes with directed edge to j that are undirected with i
        candidates = []
        for k in range(n_vars):
            if k == i or k == j:
                continue
            # k -> j (directed)
            if dag[k, j] == 1 and dag[j, k] == 0:
                # k - i (undirected)
                if dag[k, i] == 1 and dag[i, k] == 1:
                    candidates.append(k)

        # Need two non-adjacent candidates
        for a, b in itertools.combinations(candidates, 2):
            if dag[a, b] == 0 and dag[b, a] == 0:
                return True
        return False

    def _enforce_temporal_tiers(
        self,
        dag: np.ndarray,
        all_names: list[str],
    ) -> np.ndarray:
        """Phase 3b: Remove edges that violate temporal tier ordering.

        For each directed edge A → B, if tier(A) > tier(B), the edge
        is removed (a fast variable cannot cause a slow variable).

        For undirected edges A — B where tier(A) > tier(B), orient as
        B → A (slow causes fast is plausible).

        This implements the "forbidden ancestor" constraint from tiered
        background knowledge (Meek 1995, Spirtes et al. 2000).
        """
        tiers = self._config.temporal_tiers
        assert tiers is not None
        n_vars = dag.shape[0]

        def _tier(idx: int) -> int:
            name = all_names[idx]
            # Target is always the last variable
            if idx == n_vars - 1:
                return tiers.target_tier
            return tiers.feature_tiers.get(name, tiers.default_tier)

        removed = 0
        oriented = 0
        for i in range(n_vars):
            for j in range(n_vars):
                if i == j:
                    continue
                ti, tj = _tier(i), _tier(j)

                # Directed edge i → j where tier(i) > tier(j): forbidden
                if dag[i, j] == 1 and dag[j, i] == 0 and ti > tj:
                    dag[i, j] = 0
                    removed += 1
                    logger.debug(
                        "Temporal tier: removed %s (tier %d) -> %s (tier %d)",
                        all_names[i],
                        ti,
                        all_names[j],
                        tj,
                    )

                # Undirected edge i — j where tier(i) > tier(j): orient j → i
                elif dag[i, j] == 1 and dag[j, i] == 1 and ti > tj:
                    dag[i, j] = 0  # Remove i → j direction
                    # dag[j, i] stays 1 → directed j → i
                    oriented += 1
                    logger.debug(
                        "Temporal tier: oriented %s (tier %d) -> %s (tier %d)",
                        all_names[j],
                        tj,
                        all_names[i],
                        ti,
                    )

        if removed > 0 or oriented > 0:
            logger.info(
                "Temporal tiers: removed %d forbidden edges, oriented %d edges",
                removed,
                oriented,
            )

        return dag
