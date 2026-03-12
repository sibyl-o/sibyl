"""Tests for Text Baseline Expert."""

from __future__ import annotations

import pytest

from sibyl.domains.shared.text_baseline import (
    TextBaselineConfig,
    TextBaselineExpert,
)


class TestTextBaselineUnfitted:
    """Unfitted expert returns uninformative prior."""

    def test_unfitted_returns_half(self):
        expert = TextBaselineExpert()
        assert expert.predict("Will BTC hit 100k?") == 0.5

    def test_name(self):
        expert = TextBaselineExpert()
        assert expert.name == "text_baseline"

    def test_load_missing_file(self):
        config = TextBaselineConfig(history_path="/nonexistent/path.parquet")
        expert = TextBaselineExpert(config)
        expert.load()
        assert expert.predict("anything") == 0.5


class TestTextBaselineFitted:
    """Fitted expert returns similarity-weighted predictions."""

    @pytest.fixture()
    def expert(self):
        titles = [
            "Will Bitcoin price exceed 50000 by end of March?",
            "Will Bitcoin price exceed 60000 by end of April?",
            "Will Bitcoin price exceed 70000 by end of May?",
            "Will the Fed raise interest rates in June?",
            "Will the Fed raise interest rates in July?",
            "Will it rain in New York tomorrow?",
        ]
        outcomes = [1.0, 1.0, 0.0, 0.0, 1.0, 0.0]
        exp = TextBaselineExpert()
        exp.fit(titles, outcomes)
        return exp

    def test_similar_title_near_history(self, expert):
        """Bitcoin query should be influenced by Bitcoin history."""
        prob = expert.predict("Will Bitcoin price exceed 55000 by end of March?")
        assert 0.3 < prob < 0.9

    def test_dissimilar_returns_prior_with_strict_filter(self):
        """Completely unrelated query filtered by high min_similarity."""
        config = TextBaselineConfig(min_similarity=0.3)
        strict = TextBaselineExpert(config)
        strict.fit(
            ["Bitcoin price prediction market contract"],
            [1.0],
        )
        prob = strict.predict("quantum computing patent filing deadline")
        assert prob == 0.5

    def test_k_limit(self):
        """Only top-k neighbors used."""
        titles = [f"Bitcoin price target {i}" for i in range(20)]
        outcomes = [1.0] * 10 + [0.0] * 10
        config = TextBaselineConfig(k_neighbors=5)
        expert = TextBaselineExpert(config)
        expert.fit(titles, outcomes)
        prob = expert.predict("Bitcoin price target 3")
        assert isinstance(prob, float)
        assert 0.0 <= prob <= 1.0

    def test_min_similarity_filter(self):
        """High min_similarity filters out weak matches."""
        config = TextBaselineConfig(min_similarity=0.99)
        expert = TextBaselineExpert(config)
        expert.fit(["exact match test"], [1.0])
        prob = expert.predict("completely different query")
        assert prob == 0.5

    def test_fit_validation(self):
        """Mismatched lengths raise ValueError."""
        expert = TextBaselineExpert()
        with pytest.raises(ValueError, match="equal length"):
            expert.fit(["a", "b"], [1.0])
        with pytest.raises(ValueError, match="at least one"):
            expert.fit([], [])
