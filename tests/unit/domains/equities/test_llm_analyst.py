"""Tests for ClaudeEquityAnalyst and analysis cache (Claude API mocked)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.equities.analysis_cache import (
    EquityAnalysis,
    EquityAnalysisCache,
    EquityAnalysisCacheConfig,
)
from sibyl.domains.equities.llm_analyst import (
    ClaudeEquityAnalyst,
    ClaudeEquityAnalystConfig,
    _clamp01,
)

# ------------------------------------------------------------------ #
#  EquityAnalysis dataclass                                           #
# ------------------------------------------------------------------ #


class TestEquityAnalysis:
    def test_defaults(self) -> None:
        a = EquityAnalysis()
        assert a.management_quality == 0.5
        assert a.moat_durability == 0.5
        assert a.catalyst_present is False
        assert a.catalyst_type == "other"
        assert a.used_llm is False

    def test_is_default_true(self) -> None:
        a = EquityAnalysis()
        assert a.is_default is True

    def test_is_default_false_when_analyzed(self) -> None:
        a = EquityAnalysis(analyzed_at="2026-01-01T00:00:00+00:00", used_llm=True)
        assert a.is_default is False

    def test_frozen(self) -> None:
        a = EquityAnalysis()
        with pytest.raises(AttributeError):
            a.management_quality = 0.9  # type: ignore[misc]


# ------------------------------------------------------------------ #
#  EquityAnalysisCache                                                #
# ------------------------------------------------------------------ #


class TestEquityAnalysisCache:
    def test_get_set_roundtrip(self, tmp_path) -> None:
        config = EquityAnalysisCacheConfig(cache_dir=str(tmp_path / "cache"))
        cache = EquityAnalysisCache(config)

        now = datetime.now(UTC).isoformat()
        analysis = EquityAnalysis(
            management_quality=0.8,
            analyzed_at=now,
            used_llm=True,
        )
        cache.set("AAPL", analysis)
        loaded = cache.get("AAPL")

        assert loaded is not None
        assert loaded.management_quality == 0.8
        assert loaded.used_llm is True

    def test_get_missing_returns_none(self, tmp_path) -> None:
        config = EquityAnalysisCacheConfig(cache_dir=str(tmp_path / "cache"))
        cache = EquityAnalysisCache(config)
        assert cache.get("NONEXISTENT") is None

    def test_is_stale_missing(self, tmp_path) -> None:
        config = EquityAnalysisCacheConfig(cache_dir=str(tmp_path / "cache"))
        cache = EquityAnalysisCache(config)
        assert cache.is_stale("AAPL") is True

    def test_is_stale_fresh(self, tmp_path) -> None:
        config = EquityAnalysisCacheConfig(
            cache_dir=str(tmp_path / "cache"),
            ttl_days=90,
        )
        cache = EquityAnalysisCache(config)
        now = datetime.now(UTC).isoformat()
        cache.set("AAPL", EquityAnalysis(analyzed_at=now))
        assert cache.is_stale("AAPL") is False

    def test_list_cached(self, tmp_path) -> None:
        config = EquityAnalysisCacheConfig(cache_dir=str(tmp_path / "cache"))
        cache = EquityAnalysisCache(config)

        now = datetime.now(UTC).isoformat()
        cache.set("AAPL", EquityAnalysis(analyzed_at=now))
        cache.set("MSFT", EquityAnalysis(analyzed_at=now))

        cached = cache.list_cached()
        assert "AAPL" in cached
        assert "MSFT" in cached
        assert len(cached) == 2

    def test_record_cost_under_budget(self, tmp_path) -> None:
        config = EquityAnalysisCacheConfig(
            cache_dir=str(tmp_path / "cache"),
            max_daily_cost_usd=50.0,
        )
        cache = EquityAnalysisCache(config)
        assert cache.record_cost(10.0) is True
        assert cache.daily_cost_usd == 10.0

    def test_record_cost_over_budget(self, tmp_path) -> None:
        config = EquityAnalysisCacheConfig(
            cache_dir=str(tmp_path / "cache"),
            max_daily_cost_usd=5.0,
        )
        cache = EquityAnalysisCache(config)
        cache.record_cost(4.0)
        # This puts us over budget
        result = cache.record_cost(2.0)
        assert result is False


# ------------------------------------------------------------------ #
#  ClaudeEquityAnalyst initialization                                 #
# ------------------------------------------------------------------ #


class TestAnalystInit:
    @patch.dict("os.environ", {}, clear=True)
    def test_no_api_key_heuristic_only(self, tmp_path) -> None:
        config = ClaudeEquityAnalystConfig(
            api_key="",
            enabled=True,
            cache_config=EquityAnalysisCacheConfig(
                cache_dir=str(tmp_path / "cache"),
            ),
        )
        analyst = ClaudeEquityAnalyst(config)
        assert analyst._use_llm is False

    def test_disabled_is_heuristic_only(self, tmp_path) -> None:
        config = ClaudeEquityAnalystConfig(
            api_key="test-key",
            enabled=False,
            cache_config=EquityAnalysisCacheConfig(
                cache_dir=str(tmp_path / "cache"),
            ),
        )
        analyst = ClaudeEquityAnalyst(config)
        assert analyst._use_llm is False

    def test_estimated_cost(self, tmp_path) -> None:
        config = ClaudeEquityAnalystConfig(
            cache_config=EquityAnalysisCacheConfig(
                cache_dir=str(tmp_path / "cache"),
            ),
        )
        analyst = ClaudeEquityAnalyst(config)
        assert analyst.estimated_cost_usd == 0.15


# ------------------------------------------------------------------ #
#  Heuristic analysis                                                 #
# ------------------------------------------------------------------ #


class TestHeuristicAnalysis:
    @pytest.fixture
    def analyst(self, tmp_path, monkeypatch) -> ClaudeEquityAnalyst:
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        config = ClaudeEquityAnalystConfig(
            api_key="",
            cache_config=EquityAnalysisCacheConfig(
                cache_dir=str(tmp_path / "cache"),
            ),
        )
        return ClaudeEquityAnalyst(config)

    def test_basic_heuristic(self, analyst: ClaudeEquityAnalyst) -> None:
        result = analyst.analyze_stock("AAPL")
        assert isinstance(result, EquityAnalysis)
        assert result.used_llm is False
        assert result.analyzed_at != ""

    def test_moat_keywords_increase_moat(self, analyst: ClaudeEquityAnalyst) -> None:
        result_no_moat = analyst._analyze_heuristic("AAPL", "", "", {})
        result_moat = analyst._analyze_heuristic(
            "AAPL",
            "The company has a strong competitive advantage and network effects.",
            "",
            {},
        )
        assert result_moat.moat_durability > result_no_moat.moat_durability

    def test_risk_keywords_increase_risk(self, analyst: ClaudeEquityAnalyst) -> None:
        result_no_risk = analyst._analyze_heuristic("AAPL", "", "", {})
        result_risk = analyst._analyze_heuristic(
            "AAPL",
            "There is pending litigation and a regulatory investigation.",
            "",
            {},
        )
        assert result_risk.risk_severity > result_no_risk.risk_severity

    def test_growth_keywords_increase_growth(self, analyst: ClaudeEquityAnalyst) -> None:
        result_neutral = analyst._analyze_heuristic("AAPL", "", "", {})
        result_growth = analyst._analyze_heuristic(
            "AAPL",
            "Revenue growth is accelerating with strong demand and expanding into new market.",
            "",
            {},
        )
        assert result_growth.growth_trajectory > result_neutral.growth_trajectory

    def test_decline_keywords_decrease_growth(self, analyst: ClaudeEquityAnalyst) -> None:
        result_neutral = analyst._analyze_heuristic("AAPL", "", "", {})
        result_decline = analyst._analyze_heuristic(
            "AAPL",
            "Revenue decline is declining with headwind and contraction.",
            "",
            {},
        )
        assert result_decline.growth_trajectory < result_neutral.growth_trajectory

    def test_catalyst_detection(self, analyst: ClaudeEquityAnalyst) -> None:
        result = analyst._analyze_heuristic(
            "AAPL",
            "The company plans a product launch and release of a new product.",
            "",
            {},
        )
        assert result.catalyst_present is True
        assert result.catalyst_type == "product_launch"

    def test_valuation_low_pe(self, analyst: ClaudeEquityAnalyst) -> None:
        result = analyst._analyze_heuristic("AAPL", "", "", {"pe_ratio": 10})
        assert result.valuation_attractiveness == 0.75

    def test_valuation_high_pe(self, analyst: ClaudeEquityAnalyst) -> None:
        result = analyst._analyze_heuristic("AAPL", "", "", {"pe_ratio": 50})
        assert result.valuation_attractiveness == 0.2

    def test_valuation_negative_pe(self, analyst: ClaudeEquityAnalyst) -> None:
        result = analyst._analyze_heuristic("AAPL", "", "", {"pe_ratio": -5})
        assert result.valuation_attractiveness == 0.3

    def test_overall_conviction_range(self, analyst: ClaudeEquityAnalyst) -> None:
        result = analyst.analyze_stock("AAPL")
        assert 0.0 <= result.overall_conviction <= 1.0

    def test_management_quality_default(self, analyst: ClaudeEquityAnalyst) -> None:
        result = analyst._analyze_heuristic("AAPL", "", "", {})
        assert result.management_quality == 0.5


# ------------------------------------------------------------------ #
#  Cache integration                                                  #
# ------------------------------------------------------------------ #


class TestCacheIntegration:
    def test_cache_hit_skips_analysis(self, tmp_path) -> None:
        config = ClaudeEquityAnalystConfig(
            api_key="",
            cache_config=EquityAnalysisCacheConfig(
                cache_dir=str(tmp_path / "cache"),
            ),
        )
        analyst = ClaudeEquityAnalyst(config)

        # First call populates cache
        result1 = analyst.analyze_stock("AAPL", filing_text="First analysis")
        # Second call should return cached result
        result2 = analyst.analyze_stock("AAPL", filing_text="Different text")

        assert result1.analyzed_at == result2.analyzed_at

    def test_cache_property(self, tmp_path) -> None:
        config = ClaudeEquityAnalystConfig(
            cache_config=EquityAnalysisCacheConfig(
                cache_dir=str(tmp_path / "cache"),
            ),
        )
        analyst = ClaudeEquityAnalyst(config)
        assert isinstance(analyst.cache, EquityAnalysisCache)


# ------------------------------------------------------------------ #
#  Claude analysis (mocked)                                           #
# ------------------------------------------------------------------ #


class TestClaudeAnalysis:
    def test_analyze_with_claude_parses_json(self, tmp_path) -> None:
        config = ClaudeEquityAnalystConfig(
            api_key="test-key",
            enabled=True,
            cache_config=EquityAnalysisCacheConfig(
                cache_dir=str(tmp_path / "cache"),
            ),
        )

        # Mock anthropic module
        mock_anthropic = MagicMock()
        mock_client = MagicMock()
        mock_anthropic.Anthropic.return_value = mock_client

        with (
            patch.dict("sys.modules", {"anthropic": mock_anthropic}),
            patch("sibyl.domains.equities.llm_analyst._HAS_ANTHROPIC", True),
            patch("sibyl.domains.equities.llm_analyst.anthropic", mock_anthropic),
        ):
            analyst = ClaudeEquityAnalyst(config)
            analyst._use_llm = True
            analyst._client = mock_client

            # Mock Claude responses for 3 calls (filing, news, composite)
            composite_json = json.dumps(
                {
                    "management_quality": 0.75,
                    "moat_durability": 0.8,
                    "revenue_quality": 0.7,
                    "growth_trajectory": 0.65,
                    "risk_severity": 0.2,
                    "accounting_red_flags": 0.1,
                    "forward_guidance_confidence": 0.7,
                    "competitive_position_delta": 0.3,
                    "catalyst_present": True,
                    "catalyst_type": "earnings",
                    "sector_tailwind": 0.6,
                    "valuation_attractiveness": 0.55,
                    "overall_conviction": 0.72,
                    "reasoning": "Strong fundamentals with good growth.",
                }
            )

            mock_block = MagicMock()
            mock_block.text = composite_json
            mock_response = MagicMock()
            mock_response.content = [mock_block]
            mock_client.messages.create.return_value = mock_response

            result = analyst._run_claude_analysis(
                "AAPL",
                "Filing text here",
                "News text here",
                {"pe_ratio": 25},
                "Apple Inc.",
            )

            assert result.management_quality == 0.75
            assert result.catalyst_present is True
            assert result.catalyst_type == "earnings"
            assert result.used_llm is True

    def test_code_fenced_json_handled(self, tmp_path) -> None:
        config = ClaudeEquityAnalystConfig(
            api_key="test-key",
            enabled=True,
            cache_config=EquityAnalysisCacheConfig(
                cache_dir=str(tmp_path / "cache"),
            ),
        )

        analyst = ClaudeEquityAnalyst(config)
        mock_client = MagicMock()
        analyst._client = mock_client
        analyst._use_llm = True

        # Response wrapped in code fences
        raw_json = json.dumps({"management_quality": 0.6})
        fenced_text = f"```json\n{raw_json}\n```"
        mock_block = MagicMock()
        mock_block.text = fenced_text
        mock_response = MagicMock()
        mock_response.content = [mock_block]
        mock_client.messages.create.return_value = mock_response

        text = analyst._call_claude("test prompt")
        # Should strip the code fences
        parsed = json.loads(text)
        assert parsed["management_quality"] == 0.6

    def test_claude_failure_falls_back(self, tmp_path) -> None:
        config = ClaudeEquityAnalystConfig(
            api_key="test-key",
            enabled=True,
            cache_config=EquityAnalysisCacheConfig(
                cache_dir=str(tmp_path / "cache"),
            ),
        )

        analyst = ClaudeEquityAnalyst(config)
        mock_client = MagicMock()
        analyst._client = mock_client
        analyst._use_llm = True
        mock_client.messages.create.side_effect = Exception("API error")

        result = analyst._analyze_with_claude("AAPL", "", "", {}, "Apple Inc.")
        # Should fall back to heuristic
        assert result.used_llm is False


# ------------------------------------------------------------------ #
#  _clamp01 helper                                                    #
# ------------------------------------------------------------------ #


class TestClamp:
    def test_within_range(self) -> None:
        assert _clamp01(0.5) == 0.5

    def test_below_zero(self) -> None:
        assert _clamp01(-0.5) == 0.0

    def test_above_one(self) -> None:
        assert _clamp01(1.5) == 1.0

    def test_zero(self) -> None:
        assert _clamp01(0.0) == 0.0

    def test_one(self) -> None:
        assert _clamp01(1.0) == 1.0


# ------------------------------------------------------------------ #
#  Signal value clamping                                              #
# ------------------------------------------------------------------ #


class TestSignalClamping:
    def test_all_signals_clamped(self, tmp_path) -> None:
        config = ClaudeEquityAnalystConfig(
            api_key="",
            cache_config=EquityAnalysisCacheConfig(
                cache_dir=str(tmp_path / "cache"),
            ),
        )
        analyst = ClaudeEquityAnalyst(config)

        result = analyst._analyze_heuristic("AAPL", "", "", {})

        # All 0-1 fields should be in range
        for field_name in [
            "management_quality",
            "moat_durability",
            "revenue_quality",
            "growth_trajectory",
            "risk_severity",
            "accounting_red_flags",
            "forward_guidance_confidence",
            "sector_tailwind",
            "valuation_attractiveness",
            "overall_conviction",
        ]:
            val = getattr(result, field_name)
            assert 0.0 <= val <= 1.0, f"{field_name}={val} out of [0,1]"

        # competitive_position_delta is in [-1, 1]
        assert -1.0 <= result.competitive_position_delta <= 1.0
