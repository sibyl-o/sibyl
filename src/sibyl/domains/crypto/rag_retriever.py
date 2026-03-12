"""Financial pattern retrieval for time series forecasting.

Builds an index of historical price patterns (z-score normalized, PCA-reduced),
then retrieves analogous sequences for a given query via cosine similarity.
Prediction is a similarity-weighted average of retrieved outcomes.

Inspired by the FinSrag approach (Xiao et al. 2025, ICLR FinAI):
retrieval-augmented forecasting that leverages historical pattern similarity.

Reference:
    Xiao, Z. et al. (2025). "Retrieval-augmented Large Language Models for
    Financial Time Series Forecasting." arXiv:2502.05878.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class RetrieverConfig:
    """Configuration for :class:`FinancialPatternRetriever`."""

    embedding_dim: int = 64
    """PCA dimensions for pattern embeddings."""

    n_neighbors: int = 5
    """k nearest neighbors to retrieve."""

    min_similarity: float = 0.3
    """Minimum cosine similarity threshold."""

    window_size: int = 30
    """Price pattern window length."""

    stride: int = 5
    """Sliding window stride for index building."""


@dataclass(frozen=True)
class RetrievedPattern:
    """A single retrieved historical pattern with its metadata."""

    index: int
    """Index in the original price array where the window starts."""

    similarity: float
    """Cosine similarity to the query pattern."""

    outcome: float
    """Outcome value at the end of this pattern's window."""

    pattern: np.ndarray
    """The raw price pattern of shape ``(window_size,)``."""


def _cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """Cosine similarity between two vectors, returning 0.0 for zero norms."""
    denom = np.linalg.norm(a) * np.linalg.norm(b) + 1e-8
    return float(np.dot(a, b) / denom)


def _zscore(pattern: np.ndarray) -> np.ndarray:
    """Per-pattern z-score normalization."""
    std = pattern.std()
    return (pattern - pattern.mean()) / (std + 1e-8)


