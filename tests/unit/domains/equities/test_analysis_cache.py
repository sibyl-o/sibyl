"""Tests for EquityAnalysisCache."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from sibyl.domains.equities.analysis_cache import (
    EquityAnalysis,
    EquityAnalysisCache,
    EquityAnalysisCacheConfig,
    _SIGNAL_COLUMNS,
)
from sibyl.domains.equities.analysis_prompts import PROMPT_VERSION


# ------------------------------------------------------------------ #
#  EquityAnalysis dataclass                                           #
# ------------------------------------------------------------------ #


class TestEquityAnalysis:
    def test_defaults_are_neutral(self) -> None:
        a = EquityAnalysis()
        assert a.management_quality == 0.5
        assert a.moat_durability == 0.5
        assert a.competitive_position_delta == 0.0
        assert a.catalyst_present is False
        assert a.overall_conviction == 0.5

    def test_is_default_true_when_uncached(self) -> None:
        a = EquityAnalysis()
        assert a.is_default is True

    def test_is_default_false_when_analyzed(self) -> None:
        a = EquityAnalysis(
            analyzed_at="2026-01-15T12:00:00+00:00",
            used_llm=True,
        )
        assert a.is_default is False

    def test_prompt_version_matches(self) -> None:
        a = EquityAnalysis()
        assert a.prompt_version == PROMPT_VERSION

    def test_frozen(self) -> None:
        a = EquityAnalysis()
        with pytest.raises(AttributeError):
            a.management_quality = 0.9  # type: ignore[misc]


# ------------------------------------------------------------------ #
#  Cache get / set / is_stale                                         #
# ------------------------------------------------------------------ #


class TestCacheGetSet:
    @pytest.fixture
    def cache(self, tmp_path: Path) -> EquityAnalysisCache:
        config = EquityAnalysisCacheConfig(
            cache_dir=str(tmp_path / "analyses"),
            ttl_days=90,
        )
        return EquityAnalysisCache(config)

    def test_get_nonexistent_returns_none(self, cache: EquityAnalysisCache) -> None:
        assert cache.get("AAPL") is None

    def test_set_and_get_roundtrip(self, cache: EquityAnalysisCache) -> None:
        analysis = EquityAnalysis(
            management_quality=0.8,
            moat_durability=0.7,
            overall_conviction=0.75,
            reasoning="Strong fundamentals",
            analyzed_at=datetime.now(UTC).isoformat(),
            used_llm=True,
        )
        cache.set("AAPL", analysis)
        retrieved = cache.get("AAPL")
        assert retrieved is not None
        assert retrieved.management_quality == 0.8
        assert retrieved.moat_durability == 0.7
        assert retrieved.overall_conviction == 0.75
        assert retrieved.reasoning == "Strong fundamentals"
        assert retrieved.used_llm is True

    def test_is_stale_missing_ticker(self, cache: EquityAnalysisCache) -> None:
        assert cache.is_stale("NVDA") is True

    def test_is_stale_fresh(self, cache: EquityAnalysisCache) -> None:
        analysis = EquityAnalysis(
            analyzed_at=datetime.now(UTC).isoformat(),
            used_llm=True,
        )
        cache.set("MSFT", analysis)
        assert cache.is_stale("MSFT") is False

    def test_is_stale_expired(self, cache: EquityAnalysisCache) -> None:
        old_time = (datetime.now(UTC) - timedelta(days=100)).isoformat()
        analysis = EquityAnalysis(analyzed_at=old_time, used_llm=True)
        cache.set("META", analysis)
        assert cache.is_stale("META") is True

    def test_get_returns_none_for_expired(self, cache: EquityAnalysisCache) -> None:
        old_time = (datetime.now(UTC) - timedelta(days=100)).isoformat()
        analysis = EquityAnalysis(analyzed_at=old_time, used_llm=True)
        cache.set("TSLA", analysis)
        assert cache.get("TSLA") is None

    def test_list_cached(self, cache: EquityAnalysisCache) -> None:
        analysis = EquityAnalysis(
            analyzed_at=datetime.now(UTC).isoformat(),
            used_llm=True,
        )
        cache.set("AAPL", analysis)
        cache.set("msft", analysis)  # lowercase should still work
        cached = cache.list_cached()
        assert "AAPL" in cached
        assert "MSFT" in cached

    def test_list_cached_empty(self, cache: EquityAnalysisCache) -> None:
        assert cache.list_cached() == []


# ------------------------------------------------------------------ #
#  Cost tracking                                                      #
# ------------------------------------------------------------------ #


class TestCostTracking:
    @pytest.fixture
    def cache(self, tmp_path: Path) -> EquityAnalysisCache:
        config = EquityAnalysisCacheConfig(
            cache_dir=str(tmp_path / "analyses"),
            max_daily_cost_usd=1.0,
        )
        return EquityAnalysisCache(config)

    def test_record_cost_within_budget(self, cache: EquityAnalysisCache) -> None:
        assert cache.record_cost(0.50) is True
        assert cache.daily_cost_usd == 0.50

    def test_record_cost_exceeds_budget(self, cache: EquityAnalysisCache) -> None:
        cache.record_cost(0.80)
        result = cache.record_cost(0.30)
        assert result is False

    def test_record_cost_accumulates(self, cache: EquityAnalysisCache) -> None:
        cache.record_cost(0.20)
        cache.record_cost(0.30)
        assert cache.daily_cost_usd == pytest.approx(0.50)


# ------------------------------------------------------------------ #
#  _row_to_analysis edge cases                                        #
# ------------------------------------------------------------------ #


class TestRowToAnalysis:
    def test_missing_fields_use_defaults(self) -> None:
        row = pd.Series({"management_quality": 0.9})
        analysis = EquityAnalysisCache._row_to_analysis(row)
        assert analysis.management_quality == 0.9
        assert analysis.moat_durability == 0.5  # default
        assert analysis.catalyst_present is False  # default

    def test_signal_columns_match_dataclass(self) -> None:
        """All signal columns should be valid EquityAnalysis fields."""
        a = EquityAnalysis()
        for col in _SIGNAL_COLUMNS:
            assert hasattr(a, col), f"Missing field: {col}"
