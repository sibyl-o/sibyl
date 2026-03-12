"""Tests for FinancialPatternRetriever — RAG-style time series pattern matching."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.crypto.rag_retriever import (
    FinancialPatternRetriever,
    RetrieverConfig,
)


@pytest.fixture
def prices_and_outcomes() -> tuple[np.ndarray, np.ndarray]:
    """200-length synthetic price series with binary outcomes."""
    rng = np.random.RandomState(42)
    prices = 100.0 + np.cumsum(rng.randn(200) * 0.5)
    outcomes = (rng.rand(200) > 0.5).astype(float)
    return prices, outcomes


@pytest.fixture
def built_retriever(
    prices_and_outcomes: tuple[np.ndarray, np.ndarray],
) -> FinancialPatternRetriever:
    """Retriever with default config, index already built."""
    prices, outcomes = prices_and_outcomes
    retriever = FinancialPatternRetriever()
    retriever.build_index(prices, outcomes)
    return retriever


class TestConfigDefaults:
    def test_config_defaults(self) -> None:
        cfg = RetrieverConfig()
        assert cfg.embedding_dim == 64
        assert cfg.n_neighbors == 5
        assert cfg.min_similarity == 0.3
        assert cfg.window_size == 30
        assert cfg.stride == 5


class TestBuildIndex:
    def test_build_index(
        self,
        prices_and_outcomes: tuple[np.ndarray, np.ndarray],
    ) -> None:
        prices, outcomes = prices_and_outcomes
        cfg = RetrieverConfig(window_size=30, stride=5, embedding_dim=16)
        retriever = FinancialPatternRetriever(cfg)
        retriever.build_index(prices, outcomes)

        expected_n = len(range(0, len(prices) - cfg.window_size + 1, cfg.stride))
        assert retriever._embeddings is not None
        assert retriever._embeddings.shape == (expected_n, cfg.embedding_dim)
        assert retriever._outcomes is not None
        assert retriever._outcomes.shape == (expected_n,)
        assert retriever._patterns is not None
        assert retriever._patterns.shape == (expected_n, cfg.window_size)
        assert retriever._built is True

    def test_build_index_too_short_raises(self) -> None:
        prices = np.ones(10)
        outcomes = np.ones(10)
        retriever = FinancialPatternRetriever(RetrieverConfig(window_size=30))
        with pytest.raises(ValueError, match="window_size"):
            retriever.build_index(prices, outcomes)

    def test_build_skips_pca_when_dim_large(self) -> None:
        """When embedding_dim >= window_size, PCA is skipped."""
        prices = np.cumsum(np.random.RandomState(7).randn(100))
        outcomes = np.random.RandomState(7).rand(100)
        cfg = RetrieverConfig(window_size=10, stride=5, embedding_dim=20)
        retriever = FinancialPatternRetriever(cfg)
        retriever.build_index(prices, outcomes)

        assert retriever._pca_components is None
        # Embeddings have window_size columns (no reduction)
        assert retriever._embeddings.shape[1] == cfg.window_size  # type: ignore[union-attr]


class TestRetrieve:
    def test_retrieve_returns_sorted(
        self,
        built_retriever: FinancialPatternRetriever,
    ) -> None:
        query = built_retriever._patterns[0]  # type: ignore[index]
        results = built_retriever.retrieve(query, k=5)
        assert len(results) > 0
        # Similarities should be in descending order
        sims = [r.similarity for r in results]
        assert sims == sorted(sims, reverse=True)

    def test_retrieve_before_build_raises(self) -> None:
        retriever = FinancialPatternRetriever()
        with pytest.raises(RuntimeError, match="not built"):
            retriever.retrieve(np.zeros(30))


class TestPredict:
    def test_predict_from_retrieval(
        self,
        built_retriever: FinancialPatternRetriever,
    ) -> None:
        query = built_retriever._patterns[0]  # type: ignore[index]
        pred = built_retriever.predict_from_retrieval(query)
        assert 0.0 <= pred <= 1.0

    def test_predict_no_match_returns_default(self) -> None:
        """With a very high min_similarity, no matches → returns 0.5."""
        prices = np.cumsum(np.random.RandomState(99).randn(200))
        outcomes = np.random.RandomState(99).rand(200)
        cfg = RetrieverConfig(min_similarity=0.9999, window_size=30, stride=5)
        retriever = FinancialPatternRetriever(cfg)
        retriever.build_index(prices, outcomes)

        # Use a random unrelated query
        rng = np.random.RandomState(123)
        query = rng.randn(30) * 100
        pred = retriever.predict_from_retrieval(query)
        assert pred == pytest.approx(0.5)


class TestMinSimilarityFilter:
    def test_min_similarity_filter(
        self,
        prices_and_outcomes: tuple[np.ndarray, np.ndarray],
    ) -> None:
        prices, outcomes = prices_and_outcomes

        cfg_low = RetrieverConfig(min_similarity=0.0, window_size=30, stride=5)
        retriever_low = FinancialPatternRetriever(cfg_low)
        retriever_low.build_index(prices, outcomes)

        cfg_high = RetrieverConfig(min_similarity=0.8, window_size=30, stride=5)
        retriever_high = FinancialPatternRetriever(cfg_high)
        retriever_high.build_index(prices, outcomes)

        query = prices[:30]
        results_low = retriever_low.retrieve(query, k=50)
        results_high = retriever_high.retrieve(query, k=50)

        # Higher threshold should produce fewer or equal results
        assert len(results_high) <= len(results_low)
        # All results from high threshold should meet the bar
        for r in results_high:
            assert r.similarity >= 0.8


class TestSaveLoad:
    def test_save_load_roundtrip(
        self,
        built_retriever: FinancialPatternRetriever,
        tmp_path: object,
    ) -> None:
        save_dir = str(tmp_path / "retriever")  # type: ignore[operator]
        built_retriever.save(save_dir)

        loaded = FinancialPatternRetriever.load(save_dir)

        assert loaded._built is True
        assert loaded.config.embedding_dim == built_retriever.config.embedding_dim
        assert loaded.config.n_neighbors == built_retriever.config.n_neighbors
        assert loaded.config.window_size == built_retriever.config.window_size

        # Predictions should match
        query = built_retriever._patterns[0]  # type: ignore[index]
        pred_orig = built_retriever.predict_from_retrieval(query)
        pred_loaded = loaded.predict_from_retrieval(query)
        assert pred_orig == pytest.approx(pred_loaded, abs=1e-10)
