"""Semantic similarity for cross-exchange contract matching.

Uses TF-IDF + cosine similarity by default (no heavy dependencies).
Optionally upgrades to sentence-transformers (MiniLM) when installed
and ``use_transformer=True`` is passed.

This module is standalone — wiring into :class:`ContractMatcher` for
fuzzy matching across Kalshi / Polymarket naming conventions is future work.

Usage::

    sim = EmbeddingSimilarity()
    score = sim.similarity(
        "BTC above $70,000 by Dec 31",
        "Bitcoin price over $70K end of December",
    )
"""

from __future__ import annotations

import logging

import numpy as np

logger = logging.getLogger(__name__)

try:
    from sentence_transformers import SentenceTransformer as _SentenceTransformer

    _HAS_TRANSFORMERS = True
except ImportError:
    _SentenceTransformer = None  # type: ignore[assignment,misc]
    _HAS_TRANSFORMERS = False


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    """Cosine similarity between two vectors.

    Returns 0.0 for zero-norm vectors.
    """
    norm_a = np.linalg.norm(a)
    norm_b = np.linalg.norm(b)
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return float(max(0.0, np.dot(a, b) / (norm_a * norm_b)))


class EmbeddingSimilarity:
    """Compute semantic similarity between contract descriptions.

    Parameters
    ----------
    use_transformer:
        If *True* and ``sentence-transformers`` is installed, uses the
        ``all-MiniLM-L6-v2`` model for dense embeddings.  Otherwise falls
        back to sklearn ``TfidfVectorizer`` (stateless, fitted per call).
    """

    def __init__(self, *, use_transformer: bool = False) -> None:
        self._use_transformer = use_transformer and _HAS_TRANSFORMERS
        self._model: _SentenceTransformer | None = None  # type: ignore[valid-type]

        if self._use_transformer:
            # Fail SOFT on a model-load failure (offline / no cache / corrupt
            # download): the whole point of this class is a graceful fallback to
            # TF-IDF, but the import guard (_HAS_TRANSFORMERS) only covers "not
            # installed" — an installed-but-unloadable model would otherwise crash
            # the constructor. Fall back to TF-IDF and keep the invariant
            # ``_use_transformer  ⇔  _model is not None``.
            try:
                self._model = _SentenceTransformer("all-MiniLM-L6-v2")  # type: ignore[misc]
            except Exception:  # noqa: BLE001 — any load failure → TF-IDF fallback
                logger.warning(
                    "sentence-transformers model load failed; falling back to TF-IDF",
                    exc_info=True,
                )
                self._use_transformer = False
                self._model = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def similarity(self, text_a: str, text_b: str) -> float:
        """Cosine similarity between two texts in ``[0, 1]``.

        Returns ``0.0`` if either text is empty or whitespace-only.
        """
        if not text_a or not text_a.strip() or not text_b or not text_b.strip():
            return 0.0

        if self._use_transformer and self._model is not None:
            vecs = self._model.encode([text_a, text_b])
            return _cosine(vecs[0], vecs[1])

        return self._tfidf_similarity(text_a, text_b)

    def find_best_match(
        self,
        query: str,
        candidates: list[str],
    ) -> tuple[int, float]:
        """Find the most similar candidate to *query*.

        Returns ``(best_index, best_score)``.
        Returns ``(-1, 0.0)`` if *candidates* is empty or *query* is
        empty/whitespace-only.
        """
        if not candidates or not query or not query.strip():
            return (-1, 0.0)

        best_idx = -1
        best_score = 0.0
        for i, cand in enumerate(candidates):
            score = self.similarity(query, cand)
            if score > best_score:
                best_score = score
                best_idx = i

        # If all candidates were empty/whitespace, best_idx stays -1
        if best_idx == -1:
            return (-1, 0.0)
        return (best_idx, best_score)

    def similarity_matrix(self, texts: list[str]) -> np.ndarray:
        """NxN pairwise similarity matrix.

        Returns a ``(0, 0)``-shaped array for an empty list.
        """
        n = len(texts)
        if n == 0:
            return np.empty((0, 0), dtype=np.float64)

        if self._use_transformer and self._model is not None:
            vecs = self._model.encode(texts)
            mat = np.zeros((n, n), dtype=np.float64)
            for i in range(n):
                for j in range(i, n):
                    s = _cosine(vecs[i], vecs[j])
                    mat[i, j] = s
                    mat[j, i] = s
            return np.clip(mat, 0.0, 1.0)

        return self._tfidf_similarity_matrix(texts)

    # ------------------------------------------------------------------
    # TF-IDF helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _tfidf_similarity(text_a: str, text_b: str) -> float:
        """Stateless TF-IDF cosine similarity between two texts."""
        from sklearn.feature_extraction.text import TfidfVectorizer

        vectorizer = TfidfVectorizer(
            stop_words="english",
            max_features=5000,
            ngram_range=(1, 2),
        )
        matrix = vectorizer.fit_transform([text_a, text_b])
        vec_a = matrix[0].toarray().flatten()
        vec_b = matrix[1].toarray().flatten()
        return _cosine(vec_a, vec_b)

    @staticmethod
    def _tfidf_similarity_matrix(texts: list[str]) -> np.ndarray:
        """Batch TF-IDF cosine similarity (single fit_transform)."""
        from sklearn.feature_extraction.text import TfidfVectorizer

        n = len(texts)
        vectorizer = TfidfVectorizer(
            stop_words="english",
            max_features=5000,
            ngram_range=(1, 2),
        )
        matrix = vectorizer.fit_transform(texts)
        dense = matrix.toarray()
        result = np.zeros((n, n), dtype=np.float64)
        for i in range(n):
            for j in range(i, n):
                s = _cosine(dense[i], dense[j])
                result[i, j] = s
                result[j, i] = s
        return np.clip(result, 0.0, 1.0)