class FinancialPatternRetriever:
    """Retrieval-augmented pattern matcher for time series forecasting.

    Workflow:
        1. :meth:`build_index` — extract sliding windows, z-score, PCA-reduce.
        2. :meth:`retrieve` — find k-nearest historical analogues.
        3. :meth:`predict_from_retrieval` — similarity-weighted outcome average.
    """

    def __init__(self, config: RetrieverConfig | None = None) -> None:
        self.config = config or RetrieverConfig()
        self._embeddings: np.ndarray | None = None   # (N, embedding_dim)
        self._outcomes: np.ndarray | None = None      # (N,)
        self._patterns: np.ndarray | None = None      # (N, window_size)
        self._pca_mean: np.ndarray | None = None      # (window_size,)
        self._pca_components: np.ndarray | None = None  # (embedding_dim, window_size)
        self._built = False

    # ------------------------------------------------------------------
    # Index building
    # ------------------------------------------------------------------

    def build_index(self, prices: np.ndarray, outcomes: np.ndarray) -> None:
        """Build the pattern index from historical price and outcome arrays.

        Args:
            prices: 1-D price series of length T.
            outcomes: 1-D outcome values of length T, aligned with *prices*.
                      For each extracted window ``prices[i:i+W]``, the
                      corresponding outcome is ``outcomes[i + W - 1]``.
        """
        cfg = self.config
        prices = np.asarray(prices, dtype=np.float64)
        outcomes = np.asarray(outcomes, dtype=np.float64)

        if len(prices) < cfg.window_size:
            raise ValueError(
                f"prices length {len(prices)} < window_size {cfg.window_size}"
            )

        # 1. Extract sliding windows
        starts = list(range(0, len(prices) - cfg.window_size + 1, cfg.stride))
        raw_patterns = np.array(
            [prices[i : i + cfg.window_size] for i in starts], dtype=np.float64
        )  # (N, window_size)
        pattern_outcomes = np.array(
            [outcomes[i + cfg.window_size - 1] for i in starts], dtype=np.float64
        )  # (N,)

        # 2. Z-score normalize each pattern independently
        normalized = np.array([_zscore(p) for p in raw_patterns])  # (N, window_size)

        # 3. PCA reduce via SVD (skip if window_size <= embedding_dim)
        self._pca_mean = normalized.mean(axis=0)  # (window_size,)
        centered = normalized - self._pca_mean

        if cfg.window_size > cfg.embedding_dim:
            _U, _S, Vt = np.linalg.svd(centered, full_matrices=False)
            self._pca_components = Vt[: cfg.embedding_dim]  # (embedding_dim, window_size)
            embeddings = centered @ self._pca_components.T  # (N, embedding_dim)
        else:
            self._pca_components = None
            embeddings = centered  # (N, window_size)

        self._embeddings = embeddings
        self._outcomes = pattern_outcomes
        self._patterns = raw_patterns
        self._built = True

        logger.info(
            "Built pattern index: %d patterns, embedding_dim=%d",
            len(starts),
            embeddings.shape[1],
        )

    # ------------------------------------------------------------------
    # Retrieval
    # ------------------------------------------------------------------

    def retrieve(self, query: np.ndarray, k: int | None = None) -> list[RetrievedPattern]:
        """Retrieve the most similar historical patterns for a query window.

        Args:
            query: Price window of shape ``(window_size,)``.
            k: Number of neighbors (defaults to ``config.n_neighbors``).

        Returns:
            List of :class:`RetrievedPattern` sorted by similarity descending.
        """
        if not self._built or self._embeddings is None:
            raise RuntimeError("Index not built — call build_index() first")

        k = k or self.config.n_neighbors
        query = np.asarray(query, dtype=np.float64)

        # Z-score normalize
        q_norm = _zscore(query)

        # PCA project
        q_centered = q_norm - self._pca_mean  # type: ignore[operator]
        if self._pca_components is not None:
            q_emb = q_centered @ self._pca_components.T  # (embedding_dim,)
        else:
            q_emb = q_centered

        # Cosine similarity against all embeddings
        similarities = np.array(
            [_cosine_similarity(q_emb, e) for e in self._embeddings]
        )

        # Filter by min_similarity
        mask = similarities >= self.config.min_similarity
        valid_indices = np.where(mask)[0]

        if len(valid_indices) == 0:
            return []

        # Sort by similarity descending, take top-k
        sorted_order = valid_indices[np.argsort(-similarities[valid_indices])]
        top_k = sorted_order[:k]

        results = []
        for idx in top_k:
            results.append(
                RetrievedPattern(
                    index=int(idx),
                    similarity=float(similarities[idx]),
                    outcome=float(self._outcomes[idx]),  # type: ignore[index]
                    pattern=self._patterns[idx],  # type: ignore[index]
                )
            )
        return results

    # ------------------------------------------------------------------
    # Prediction
    # ------------------------------------------------------------------

    def predict_from_retrieval(self, query: np.ndarray) -> float:
        """Predict outcome as similarity-weighted average of retrieved neighbours.

        Returns ``0.5`` (no signal) if no patterns exceed the similarity
        threshold.
        """
        retrieved = self.retrieve(query)
        if not retrieved:
            return 0.5

        weights = np.array([r.similarity for r in retrieved])
        outcomes = np.array([r.outcome for r in retrieved])

        total_weight = weights.sum()
        if total_weight < 1e-12:
            return 0.5

        return float((weights * outcomes).sum() / total_weight)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save(self, path: str) -> None:
        """Save index to *path* (directory) as npz + json."""
        out = Path(path)
        out.mkdir(parents=True, exist_ok=True)

        if not self._built:
            raise RuntimeError("Cannot save — index not built")

        arrays: dict[str, np.ndarray] = {
            "embeddings": self._embeddings,  # type: ignore[dict-item]
            "outcomes": self._outcomes,  # type: ignore[dict-item]
            "patterns": self._patterns,  # type: ignore[dict-item]
            "pca_mean": self._pca_mean,  # type: ignore[dict-item]
        }
        if self._pca_components is not None:
            arrays["pca_components"] = self._pca_components

        np.savez(out / "index.npz", **arrays)

        with open(out / "config.json", "w") as f:
            json.dump(asdict(self.config), f, indent=2)

        logger.info("Saved retriever index to %s", out)

    @classmethod
    def load(cls, path: str) -> FinancialPatternRetriever:
        """Load a saved retriever from *path* (directory)."""
        src = Path(path)

        with open(src / "config.json") as f:
            config_dict = json.load(f)
        config = RetrieverConfig(**config_dict)

        data = np.load(src / "index.npz")

        retriever = cls(config)
        retriever._embeddings = data["embeddings"]
        retriever._outcomes = data["outcomes"]
        retriever._patterns = data["patterns"]
        retriever._pca_mean = data["pca_mean"]
        retriever._pca_components = (
            data["pca_components"] if "pca_components" in data else None
        )
        retriever._built = True

        logger.info(
            "Loaded retriever index from %s (%d patterns)",
            src,
            len(retriever._embeddings),
        )
        return retriever
