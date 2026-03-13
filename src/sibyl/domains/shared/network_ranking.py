"""PageRank network-based team ranking — sport-agnostic graph rankings.

Teams are nodes in a directed graph. Directed edges go from winner to loser,
weighted by margin of victory (configurable). PageRank power iteration
produces a stationary distribution that ranks teams by "dominance flow."

Additional graph metrics:
    - Betweenness centrality (sampled BFS approximation)
    - Local clustering coefficient

No external dependencies — uses only numpy and stdlib.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class NetworkRankingConfig:
    """Configuration for PageRank network ranking."""

    damping: float = 0.85
    max_iterations: int = 100
    tolerance: float = 1e-6
    edge_weight: str = "margin"  # "margin", "binary", "sqrt_margin"
    recency_decay: float = 0.95  # per-game multiplicative decay for older results


@dataclass
class NetworkRankingResult:
    """Result of network ranking computation."""

    rankings: dict[str, float] = field(default_factory=dict)
    centrality: dict[str, float] = field(default_factory=dict)
    clustering: dict[str, float] = field(default_factory=dict)
    n_teams: int = 0
    convergence_iters: int = 0


class NetworkRankingModel:
    """PageRank-based team ranking model.

    Builds a directed graph from game results where edges flow from
    winner to loser, weighted by margin of victory. PageRank power
    iteration produces rankings that capture transitive dominance.

    Usage:
        model = NetworkRankingModel()
        model.fit([
            {"home": "KC", "away": "BUF", "home_score": 27, "away_score": 24,
             "date": "2025-01-01"},
        ])
        result = model.rank()
        print(result.rankings)  # {"KC": 0.6, "BUF": 0.4}
    """

    def __init__(self, config: NetworkRankingConfig | None = None) -> None:
        self._config = config or NetworkRankingConfig()
        self._teams: list[str] = []
        self._team_idx: dict[str, int] = {}
        self._adjacency: np.ndarray | None = None
        self._result: NetworkRankingResult | None = None

    @property
    def config(self) -> NetworkRankingConfig:
        """Return current configuration."""
        return self._config

    def fit(self, games: list[dict]) -> None:
        """Build adjacency matrix from game results.

        Args:
            games: List of game dicts with keys:
                - home: home team name
                - away: away team name
                - home_score: home team score (int or float)
                - away_score: away team score (int or float)
                - date: game date (str or datetime, optional for recency)
        """
        if not games:
            self._teams = []
            self._team_idx = {}
            self._adjacency = np.zeros((0, 0))
            self._result = None
            return

        # Discover teams
        team_set: set[str] = set()
        for g in games:
            team_set.add(g["home"])
            team_set.add(g["away"])
        self._teams = sorted(team_set)
        self._team_idx = {t: i for i, t in enumerate(self._teams)}

        self._adjacency = self._build_adjacency(games)
        self._result = None

    def rank(self) -> NetworkRankingResult:
        """Compute PageRank and graph metrics.

        Returns:
            NetworkRankingResult with rankings, centrality, and clustering.

        Raises:
            RuntimeError: If fit() has not been called.
        """
        if self._adjacency is None:
            raise RuntimeError("Must call fit() before rank()")

        n = len(self._teams)
        if n == 0:
            self._result = NetworkRankingResult(
                rankings={},
                centrality={},
                clustering={},
                n_teams=0,
                convergence_iters=0,
            )
            return self._result

        pr, iters = self._pagerank(self._adjacency)
        bc = self._betweenness_centrality(self._adjacency)
        cc = self._clustering_coefficient(self._adjacency)

        rankings = {self._teams[i]: float(pr[i]) for i in range(n)}
        centrality = {self._teams[i]: float(bc[i]) for i in range(n)}
        clustering = {self._teams[i]: float(cc[i]) for i in range(n)}

        self._result = NetworkRankingResult(
            rankings=rankings,
            centrality=centrality,
            clustering=clustering,
            n_teams=n,
            convergence_iters=iters,
        )

        logger.info(
            "network_ranking_computed",
            n_teams=n,
            convergence_iters=iters,
            top_team=max(rankings, key=rankings.get),  # type: ignore[arg-type]
        )

        return self._result

    def predict_edge(self, team_a: str, team_b: str) -> float:
        """Predict win probability for team_a against team_b.

        Uses relative PageRank scores: P(A wins) = PR(A) / (PR(A) + PR(B)).

        Args:
            team_a: First team.
            team_b: Second team.

        Returns:
            Probability in [0, 1]. Returns 0.5 if either team is unknown.
        """
        if self._result is None:
            if self._adjacency is not None:
                self.rank()
            else:
                return 0.5

        assert self._result is not None  # for type checker
        score_a = self._result.rankings.get(team_a, 0.0)
        score_b = self._result.rankings.get(team_b, 0.0)

        total = score_a + score_b
        if total == 0.0:
            return 0.5

        return score_a / total

    def _build_adjacency(self, games: list[dict]) -> np.ndarray:
        """Build weighted directed adjacency matrix from game results.

        Edge direction: loser -> winner (endorsement / "vote").
        In PageRank, a node's score rises when many nodes link TO it,
        so losers link to winners — winners accumulate authority.

        Edge weight depends on config.edge_weight:
            - "margin": absolute score difference
            - "sqrt_margin": sqrt of absolute score difference
            - "binary": 1.0 for any win

        Recency decay: most recent game has weight 1.0, each older game
        is multiplied by config.recency_decay.
        """
        n = len(self._teams)
        adj = np.zeros((n, n))

        # Sort games by date for recency decay
        dated_games = []
        for g in games:
            date = g.get("date")
            if date is not None and isinstance(date, str):
                try:
                    date = datetime.fromisoformat(date)
                except (ValueError, TypeError):
                    date = None
            dated_games.append((date, g))

        # Sort by date (None dates go first = oldest)
        dated_games.sort(key=lambda x: x[0] or datetime.min)

        n_games = len(dated_games)
        for game_idx, (_, g) in enumerate(dated_games):
            home = g["home"]
            away = g["away"]
            home_score = g["home_score"]
            away_score = g["away_score"]

            if home_score == away_score:
                # Ties: add small bidirectional edges
                i_home = self._team_idx[home]
                i_away = self._team_idx[away]
                decay = self._config.recency_decay ** (n_games - 1 - game_idx)
                adj[i_home, i_away] += 0.5 * decay
                adj[i_away, i_home] += 0.5 * decay
                continue

            if home_score > away_score:
                winner, loser = home, away
            else:
                winner, loser = away, home

            margin = abs(home_score - away_score)
            weight_mode = self._config.edge_weight

            if weight_mode == "binary":
                weight = 1.0
            elif weight_mode == "sqrt_margin":
                weight = math.sqrt(margin)
            else:  # "margin"
                weight = float(margin)

            # Apply recency decay: oldest game gets decay^(n-1), newest gets 1.0
            decay = self._config.recency_decay ** (n_games - 1 - game_idx)
            weight *= decay

            i_w = self._team_idx[winner]
            i_l = self._team_idx[loser]
            adj[i_l, i_w] += weight  # loser → winner (endorsement)

        return adj

    def _pagerank(self, adj: np.ndarray) -> tuple[np.ndarray, int]:
        """Compute PageRank via power iteration.

        Args:
            adj: Weighted adjacency matrix (n x n).

        Returns:
            Tuple of (pagerank_vector, iterations_used).
        """
        n = adj.shape[0]
        if n == 0:
            return np.array([]), 0
        if n == 1:
            return np.array([1.0]), 1

        d = self._config.damping

        # Build column-stochastic transition matrix
        col_sums = adj.sum(axis=1)  # out-degree of each node
        M = np.zeros_like(adj)
        for i in range(n):
            if col_sums[i] > 0:
                M[:, i] = adj[i, :] / col_sums[i]
            else:
                # Dangling node: distribute uniformly
                M[:, i] = 1.0 / n

        # Power iteration
        r = np.ones(n) / n
        teleport = (1.0 - d) / n

        iters = 0
        for iters in range(1, self._config.max_iterations + 1):
            r_new = d * M @ r + teleport
            # Normalize to handle floating point drift
            r_new /= r_new.sum()

            if np.linalg.norm(r_new - r, ord=1) < self._config.tolerance:
                r = r_new
                break
            r = r_new

        return r, iters

    def _betweenness_centrality(self, adj: np.ndarray) -> np.ndarray:
        """Approximate betweenness centrality via BFS sampling.

        For each source node, run BFS on the binary adjacency and
        count shortest paths through each intermediate node.

        Args:
            adj: Weighted adjacency matrix.

        Returns:
            Array of betweenness centrality scores (normalized to [0, 1]).
        """
        n = adj.shape[0]
        if n <= 2:
            return np.zeros(n)

        # Binary adjacency for BFS
        binary = (adj > 0).astype(np.float64)
        bc = np.zeros(n)

        # Sample all nodes as sources (exact for small graphs)
        for s in range(n):
            # BFS from s
            dist = np.full(n, -1, dtype=int)
            dist[s] = 0
            n_paths = np.zeros(n)
            n_paths[s] = 1.0
            queue = [s]
            order = []

            head = 0
            while head < len(queue):
                v = queue[head]
                head += 1
                order.append(v)
                for w in range(n):
                    if binary[v, w] == 0:
                        continue
                    if dist[w] == -1:
                        dist[w] = dist[v] + 1
                        n_paths[w] = n_paths[v]
                        queue.append(w)
                    elif dist[w] == dist[v] + 1:
                        n_paths[w] += n_paths[v]

            # Backward pass: accumulate dependency
            dep = np.zeros(n)
            for v in reversed(order):
                if v == s:
                    continue
                for w in range(n):
                    if binary[w, v] > 0 and dist[w] == dist[v] - 1 and n_paths[v] > 0:
                        dep[w] += (n_paths[w] / n_paths[v]) * (1.0 + dep[v])
                bc[v] += dep[v]

        # Normalize: max possible is (n-1)(n-2) for directed graphs
        norm = (n - 1) * (n - 2)
        if norm > 0:
            bc /= norm

        return bc

    def _clustering_coefficient(self, adj: np.ndarray) -> np.ndarray:
        """Compute local clustering coefficient for each node.

        Uses binary adjacency (undirected): for each node, count
        the fraction of its neighbor pairs that are also connected.

        Args:
            adj: Weighted adjacency matrix.

        Returns:
            Array of clustering coefficients in [0, 1].
        """
        n = adj.shape[0]
        if n < 3:
            return np.zeros(n)

        # Undirected binary adjacency (symmetric)
        binary = ((adj > 0) | (adj.T > 0)).astype(np.float64)
        np.fill_diagonal(binary, 0)

        cc = np.zeros(n)
        for i in range(n):
            neighbors = np.where(binary[i] > 0)[0]
            k = len(neighbors)
            if k < 2:
                cc[i] = 0.0
                continue

            # Count edges among neighbors
            triangles = 0.0
            for a_idx in range(len(neighbors)):
                for b_idx in range(a_idx + 1, len(neighbors)):
                    na = neighbors[a_idx]
                    nb = neighbors[b_idx]
                    if binary[na, nb] > 0:
                        triangles += 1.0

            possible = k * (k - 1) / 2.0
            cc[i] = triangles / possible

        return cc
