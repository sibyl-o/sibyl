"""Tests for ClaudeBriefingGenerator — daily portfolio briefing."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from sibyl.monitoring.daily_briefing import (
    BriefingConfig,
    ClaudeBriefingGenerator,
    DailyBriefing,
)


# ============================================================
# Helpers
# ============================================================


def _mock_anthropic_response(data: dict) -> MagicMock:
    """Create a mock anthropic response with text content."""
    content_block = MagicMock()
    content_block.text = json.dumps(data)
    response = MagicMock()
    response.content = [content_block]
    return response


SAMPLE_LLM_RESPONSE = {
    "summary": "Portfolio gained $12.50 today with crypto outperforming.",
    "performance": {
        "total_pnl_cents": 1250,
        "domain_breakdown": {"crypto": 1000, "nfl": 250},
        "sharpe_estimate": 1.35,
        "max_drawdown_pct": 0.05,
    },
    "notable_trades": [
        "BTC weekly up settled correct +$8",
        "KC spread lost on late field goal -$3",
    ],
    "risk_warnings": ["VIX elevated above 25"],
    "upcoming_catalysts": ["FOMC meeting Wednesday"],
    "action_items": ["Rebalance crypto exposure"],
    "confidence": 0.82,
}


# ============================================================
# Init Tests
# ============================================================


class TestInit:
    """ClaudeBriefingGenerator initialization."""

    def test_default_config(self):
        """Creates with default config when none provided."""
        gen = ClaudeBriefingGenerator()

        assert gen._config.model == "claude-haiku-4-5-20251001"
        assert gen._config.max_tokens == 600
        assert gen._config.enabled is True

    def test_disables_llm_no_api_key(self):
        """LLM disabled when no API key available."""
        config = BriefingConfig(api_key="")

        with patch.dict("os.environ", {}, clear=True):
            gen = ClaudeBriefingGenerator(config=config)

        assert gen._use_llm is False
        assert gen._client is None

    @patch("sibyl.monitoring.daily_briefing._HAS_ANTHROPIC", True)
    def test_enables_llm_with_api_key(self):
        """LLM enabled when API key is set and anthropic available."""
        config = BriefingConfig(api_key="sk-test-key", enabled=True)

        with patch("sibyl.monitoring.daily_briefing.anthropic") as mock_mod:
            gen = ClaudeBriefingGenerator(config=config)

        assert gen._use_llm is True


# ============================================================
# generate Tests
# ============================================================


class TestGenerate:
    """Briefing generation."""

    def test_generate_returns_daily_briefing(self):
        """generate() returns a DailyBriefing dataclass."""
        gen = ClaudeBriefingGenerator()

        result = gen.generate("Portfolio: $100 balance")

        assert isinstance(result, DailyBriefing)
        assert result.date != ""

    def test_generate_heuristic_when_llm_unavailable(self):
        """Falls back to heuristic when LLM not available."""
        gen = ClaudeBriefingGenerator()

        result = gen.generate("Portfolio: $100 balance")

        assert result.used_llm is False
        assert "manual review" in result.summary.lower()


# ============================================================
# _generate_heuristic Tests
# ============================================================


class TestGenerateHeuristic:
    """Heuristic briefing generation."""

    def test_returns_basic_briefing(self):
        """Heuristic returns a structured DailyBriefing."""
        gen = ClaudeBriefingGenerator()

        result = gen._generate_heuristic("Portfolio data here")

        assert isinstance(result, DailyBriefing)
        assert result.used_llm is False
        assert result.confidence == 0.2
        assert len(result.action_items) == 2
        assert result.date != ""

    def test_heuristic_summary_nonempty(self):
        """Heuristic summary is not empty."""
        gen = ClaudeBriefingGenerator()

        result = gen._generate_heuristic("")
        assert len(result.summary) > 0


# ============================================================
# _generate_llm Tests
# ============================================================


class TestGenerateLLM:
    """Claude-powered briefing generation (mocked)."""

    @patch("sibyl.monitoring.daily_briefing._HAS_ANTHROPIC", True)
    def test_generate_llm_parses_response(self):
        """Parses Claude JSON response into DailyBriefing."""
        config = BriefingConfig(api_key="sk-test", enabled=True)
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response(
            SAMPLE_LLM_RESPONSE
        )

        with patch("sibyl.monitoring.daily_briefing.anthropic") as mock_mod:
            mock_mod.Anthropic.return_value = mock_client
            gen = ClaudeBriefingGenerator(config=config)

        gen._client = mock_client
        gen._use_llm = True

        result = gen._generate_llm("Portfolio data", "Trades data", "Market ctx")

        assert result.summary == "Portfolio gained $12.50 today with crypto outperforming."
        assert result.total_pnl_cents == 1250
        assert result.domain_breakdown == {"crypto": 1000, "nfl": 250}
        assert result.sharpe_estimate == pytest.approx(1.35)
        assert result.max_drawdown_pct == pytest.approx(0.05)
        assert len(result.notable_trades) == 2
        assert result.risk_warnings == ["VIX elevated above 25"]
        assert result.upcoming_catalysts == ["FOMC meeting Wednesday"]
        assert result.action_items == ["Rebalance crypto exposure"]
        assert result.confidence == pytest.approx(0.82)
        assert result.used_llm is True

    @patch("sibyl.monitoring.daily_briefing._HAS_ANTHROPIC", True)
    def test_generate_llm_falls_back_on_exception(self):
        """Falls back to heuristic when Claude call fails."""
        config = BriefingConfig(api_key="sk-test", enabled=True)
        mock_client = MagicMock()
        mock_client.messages.create.side_effect = Exception("API error")

        with patch("sibyl.monitoring.daily_briefing.anthropic") as mock_mod:
            mock_mod.Anthropic.return_value = mock_client
            gen = ClaudeBriefingGenerator(config=config)

        gen._client = mock_client
        gen._use_llm = True

        # generate() should catch exception and fall back
        result = gen.generate("Portfolio data")

        assert result.used_llm is False


# ============================================================
# format_terminal Tests
# ============================================================


class TestFormatTerminal:
    """Terminal display formatting."""

    def test_produces_formatted_string(self):
        """format_terminal produces a multi-line string with sections."""
        gen = ClaudeBriefingGenerator()

        briefing = DailyBriefing(
            date="2026-02-28",
            summary="Good day overall.",
            total_pnl_cents=1250,
            domain_breakdown={"crypto": 1000, "nfl": 250},
            sharpe_estimate=1.35,
            max_drawdown_pct=0.05,
            notable_trades=["BTC up settled +$8"],
            risk_warnings=["VIX elevated"],
            upcoming_catalysts=["FOMC Wednesday"],
            action_items=["Rebalance crypto"],
        )

        output = gen.format_terminal(briefing)

        assert "SIBYL DAILY BRIEFING" in output
        assert "2026-02-28" in output
        assert "Good day overall." in output
        assert "$12.50" in output
        assert "crypto" in output
        assert "Sharpe" in output
        assert "Notable trades" in output
        assert "Risk warnings" in output
        assert "Upcoming catalysts" in output
        assert "Action items" in output

    def test_handles_empty_fields(self):
        """format_terminal works with default/empty DailyBriefing."""
        gen = ClaudeBriefingGenerator()

        briefing = DailyBriefing(date="2026-02-28")

        output = gen.format_terminal(briefing)

        assert "SIBYL DAILY BRIEFING" in output
        assert "2026-02-28" in output
        # Empty lists should not produce section headers
        assert "Notable trades" not in output
        assert "Risk warnings" not in output

    def test_handles_none_sharpe(self):
        """No Sharpe line when sharpe_estimate is None."""
        gen = ClaudeBriefingGenerator()

        briefing = DailyBriefing(
            date="2026-02-28",
            sharpe_estimate=None,
            max_drawdown_pct=None,
        )

        output = gen.format_terminal(briefing)
        assert "Sharpe" not in output
        assert "drawdown" not in output


# ============================================================
# DailyBriefing Defaults Tests
# ============================================================


class TestDailyBriefingDefaults:
    """DailyBriefing dataclass defaults."""

    def test_default_values(self):
        """DailyBriefing has correct defaults."""
        b = DailyBriefing()

        assert b.date == ""
        assert b.summary == ""
        assert b.total_pnl_cents == 0
        assert b.domain_breakdown == {}
        assert b.sharpe_estimate is None
        assert b.max_drawdown_pct is None
        assert b.notable_trades == []
        assert b.risk_warnings == []
        assert b.upcoming_catalysts == []
        assert b.action_items == []
        assert b.confidence == 0.0
        assert b.used_llm is False
