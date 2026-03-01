"""Tests for equity analysis prompt templates."""

from __future__ import annotations

from sibyl.domains.equities.analysis_cache import EquityAnalysis
from sibyl.domains.equities.analysis_prompts import (
    COMPOSITE_PROMPT,
    EQUITY_ANALYSIS_SYSTEM_PROMPT,
    FILING_ANALYSIS_PROMPT,
    NEWS_ANALYSIS_PROMPT,
    PROMPT_VERSION,
)


# ------------------------------------------------------------------ #
#  Prompt version alignment                                           #
# ------------------------------------------------------------------ #


class TestPromptVersion:
    def test_version_matches_cache_default(self) -> None:
        """PROMPT_VERSION must match the EquityAnalysis default."""
        a = EquityAnalysis()
        assert a.prompt_version == PROMPT_VERSION

    def test_version_is_string(self) -> None:
        assert isinstance(PROMPT_VERSION, str)
        assert len(PROMPT_VERSION) > 0


# ------------------------------------------------------------------ #
#  Filing prompt                                                      #
# ------------------------------------------------------------------ #


class TestFilingPrompt:
    def test_has_ticker_placeholder(self) -> None:
        assert "{ticker}" in FILING_ANALYSIS_PROMPT

    def test_has_filing_type_placeholder(self) -> None:
        assert "{filing_type}" in FILING_ANALYSIS_PROMPT

    def test_has_company_name_placeholder(self) -> None:
        assert "{company_name}" in FILING_ANALYSIS_PROMPT

    def test_has_filing_text_placeholder(self) -> None:
        assert "{filing_text}" in FILING_ANALYSIS_PROMPT

    def test_no_markdown_instruction(self) -> None:
        assert "no markdown" in FILING_ANALYSIS_PROMPT.lower()


# ------------------------------------------------------------------ #
#  News prompt                                                        #
# ------------------------------------------------------------------ #


class TestNewsPrompt:
    def test_has_ticker_placeholder(self) -> None:
        assert "{ticker}" in NEWS_ANALYSIS_PROMPT

    def test_has_news_text_placeholder(self) -> None:
        assert "{news_text}" in NEWS_ANALYSIS_PROMPT

    def test_no_markdown_instruction(self) -> None:
        assert "no markdown" in NEWS_ANALYSIS_PROMPT.lower()


# ------------------------------------------------------------------ #
#  Composite prompt                                                   #
# ------------------------------------------------------------------ #


class TestCompositePrompt:
    def test_has_all_signal_fields(self) -> None:
        """Composite prompt must mention all 14 signal fields."""
        required_fields = [
            "management_quality",
            "moat_durability",
            "revenue_quality",
            "growth_trajectory",
            "risk_severity",
            "accounting_red_flags",
            "forward_guidance_confidence",
            "competitive_position_delta",
            "catalyst_present",
            "catalyst_type",
            "sector_tailwind",
            "valuation_attractiveness",
            "overall_conviction",
            "reasoning",
        ]
        for f in required_fields:
            assert f in COMPOSITE_PROMPT, f"Missing field: {f}"

    def test_has_ticker_placeholder(self) -> None:
        assert "{ticker}" in COMPOSITE_PROMPT

    def test_has_json_inputs(self) -> None:
        assert "{filing_analysis_json}" in COMPOSITE_PROMPT
        assert "{news_analysis_json}" in COMPOSITE_PROMPT

    def test_no_markdown_instruction(self) -> None:
        assert "no markdown" in COMPOSITE_PROMPT.lower()


# ------------------------------------------------------------------ #
#  System prompt                                                      #
# ------------------------------------------------------------------ #


class TestSystemPrompt:
    def test_nonempty(self) -> None:
        assert len(EQUITY_ANALYSIS_SYSTEM_PROMPT) > 50

    def test_mentions_json(self) -> None:
        assert "JSON" in EQUITY_ANALYSIS_SYSTEM_PROMPT
