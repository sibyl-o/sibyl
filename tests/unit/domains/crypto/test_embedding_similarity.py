"""Tests for EmbeddingSimilarity (TF-IDF + optional transformer mode)."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.crypto.embedding_similarity import (
    _HAS_TRANSFORMERS,
    EmbeddingSimilarity,
    _cosine,
)

# ---------------------------------------------------------------------------
# _cosine helper
# ---------------------------------------------------------------------------


class TestCosineHelper:
    def test_zero_vector_returns_zero(self):
        a = np.array([0.0, 0.0, 0.0])
        b = np.array([1.0, 2.0, 3.0])
        assert _cosine(a, b) == 0.0

    def test_both_zero_vectors(self):
        a = np.zeros(3)
        b = np.zeros(3)
        assert _cosine(a, b) == 0.0

    def test_parallel_vectors_return_one(self):
        a = np.array([1.0, 2.0, 3.0])
        b = np.array([2.0, 4.0, 6.0])
        assert _cosine(a, b) == pytest.approx(1.0, abs=1e-9)

    def test_orthogonal_vectors_return_zero(self):
        a = np.array([1.0, 0.0])
        b = np.array([0.0, 1.0])
        assert _cosine(a, b) == pytest.approx(0.0, abs=1e-9)

    def test_identical_vectors(self):
        a = np.array([3.0, 4.0])
        assert _cosine(a, a) == pytest.approx(1.0, abs=1e-9)

    def test_negative_cosine_clamped_to_zero(self):
        """Opposite vectors would give -1.0 but we clamp to max(0.0, ...)."""
        a = np.array([1.0, 0.0])
        b = np.array([-1.0, 0.0])
        assert _cosine(a, b) == 0.0


# ---------------------------------------------------------------------------
# TF-IDF mode (default)
# ---------------------------------------------------------------------------


class TestTfidfSimilarity:
    @pytest.fixture()
    def sim(self) -> EmbeddingSimilarity:
        return EmbeddingSimilarity(use_transformer=False)

    def test_identical_texts_high_similarity(self, sim: EmbeddingSimilarity):
        text = "Bitcoin price above $70,000 by December 31"
        score = sim.similarity(text, text)
        assert score == pytest.approx(1.0, abs=0.01)

    def test_completely_different_texts_low_similarity(self, sim: EmbeddingSimilarity):
        a = "Bitcoin cryptocurrency blockchain mining"
        b = "quantum physics particle accelerator neutron"
        score = sim.similarity(a, b)
        assert score < 0.3

    def test_similar_texts_sharing_tokens(self, sim: EmbeddingSimilarity):
        """Texts sharing key tokens (Bitcoin, price, $70,000) score higher."""
        a = "Bitcoin price above $70,000 by December"
        b = "Bitcoin price over $70,000 end of December"
        score = sim.similarity(a, b)
        assert score > 0.3

    def test_empty_text_returns_zero(self, sim: EmbeddingSimilarity):
        assert sim.similarity("", "some text") == 0.0
        assert sim.similarity("some text", "") == 0.0

    def test_whitespace_only_returns_zero(self, sim: EmbeddingSimilarity):
        assert sim.similarity("   ", "some text") == 0.0
        assert sim.similarity("some text", "  \t\n  ") == 0.0

    def test_both_empty_returns_zero(self, sim: EmbeddingSimilarity):
        assert sim.similarity("", "") == 0.0

    def test_non_negative(self, sim: EmbeddingSimilarity):
        pairs = [
            ("Bitcoin above $70,000", "Ethereum above $4,000"),
            ("rain tomorrow", "stock market crash"),
            ("hello world", "goodbye moon"),
        ]
        for a, b in pairs:
            assert sim.similarity(a, b) >= 0.0

    def test_no_shared_tokens_returns_zero(self, sim: EmbeddingSimilarity):
        """Texts with zero token overlap yield 0.0 in TF-IDF."""
        # BTC vs Bitcoin are different tokens, $70K vs $4,000 are different
        a = "BTC above $70K"
        b = "Bitcoin over $4,000"
        score = sim.similarity(a, b)
        assert score == pytest.approx(0.0, abs=0.01)


# ---------------------------------------------------------------------------
# Contract use-case tests
# ---------------------------------------------------------------------------


class TestContractUseCases:
    @pytest.fixture()
    def sim(self) -> EmbeddingSimilarity:
        return EmbeddingSimilarity()

    def test_same_contract_different_phrasing_with_shared_tokens(self, sim: EmbeddingSimilarity):
        """Contracts sharing 'Bitcoin', '$70,000', 'December' score well."""
        a = "Will Bitcoin be above $70,000 on December 31?"
        b = "Bitcoin above $70,000 at year-end settlement"
        score = sim.similarity(a, b)
        assert score > 0.2

    def test_same_asset_same_strike_higher_than_different(self, sim: EmbeddingSimilarity):
        """Same-asset contracts with matching tokens beat different-asset ones."""
        # Same asset + same strike tokens
        same = sim.similarity(
            "BTC above $70,000 on December 31",
            "BTC above $70,000 by end of year",
        )
        # Different asset, different strike
        diff = sim.similarity(
            "Bitcoin above $70,000",
            "Ethereum above $4,000",
        )
        assert same > diff

    def test_kalshi_vs_polymarket_shared_tokens(self, sim: EmbeddingSimilarity):
        """Cross-exchange matching works when key tokens overlap."""
        kalshi = "Will the price of Bitcoin be above $70,000 on December 31?"
        poly = "Bitcoin above $70,000 at year-end December settlement"
        score = sim.similarity(kalshi, poly)
        assert score > 0.1

    def test_tfidf_limitation_different_abbreviations(self, sim: EmbeddingSimilarity):
        """TF-IDF cannot equate 'BTC' with 'Bitcoin' — this is a known
        limitation and the reason for the optional transformer mode."""
        a = "BTC above $70,000"
        b = "Bitcoin over $70K"
        score = sim.similarity(a, b)
        # These share zero tokens after TF-IDF tokenization
        assert score < 0.1


# ---------------------------------------------------------------------------
# find_best_match
# ---------------------------------------------------------------------------


class TestFindBestMatch:
    @pytest.fixture()
    def sim(self) -> EmbeddingSimilarity:
        return EmbeddingSimilarity()

    def test_returns_correct_best_index(self, sim: EmbeddingSimilarity):
        query = "Bitcoin above $70,000 by December"
        candidates = [
            "Ethereum above $4,000 by March",
            "Bitcoin price above $70,000 end of December",
            "Will it rain tomorrow in New York?",
        ]
        idx, score = sim.find_best_match(query, candidates)
        assert idx == 1
        assert score > 0.0

    def test_empty_candidates_returns_sentinel(self, sim: EmbeddingSimilarity):
        idx, score = sim.find_best_match("some query", [])
        assert idx == -1
        assert score == 0.0

    def test_empty_query_returns_sentinel(self, sim: EmbeddingSimilarity):
        idx, score = sim.find_best_match("", ["candidate"])
        assert idx == -1
        assert score == 0.0

    def test_whitespace_query_returns_sentinel(self, sim: EmbeddingSimilarity):
        idx, score = sim.find_best_match("   ", ["candidate"])
        assert idx == -1
        assert score == 0.0

    def test_single_candidate_with_shared_tokens(self, sim: EmbeddingSimilarity):
        idx, score = sim.find_best_match(
            "Bitcoin prediction",
            ["Bitcoin forecast"],
        )
        assert idx == 0
        assert score > 0.0

    def test_all_empty_candidates(self, sim: EmbeddingSimilarity):
        idx, score = sim.find_best_match("Bitcoin", ["", "  ", "\t"])
        # All candidates produce 0.0 similarity
        assert idx == -1
        assert score == 0.0


# ---------------------------------------------------------------------------
# similarity_matrix
# ---------------------------------------------------------------------------


class TestSimilarityMatrix:
    @pytest.fixture()
    def sim(self) -> EmbeddingSimilarity:
        return EmbeddingSimilarity()

    def test_empty_list_returns_zero_shape(self, sim: EmbeddingSimilarity):
        mat = sim.similarity_matrix([])
        assert mat.shape == (0, 0)

    def test_single_text_self_similarity(self, sim: EmbeddingSimilarity):
        mat = sim.similarity_matrix(["Bitcoin price above $70K"])
        assert mat.shape == (1, 1)
        assert mat[0, 0] == pytest.approx(1.0, abs=0.01)

    def test_diagonal_is_self_similarity(self, sim: EmbeddingSimilarity):
        texts = [
            "Bitcoin above $70,000",
            "Ethereum above $4,000",
            "Weather forecast for rain",
        ]
        mat = sim.similarity_matrix(texts)
        assert mat.shape == (3, 3)
        for i in range(3):
            assert mat[i, i] == pytest.approx(1.0, abs=0.01)

    def test_symmetric(self, sim: EmbeddingSimilarity):
        texts = [
            "Bitcoin above seventy thousand",
            "Ethereum over four thousand",
            "NFL game score prediction",
        ]
        mat = sim.similarity_matrix(texts)
        for i in range(len(texts)):
            for j in range(len(texts)):
                assert mat[i, j] == pytest.approx(mat[j, i], abs=1e-9)

    def test_all_non_negative(self, sim: EmbeddingSimilarity):
        texts = ["Bitcoin above $70K", "Ethereum below $3K", "Rain in NYC"]
        mat = sim.similarity_matrix(texts)
        assert np.all(mat >= 0.0)

    def test_matrix_values_bounded_zero_to_one(self, sim: EmbeddingSimilarity):
        texts = [
            "Bitcoin price above $70,000",
            "Bitcoin price below $60,000",
            "Ethereum price above $4,000",
        ]
        mat = sim.similarity_matrix(texts)
        assert np.all(mat >= 0.0)
        assert np.all(mat <= 1.0 + 1e-9)


# ---------------------------------------------------------------------------
# Transformer mode (only verifies guard; model not expected in CI)
# ---------------------------------------------------------------------------


class TestTransformerGuard:
    def test_defaults_to_tfidf_when_transformer_not_requested(self):
        sim = EmbeddingSimilarity(use_transformer=False)
        assert sim._use_transformer is False
        assert sim._model is None

    def test_falls_back_to_tfidf_when_transformers_unavailable(self):
        """Even with use_transformer=True, construction must NEVER crash and must
        gracefully fall back to TF-IDF whenever the transformer is unusable —
        whether the library is not installed OR the model cannot load (offline /
        no cache). The invariant is ``_use_transformer  ⇔  _model is not None``.
        """
        sim = EmbeddingSimilarity(use_transformer=True)  # must not raise
        # Consistency: the flag is set iff a model actually loaded.
        assert sim._use_transformer == (sim._model is not None)
        if not _HAS_TRANSFORMERS:
            # Library absent → definitely disabled.
            assert sim._use_transformer is False
            assert sim._model is None
        # Either way, similarity still works via the TF-IDF fallback.
        assert 0.0 <= sim.similarity("BTC above 70k", "Bitcoin over $70K") <= 1.0

    def test_has_transformers_flag_is_bool(self):
        assert isinstance(_HAS_TRANSFORMERS, bool)
