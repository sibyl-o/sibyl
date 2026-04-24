"""Tests for the Lazy Prices 10-K / 10-Q diff scorer."""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.research.filing_parser import FilingSections
from sibyl.research.lazy_prices import (
    MDNA_WEIGHT,
    RISK_FACTOR_WEIGHT,
    diff_filings,
    token_similarity,
    tokenize,
)

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "sec"


def read(name: str) -> str:
    return (FIXTURES / name).read_text()


# ---------------------------------------------------------------------------
# Tokenizer + similarity
# ---------------------------------------------------------------------------


def test_tokenize_basic():
    assert tokenize("Hello World! It's fine.") == ["hello", "world", "it's", "fine"]


def test_tokenize_empty():
    assert tokenize("") == []


def test_token_similarity_identical():
    assert token_similarity("hello world", "hello world") == 1.0


def test_token_similarity_disjoint():
    # No shared tokens -> 0.0 ratio
    assert token_similarity("alpha beta", "gamma delta") == 0.0


def test_token_similarity_partial():
    sim = token_similarity("the quick brown fox", "the quick red fox")
    assert 0.3 < sim < 1.0


def test_token_similarity_empty_both():
    assert token_similarity("", "") == 1.0


def test_token_similarity_empty_one():
    assert token_similarity("a b", "") == 0.0


# ---------------------------------------------------------------------------
# diff_filings
# ---------------------------------------------------------------------------


def test_weights_sum_to_one():
    assert RISK_FACTOR_WEIGHT + MDNA_WEIGHT == pytest.approx(1.0)


def test_diff_identical_files_scores_zero():
    html = read("10-K-risk-factors-current.htm")
    result = diff_filings(html, html)
    assert result.risk_factor_similarity == pytest.approx(1.0)
    assert result.mdna_similarity == pytest.approx(1.0)
    assert result.score == 0
    assert not result.is_significant


def test_diff_changed_sections_scores_positive():
    prior = read("10-K-risk-factors-prior.htm")
    current = read("10-K-risk-factors-current.htm")
    result = diff_filings(current, prior)
    # The current filing adds a going-concern paragraph, AI-act disclosure,
    # and a full rewrite of the cybersecurity bullet; similarity must drop.
    assert result.risk_factor_similarity < 0.9
    assert result.mdna_similarity < 0.95
    assert result.score > 0


def test_diff_accepts_parsed_sections():
    current = FilingSections(
        sections={"1A": "alpha beta gamma", "7": "mdna text one two three"},
        titles={"1A": "Risk Factors", "7": "MD&A"},
    )
    prior = FilingSections(
        sections={"1A": "alpha beta gamma", "7": "mdna text one two three"},
        titles={"1A": "Risk Factors", "7": "MD&A"},
    )
    result = diff_filings(current, prior)
    assert result.score == 0


def test_diff_missing_sections_noop():
    empty_a = FilingSections()
    empty_b = FilingSections()
    result = diff_filings(empty_a, empty_b)
    assert result.score == 0


def test_diff_one_section_completely_changed():
    prior = FilingSections(
        sections={"1A": "alpha beta gamma delta epsilon zeta", "7": "identical"},
    )
    current = FilingSections(
        sections={"1A": "one two three four five six seven", "7": "identical"},
    )
    r = diff_filings(current, prior)
    assert r.risk_factor_change > 0.8
    assert r.mdna_change == pytest.approx(0.0)
    # Score is 60% of risk-factor change.
    assert r.score >= 40


def test_diff_significant_flag():
    prior = FilingSections(sections={"1A": "a " * 50, "7": "b " * 50})
    current = FilingSections(sections={"1A": "z " * 50, "7": "y " * 50})
    r = diff_filings(current, prior)
    assert r.is_significant
