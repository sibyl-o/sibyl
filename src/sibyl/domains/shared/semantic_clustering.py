"""Semantic clustering of prediction market contracts via TF-IDF.

Groups contracts into clusters based on textual similarity using
term frequency-inverse document frequency (TF-IDF) vectorization
and k-means clustering.  All linear algebra is pure numpy -- no
sklearn dependency.

Reference:
    Salton, G. & Buckley, C. (1988). Term-weighting approaches in
    automatic text retrieval. *Information Processing & Management*,
    24(5), 513-523.

Usage::

    clusterer = SemanticMarketClusterer()
    result = clusterer.cluster(contracts)
    related = clusterer.find_related(query, contracts, top_k=5)
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SemanticClusterConfig:
    """Configuration for semantic market clusterer."""

    n_clusters: int = 10
    min_similarity: float = 0.7
    max_features: int = 500
    ngram_range: tuple[int, int] = (1, 2)
    min_cluster_size: int = 2


# ---------------------------------------------------------------------------
# Data containers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContractDescription:
    """Describes a prediction market contract for clustering."""

    contract_id: str
    title: str
    description: str = ""
    domain: str = ""


@dataclass
class SemanticClusterResult:
    """Result of clustering prediction market contracts."""

    clusters: dict[int, list[str]] = field(default_factory=dict)
    cluster_labels: dict[str, int] = field(default_factory=dict)
    silhouette_score: float = -1.0
    n_clusters_found: int = 0
    outlier_contracts: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------


class SemanticMarketClusterer:
    """Cluster prediction market contracts by textual similarity.

    Uses TF-IDF vectorization and k-means clustering implemented from
    scratch with numpy.  No scikit-learn dependency.

    Parameters
    ----------
    config : SemanticClusterConfig | None
        Clustering parameters.  ``None`` uses defaults.
    """

    def __init__(self, config: SemanticClusterConfig | None = None) -> None:
        self.config = config or SemanticClusterConfig()
        self._vectorizer: dict[str, int] | None = None
        self._idf: np.ndarray | None = None
        self._fitted = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def cluster(
        self, contracts: list[ContractDescription]
    ) -> SemanticClusterResult:
        """Cluster contracts by textual similarity.

        Parameters
        ----------
        contracts : list[ContractDescription]
            Contracts to cluster.

        Returns
        -------
        SemanticClusterResult
            Cluster assignments, silhouette score, and outliers.
        """
        if len(contracts) == 0:
            logger.info("semantic_cluster.empty_input")
            return SemanticClusterResult()

        if len(contracts) == 1:
            logger.info("semantic_cluster.single_contract")
            return SemanticClusterResult(
                clusters={0: [contracts[0].contract_id]},
                cluster_labels={contracts[0].contract_id: 0},
                silhouette_score=-1.0,
                n_clusters_found=1,
                outlier_contracts=[],
            )

        texts = [self._contract_text(c) for c in contracts]
        X = self._build_tfidf(texts)

        # Cap k at number of documents
        k = min(self.config.n_clusters, len(contracts))
        if k < 2:
            k = 2
        # Also cap k at number of unique rows to avoid degenerate cases
        k = min(k, len(contracts))

        labels = self._kmeans(X, k)

        # Build cluster map
        clusters: dict[int, list[str]] = {}
        cluster_labels: dict[str, int] = {}
        for i, contract in enumerate(contracts):
            lab = int(labels[i])
            clusters.setdefault(lab, []).append(contract.contract_id)
            cluster_labels[contract.contract_id] = lab

        # Identify outliers: contracts in clusters smaller than min_cluster_size
        outlier_contracts: list[str] = []
        for cluster_id, members in list(clusters.items()):
            if len(members) < self.config.min_cluster_size:
                outlier_contracts.extend(members)

        # Silhouette (only meaningful with >= 2 clusters containing data)
        unique_labels = np.unique(labels)
        if len(unique_labels) >= 2:
            sil = self._compute_silhouette(X, labels)
        else:
            sil = -1.0

        result = SemanticClusterResult(
            clusters=clusters,
            cluster_labels=cluster_labels,
            silhouette_score=sil,
            n_clusters_found=len(clusters),
            outlier_contracts=outlier_contracts,
        )

        logger.info(
            "semantic_cluster.done",
            n_contracts=len(contracts),
            n_clusters=result.n_clusters_found,
            silhouette=round(result.silhouette_score, 4),
            n_outliers=len(result.outlier_contracts),
        )
        return result

    def find_related(
        self,
        contract: ContractDescription,
        all_contracts: list[ContractDescription],
        top_k: int = 5,
    ) -> list[tuple[str, float]]:
        """Find the most similar contracts to a query.

        Parameters
        ----------
        contract : ContractDescription
            Query contract.
        all_contracts : list[ContractDescription]
            Corpus of contracts to search.
        top_k : int
            Number of results to return.

        Returns
        -------
        list[tuple[str, float]]
            ``(contract_id, cosine_similarity)`` pairs sorted descending.
        """
        if not all_contracts:
            return []

        texts = [self._contract_text(c) for c in all_contracts]
        query_text = self._contract_text(contract)
        all_texts = texts + [query_text]

        X = self._build_tfidf(all_texts)
        query_vec = X[-1]
        corpus_matrix = X[:-1]

        similarities: list[tuple[str, float]] = []
        for i, c in enumerate(all_contracts):
            if c.contract_id == contract.contract_id:
                continue
            sim = self._cosine_similarity(query_vec, corpus_matrix[i])
            similarities.append((c.contract_id, sim))

        similarities.sort(key=lambda x: x[1], reverse=True)
        return similarities[:top_k]

    # ------------------------------------------------------------------
    # TF-IDF (from scratch)
    # ------------------------------------------------------------------

    def _build_tfidf(self, texts: list[str]) -> np.ndarray:
        """Build TF-IDF matrix from raw texts.

        TF  = count(term, doc) / total_terms(doc)
        IDF = log(N / df(term))

        Returns shape ``(n_docs, n_features)``.
        """
        n_docs = len(texts)
        tokenized = [self._tokenize(t) for t in texts]

        # Build vocabulary from document frequency, capped at max_features
        df_counter: Counter[str] = Counter()
        for tokens in tokenized:
            unique = set(tokens)
            for token in unique:
                df_counter[token] += 1

        # Select top features by document frequency
        most_common = df_counter.most_common(self.config.max_features)
        vocab: dict[str, int] = {
            term: idx for idx, (term, _) in enumerate(most_common)
        }
        n_features = len(vocab)

        if n_features == 0:
            return np.zeros((n_docs, 1), dtype=np.float64)

        # Compute IDF
        idf = np.zeros(n_features, dtype=np.float64)
        for term, idx in vocab.items():
            idf[idx] = math.log((1 + n_docs) / (1 + df_counter[term])) + 1.0

        # Compute TF-IDF matrix
        matrix = np.zeros((n_docs, n_features), dtype=np.float64)
        for doc_idx, tokens in enumerate(tokenized):
            if not tokens:
                continue
            tf_counter = Counter(tokens)
            total = len(tokens)
            for term, count in tf_counter.items():
                if term in vocab:
                    col = vocab[term]
                    tf = count / total
                    matrix[doc_idx, col] = tf * idf[col]

        # L2 normalize each row
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        norms = np.where(norms == 0, 1.0, norms)
        matrix = matrix / norms

        self._vectorizer = vocab
        self._idf = idf
        self._fitted = True
        return matrix

    # ------------------------------------------------------------------
    # K-means (from scratch)
    # ------------------------------------------------------------------

    def _kmeans(
        self, X: np.ndarray, k: int, max_iter: int = 100
    ) -> np.ndarray:
        """Simple k-means clustering.

        Parameters
        ----------
        X : np.ndarray
            Data matrix of shape ``(n, d)``.
        k : int
            Number of clusters.
        max_iter : int
            Maximum iterations.

        Returns
        -------
        np.ndarray
            Integer labels of shape ``(n,)``.
        """
        n = X.shape[0]
        if k >= n:
            return np.arange(n)

        # Initialize centroids via k-means++ style selection
        rng = np.random.default_rng(42)
        centroids = np.empty((k, X.shape[1]), dtype=np.float64)
        first = rng.integers(0, n)
        centroids[0] = X[first]

        for c in range(1, k):
            # Distance to nearest existing centroid
            dists = np.array(
                [
                    np.min(
                        [
                            np.sum((X[i] - centroids[j]) ** 2)
                            for j in range(c)
                        ]
                    )
                    for i in range(n)
                ]
            )
            total = dists.sum()
            if total == 0:
                centroids[c] = X[rng.integers(0, n)]
            else:
                probs = dists / total
                idx = rng.choice(n, p=probs)
                centroids[c] = X[idx]

        labels = np.zeros(n, dtype=np.int64)
        for _ in range(max_iter):
            # Assignment step
            new_labels = np.zeros(n, dtype=np.int64)
            for i in range(n):
                best_dist = np.inf
                for j in range(k):
                    d = np.sum((X[i] - centroids[j]) ** 2)
                    if d < best_dist:
                        best_dist = d
                        new_labels[i] = j

            # Check convergence
            if np.array_equal(new_labels, labels):
                break
            labels = new_labels

            # Update step
            for j in range(k):
                mask = labels == j
                if mask.any():
                    centroids[j] = X[mask].mean(axis=0)

        return labels

    # ------------------------------------------------------------------
    # Similarity helpers
    # ------------------------------------------------------------------

    def _cosine_similarity(self, a: np.ndarray, b: np.ndarray) -> float:
        """Cosine similarity between two vectors.

        Returns ``dot(a, b) / (||a|| * ||b||)``.
        """
        norm_a = np.linalg.norm(a)
        norm_b = np.linalg.norm(b)
        if norm_a == 0 or norm_b == 0:
            return 0.0
        return float(np.dot(a, b) / (norm_a * norm_b))

    def _compute_silhouette(
        self, X: np.ndarray, labels: np.ndarray
    ) -> float:
        """Simplified silhouette score (mean over all samples).

        For each sample *i*:
        - *a(i)*: mean distance to other points in same cluster
        - *b(i)*: mean distance to nearest other cluster
        - *s(i)* = (b - a) / max(a, b)

        Returns mean *s(i)* over all samples.
        """
        n = X.shape[0]
        unique_labels = np.unique(labels)

        if len(unique_labels) < 2:
            return -1.0

        scores = np.zeros(n, dtype=np.float64)
        for i in range(n):
            same_mask = labels == labels[i]
            same_mask[i] = False  # exclude self
            same_count = same_mask.sum()

            if same_count == 0:
                scores[i] = 0.0
                continue

            # a(i): mean intra-cluster distance
            diffs_a = X[same_mask] - X[i]
            a_i = np.mean(np.sqrt(np.sum(diffs_a**2, axis=1)))

            # b(i): min mean distance to other clusters
            b_i = np.inf
            for lab in unique_labels:
                if lab == labels[i]:
                    continue
                other_mask = labels == lab
                if not other_mask.any():
                    continue
                diffs_b = X[other_mask] - X[i]
                mean_dist = np.mean(np.sqrt(np.sum(diffs_b**2, axis=1)))
                if mean_dist < b_i:
                    b_i = mean_dist

            if b_i == np.inf:
                scores[i] = 0.0
            else:
                denom = max(a_i, b_i)
                scores[i] = (b_i - a_i) / denom if denom > 0 else 0.0

        return float(np.mean(scores))

    # ------------------------------------------------------------------
    # Tokenization
    # ------------------------------------------------------------------

    def _tokenize(self, text: str) -> list[str]:
        """Tokenize text into unigrams and optionally bigrams.

        Lowercases, strips punctuation, and generates n-grams
        according to ``config.ngram_range``.
        """
        words = text.lower().split()
        # Strip punctuation
        words = [w.strip(".,;:!?\"'()-[]{}") for w in words]
        words = [w for w in words if w]

        tokens: list[str] = []
        min_n, max_n = self.config.ngram_range

        if min_n <= 1 <= max_n:
            tokens.extend(words)

        if min_n <= 2 <= max_n and len(words) >= 2:
            for i in range(len(words) - 1):
                tokens.append(f"{words[i]} {words[i + 1]}")

        return tokens

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _contract_text(c: ContractDescription) -> str:
        """Combine contract fields into a single text."""
        parts = [c.title]
        if c.description:
            parts.append(c.description)
        if c.domain:
            parts.append(c.domain)
        return " ".join(parts)
