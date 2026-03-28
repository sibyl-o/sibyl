"""Text Baseline Expert — TF-IDF k-NN historical outcome lookup.

Looks up historical contracts by title similarity and returns a
weighted average of their outcomes as a probability estimate.
Unfitted returns 0.5 (uninformative prior).

Usage:
    expert = TextBaselineExpert()
    expert.fit(["Will BTC exceed 50k?", ...], [1.0, 0.0, ...])
    prob = expert.predict("Will BTC exceed 55k?")
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

try:
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.metrics.pairwise import cosine_similarity
except ImportError:  # pragma: no cover
    TfidfVectorizer = None  # type: ignore[assignment,misc]
    cosine_similarity = None  # type: ignore[assignment]


@dataclass
class TextBaselineConfig:
    """Configuration for text baseline expert."""

    k_neighbors: int = 10
    min_similarity: float = 0.1
    history_path: str = "data/contract_history.parquet"


class TextBaselineExpert:
    """K-nearest-neighbor expert using TF-IDF contract title similarity.

    Looks up historical contracts by title similarity and returns
    a weighted average of their outcomes as a probability estimate.
    Unfitted returns 0.5 (uninformative prior).
    """

    def __init__(self, config: TextBaselineConfig | None = None) -> None:
        self.config = config or TextBaselineConfig()
        self._vectorizer: TfidfVectorizer | None = None
        self._title_matrix = None
        self._outcomes: np.ndarray | None = None
        self._fitted = False

    @property
    def name(self) -> str:
        return "text_baseline"

    def fit(self, titles: list[str], outcomes: list[float]) -> None:
        """Fit from in-memory title/outcome pairs."""
        if TfidfVectorizer is None:
            raise ImportError("scikit-learn required for TextBaselineExpert")
        if len(titles) != len(outcomes):
            raise ValueError("titles and outcomes must have equal length")
        if len(titles) == 0:
            raise ValueError("need at least one title/outcome pair")

        self._vectorizer = TfidfVectorizer(
            max_features=5000,
            stop_words="english",
            ngram_range=(1, 2),
        )
        self._title_matrix = self._vectorizer.fit_transform(titles)
        self._outcomes = np.array(outcomes, dtype=np.float64)
        self._fitted = True

    def load(self) -> None:
        """Lazy-load from parquet history file."""
        path = Path(self.config.history_path)
        if not path.exists():
            return

        try:
            import pandas as pd
        except ImportError:  # pragma: no cover
            return

        df = pd.read_parquet(path)
        if "title" not in df.columns or "outcome" not in df.columns:
            return

        titles = df["title"].dropna().tolist()
        outcomes = df["outcome"].dropna().tolist()
        if titles and len(titles) == len(outcomes):
            self.fit(titles, outcomes)

    def predict(self, contract_title: str) -> float:
        """Return probability estimate for a contract title.

        Returns 0.5 if unfitted or no similar contracts found.
        """
        if not self._fitted or self._vectorizer is None or self._outcomes is None:
            return 0.5

        query_vec = self._vectorizer.transform([contract_title])
        sims = cosine_similarity(query_vec, self._title_matrix).flatten()

        # Filter by min_similarity
        mask = sims >= self.config.min_similarity
        if not mask.any():
            return 0.5

        # Top-k by similarity
        valid_indices = np.where(mask)[0]
        if len(valid_indices) > self.config.k_neighbors:
            top_k_pos = np.argpartition(
                sims[valid_indices],
                -self.config.k_neighbors,
            )[-self.config.k_neighbors :]
            valid_indices = valid_indices[top_k_pos]

        weights = sims[valid_indices]
        outcomes = self._outcomes[valid_indices]  # type: ignore[index]

        total_weight = weights.sum()
        if total_weight <= 0:
            return 0.5

        return float(np.clip(np.dot(weights, outcomes) / total_weight, 0.0, 1.0))
