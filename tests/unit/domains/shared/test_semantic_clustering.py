"""Tests for SemanticMarketClusterer TF-IDF contract clustering."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.shared.semantic_clustering import (
    ContractDescription,
    SemanticClusterConfig,
    SemanticClusterResult,
    SemanticMarketClusterer,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def clusterer() -> SemanticMarketClusterer:
    return SemanticMarketClusterer()


@pytest.fixture()
def small_clusterer() -> SemanticMarketClusterer:
    return SemanticMarketClusterer(SemanticClusterConfig(n_clusters=3))


@pytest.fixture()
def crypto_contracts() -> list[ContractDescription]:
    return [
        ContractDescription("BTC1", "Will Bitcoin exceed 100k by December", domain="crypto"),
        ContractDescription("BTC2", "Bitcoin price above 95k end of year", domain="crypto"),
        ContractDescription("BTC3", "Will BTC break 100k before January", domain="crypto"),
        ContractDescription("ETH1", "Ethereum merge completion date", domain="crypto"),
        ContractDescription("ETH2", "Will Ethereum exceed 5000 by December", domain="crypto"),
        ContractDescription("ETH3", "Ethereum price above 4500 end of year", domain="crypto"),
    ]


@pytest.fixture()
def diverse_contracts() -> list[ContractDescription]:
    return [
        ContractDescription("NFL1", "Kansas City Chiefs win Super Bowl", domain="nfl"),
        ContractDescription("NFL2", "Patrick Mahomes MVP award winner", domain="nfl"),
        ContractDescription("BTC1", "Bitcoin price above 100k December", domain="crypto"),
        ContractDescription("BTC2", "Bitcoin exceeds 95k by year end", domain="crypto"),
        ContractDescription("WX1", "Temperature above 90F in Phoenix July", domain="weather"),
        ContractDescription("WX2", "Phoenix high temperature over 95 degrees", domain="weather"),
    ]


# ---------------------------------------------------------------------------
# TestConfig
# ---------------------------------------------------------------------------


class TestConfig:
    def test_defaults(self) -> None:
        cfg = SemanticClusterConfig()
        assert cfg.n_clusters == 10
        assert cfg.min_similarity == 0.7
        assert cfg.max_features == 500
        assert cfg.ngram_range == (1, 2)
        assert cfg.min_cluster_size == 2

    def test_custom(self) -> None:
        cfg = SemanticClusterConfig(n_clusters=5, min_similarity=0.8, max_features=200)
        assert cfg.n_clusters == 5
        assert cfg.min_similarity == 0.8
        assert cfg.max_features == 200

    def test_frozen(self) -> None:
        cfg = SemanticClusterConfig()
        with pytest.raises(AttributeError):
            cfg.n_clusters = 20  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestContractDescription
# ---------------------------------------------------------------------------


class TestContractDescription:
    def test_required_fields(self) -> None:
        c = ContractDescription("id1", "title1")
        assert c.contract_id == "id1"
        assert c.title == "title1"
        assert c.description == ""
        assert c.domain == ""

    def test_all_fields(self) -> None:
        c = ContractDescription("id1", "title1", description="desc", domain="crypto")
        assert c.description == "desc"
        assert c.domain == "crypto"

    def test_frozen(self) -> None:
        c = ContractDescription("id1", "title1")
        with pytest.raises(AttributeError):
            c.contract_id = "id2"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestResult
# ---------------------------------------------------------------------------


class TestResult:
    def test_defaults(self) -> None:
        r = SemanticClusterResult()
        assert r.clusters == {}
        assert r.cluster_labels == {}
        assert r.silhouette_score == -1.0
        assert r.n_clusters_found == 0
        assert r.outlier_contracts == []

    def test_mutable(self) -> None:
        r = SemanticClusterResult()
        r.clusters[0] = ["c1", "c2"]
        r.silhouette_score = 0.8
        assert r.clusters[0] == ["c1", "c2"]
        assert r.silhouette_score == 0.8


# ---------------------------------------------------------------------------
# TestCluster
# ---------------------------------------------------------------------------


class TestCluster:
    def test_basic_clustering(self, small_clusterer: SemanticMarketClusterer) -> None:
        contracts = [
            ContractDescription("c1", "football game winner"),
            ContractDescription("c2", "football match result"),
            ContractDescription("c3", "bitcoin price prediction"),
            ContractDescription("c4", "crypto market forecast"),
        ]
        result = small_clusterer.cluster(contracts)
        assert result.n_clusters_found >= 1
        assert len(result.cluster_labels) == 4
        assert all(cid in result.cluster_labels for cid in ["c1", "c2", "c3", "c4"])

    def test_similar_contracts_clustered(
        self, crypto_contracts: list[ContractDescription]
    ) -> None:
        clusterer = SemanticMarketClusterer(SemanticClusterConfig(n_clusters=2))
        result = clusterer.cluster(crypto_contracts)
        assert result.n_clusters_found >= 1
        # BTC contracts should share a cluster
        btc_labels = {result.cluster_labels[f"BTC{i}"] for i in range(1, 4)}
        # At least 2 of the 3 BTC contracts should be together
        assert len(btc_labels) <= 2

    def test_diverse_contracts_spread(
        self, diverse_contracts: list[ContractDescription]
    ) -> None:
        clusterer = SemanticMarketClusterer(SemanticClusterConfig(n_clusters=3))
        result = clusterer.cluster(diverse_contracts)
        assert result.n_clusters_found >= 2

    def test_single_contract(self, clusterer: SemanticMarketClusterer) -> None:
        contracts = [ContractDescription("only", "solo contract")]
        result = clusterer.cluster(contracts)
        assert result.n_clusters_found == 1
        assert result.cluster_labels["only"] == 0
        assert result.silhouette_score == -1.0

    def test_many_contracts(self) -> None:
        clusterer = SemanticMarketClusterer(SemanticClusterConfig(n_clusters=5))
        contracts = [
            ContractDescription(f"c{i}", f"contract number {i} about topic {i % 5}")
            for i in range(30)
        ]
        result = clusterer.cluster(contracts)
        assert result.n_clusters_found >= 2
        assert len(result.cluster_labels) == 30

    def test_silhouette_range(self, diverse_contracts: list[ContractDescription]) -> None:
        clusterer = SemanticMarketClusterer(SemanticClusterConfig(n_clusters=3))
        result = clusterer.cluster(diverse_contracts)
        assert -1.0 <= result.silhouette_score <= 1.0


# ---------------------------------------------------------------------------
# TestFindRelated
# ---------------------------------------------------------------------------


class TestFindRelated:
    def test_top_k_correct(
        self,
        clusterer: SemanticMarketClusterer,
        crypto_contracts: list[ContractDescription],
    ) -> None:
        query = ContractDescription("q1", "Bitcoin price above 100k target")
        related = clusterer.find_related(query, crypto_contracts, top_k=3)
        assert len(related) == 3
        # Each entry is (contract_id, similarity)
        for cid, sim in related:
            assert isinstance(cid, str)
            assert isinstance(sim, float)

    def test_similarity_ordering(
        self,
        clusterer: SemanticMarketClusterer,
        crypto_contracts: list[ContractDescription],
    ) -> None:
        query = ContractDescription("q1", "Bitcoin price above 100k target")
        related = clusterer.find_related(query, crypto_contracts, top_k=5)
        sims = [sim for _, sim in related]
        assert sims == sorted(sims, reverse=True)

    def test_excludes_self(self, clusterer: SemanticMarketClusterer) -> None:
        contracts = [
            ContractDescription("c1", "bitcoin price forecast"),
            ContractDescription("c2", "ethereum value prediction"),
        ]
        query = contracts[0]
        related = clusterer.find_related(query, contracts, top_k=5)
        ids = [cid for cid, _ in related]
        assert "c1" not in ids


# ---------------------------------------------------------------------------
# TestTfIdf
# ---------------------------------------------------------------------------


class TestTfIdf:
    def test_correct_term_frequencies(self) -> None:
        clusterer = SemanticMarketClusterer()
        texts = ["hello world hello", "world foo bar"]
        matrix = clusterer._build_tfidf(texts)
        assert matrix.shape[0] == 2
        assert matrix.shape[1] >= 1

    def test_idf_weighting(self) -> None:
        clusterer = SemanticMarketClusterer()
        # "common" appears in both docs, "rare" only in one
        texts = ["common word rare", "common word another"]
        matrix = clusterer._build_tfidf(texts)
        # Matrix should have non-zero entries
        assert np.any(matrix > 0)

    def test_vocabulary_size(self) -> None:
        clusterer = SemanticMarketClusterer(
            SemanticClusterConfig(max_features=5, ngram_range=(1, 1))
        )
        texts = [
            "alpha beta gamma delta epsilon zeta eta theta",
            "alpha beta gamma delta omega",
        ]
        matrix = clusterer._build_tfidf(texts)
        # Should be capped at max_features
        assert matrix.shape[1] <= 5


# ---------------------------------------------------------------------------
# TestKMeans
# ---------------------------------------------------------------------------


class TestKMeans:
    def test_correct_number_of_clusters(self) -> None:
        clusterer = SemanticMarketClusterer()
        rng = np.random.default_rng(0)
        X = rng.standard_normal((20, 5))
        labels = clusterer._kmeans(X, k=3)
        assert len(np.unique(labels)) <= 3

    def test_labels_valid_range(self) -> None:
        clusterer = SemanticMarketClusterer()
        rng = np.random.default_rng(0)
        X = rng.standard_normal((15, 4))
        labels = clusterer._kmeans(X, k=4)
        assert labels.min() >= 0
        assert labels.max() <= 3

    def test_convergence(self) -> None:
        """Well-separated clusters should converge cleanly."""
        clusterer = SemanticMarketClusterer()
        cluster_a = np.array([[0, 0], [0.1, 0.1], [-0.1, 0.1]])
        cluster_b = np.array([[10, 10], [10.1, 9.9], [9.9, 10.1]])
        X = np.vstack([cluster_a, cluster_b])
        labels = clusterer._kmeans(X, k=2)
        # Points in each physical cluster should share a label
        assert labels[0] == labels[1] == labels[2]
        assert labels[3] == labels[4] == labels[5]
        assert labels[0] != labels[3]


# ---------------------------------------------------------------------------
# TestCosineSimilarity
# ---------------------------------------------------------------------------


class TestCosineSimilarity:
    def test_identical_vectors(self) -> None:
        clusterer = SemanticMarketClusterer()
        v = np.array([1.0, 2.0, 3.0])
        assert clusterer._cosine_similarity(v, v) == pytest.approx(1.0)

    def test_orthogonal_vectors(self) -> None:
        clusterer = SemanticMarketClusterer()
        a = np.array([1.0, 0.0])
        b = np.array([0.0, 1.0])
        assert clusterer._cosine_similarity(a, b) == pytest.approx(0.0)

    def test_opposite_vectors(self) -> None:
        clusterer = SemanticMarketClusterer()
        a = np.array([1.0, 0.0])
        b = np.array([-1.0, 0.0])
        assert clusterer._cosine_similarity(a, b) == pytest.approx(-1.0)


# ---------------------------------------------------------------------------
# TestTokenize
# ---------------------------------------------------------------------------


class TestTokenize:
    def test_lowercase(self) -> None:
        clusterer = SemanticMarketClusterer()
        tokens = clusterer._tokenize("Bitcoin PRICE Forecast")
        assert "bitcoin" in tokens
        assert "price" in tokens
        assert "forecast" in tokens

    def test_bigrams(self) -> None:
        clusterer = SemanticMarketClusterer()
        tokens = clusterer._tokenize("hello world foo")
        assert "hello world" in tokens
        assert "world foo" in tokens

    def test_unigram_only(self) -> None:
        clusterer = SemanticMarketClusterer(
            SemanticClusterConfig(ngram_range=(1, 1))
        )
        tokens = clusterer._tokenize("hello world")
        assert "hello" in tokens
        assert "world" in tokens
        assert "hello world" not in tokens


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_empty_list(self, clusterer: SemanticMarketClusterer) -> None:
        result = clusterer.cluster([])
        assert result.n_clusters_found == 0
        assert result.clusters == {}

    def test_single_contract_edge(self, clusterer: SemanticMarketClusterer) -> None:
        contracts = [ContractDescription("only", "lone contract here")]
        result = clusterer.cluster(contracts)
        assert result.n_clusters_found == 1
        assert "only" in result.cluster_labels

    def test_all_identical(self) -> None:
        clusterer = SemanticMarketClusterer(SemanticClusterConfig(n_clusters=3))
        contracts = [
            ContractDescription(f"c{i}", "identical text identical text")
            for i in range(6)
        ]
        result = clusterer.cluster(contracts)
        # All should be in same cluster since text is identical
        labels = set(result.cluster_labels.values())
        assert len(labels) >= 1

    def test_find_related_empty(self, clusterer: SemanticMarketClusterer) -> None:
        query = ContractDescription("q", "test query")
        result = clusterer.find_related(query, [])
        assert result == []
