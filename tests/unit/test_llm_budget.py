"""Tests for centralized LLM budget tracker."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from sibyl.llm_budget import (
    MODEL_PRICING,
    LLMBudgetConfig,
    LLMBudgetTracker,
    estimate_cost,
)


# ---------------------------------------------------------------------------
# estimate_cost
# ---------------------------------------------------------------------------


class TestEstimateCost:
    """Tests for the estimate_cost helper."""

    def test_haiku_pricing(self) -> None:
        # 1000 input + 500 output at Haiku rates
        cost = estimate_cost("claude-haiku-4-5-20251001", 1000, 500)
        expected = (1000 * 0.80 + 500 * 1.00) / 1_000_000
        assert cost == pytest.approx(expected)

    def test_sonnet_pricing(self) -> None:
        cost = estimate_cost("claude-sonnet-4-5-20250929", 1000, 500)
        expected = (1000 * 3.00 + 500 * 15.00) / 1_000_000
        assert cost == pytest.approx(expected)

    def test_unknown_model_uses_default(self) -> None:
        # Unknown model should use Haiku-level default pricing
        cost = estimate_cost("claude-unknown-model", 1000, 500)
        expected = (1000 * 0.80 + 500 * 1.00) / 1_000_000
        assert cost == pytest.approx(expected)

    def test_cache_read_tokens(self) -> None:
        cost = estimate_cost("claude-haiku-4-5-20251001", 1000, 500, cache_read=2000)
        expected = (1000 * 0.80 + 500 * 1.00 + 2000 * 0.08) / 1_000_000
        assert cost == pytest.approx(expected)

    def test_zero_tokens(self) -> None:
        assert estimate_cost("claude-haiku-4-5-20251001", 0, 0) == 0.0


# ---------------------------------------------------------------------------
# LLMBudgetTracker
# ---------------------------------------------------------------------------


class TestLLMBudgetTracker:
    """Tests for the budget tracker."""

    @pytest.fixture
    def budget_file(self, tmp_path: Path) -> str:
        return str(tmp_path / "budget.json")

    @pytest.fixture
    def tracker(self, budget_file: str) -> LLMBudgetTracker:
        config = LLMBudgetConfig(
            total_budget_usd=10.00,
            daily_limit_usd=1.00,
            monthly_limit_usd=5.00,
            budget_file=budget_file,
        )
        return LLMBudgetTracker(config)

    # -- can_spend ----------------------------------------------------------

    def test_can_spend_within_budget(self, tracker: LLMBudgetTracker) -> None:
        assert tracker.can_spend(0.50) is True

    def test_can_spend_at_daily_limit(self, tracker: LLMBudgetTracker) -> None:
        tracker.record_spend(0.90, module="test")
        assert tracker.can_spend(0.11) is False  # would exceed daily $1

    def test_can_spend_at_monthly_limit(self, tracker: LLMBudgetTracker) -> None:
        # Record across multiple "days" to avoid daily limit
        for i in range(5):
            day = f"2026-01-{10 + i:02d}"
            with patch.object(LLMBudgetTracker, "_today", return_value=day):
                tracker.record_spend(0.95, module="test")
        # Now monthly should be at ~4.75, daily is 0 for current day
        assert tracker.can_spend(0.30) is False  # exceeds monthly $5

    def test_can_spend_at_total_limit(self, tracker: LLMBudgetTracker) -> None:
        # Burn through total budget across months
        for m in range(10):
            month = f"2026-{m + 1:02d}"
            day = f"2026-{m + 1:02d}-15"
            with (
                patch.object(LLMBudgetTracker, "_today", return_value=day),
                patch.object(LLMBudgetTracker, "_month", return_value=month),
            ):
                tracker.record_spend(0.95, module="test")
        # total_spend ~9.50, daily/monthly are fresh
        assert tracker.can_spend(0.60) is False  # exceeds total $10

    def test_can_spend_zero_always_true(self, tracker: LLMBudgetTracker) -> None:
        assert tracker.can_spend(0.0) is True

    # -- record_spend -------------------------------------------------------

    def test_record_spend_updates_daily(self, tracker: LLMBudgetTracker) -> None:
        tracker.record_spend(0.25, module="news_analyzer", model="haiku")
        assert tracker.daily_spent() == pytest.approx(0.25)

    def test_record_spend_updates_monthly(self, tracker: LLMBudgetTracker) -> None:
        tracker.record_spend(0.25, module="news_analyzer")
        assert tracker.monthly_spent() == pytest.approx(0.25)

    def test_record_spend_updates_total(self, tracker: LLMBudgetTracker) -> None:
        tracker.record_spend(0.25, module="test")
        assert tracker.total_spent() == pytest.approx(0.25)

    def test_record_spend_accumulates(self, tracker: LLMBudgetTracker) -> None:
        tracker.record_spend(0.10, module="a")
        tracker.record_spend(0.20, module="b")
        assert tracker.daily_spent() == pytest.approx(0.30)

    def test_record_spend_tracks_per_module(self, tracker: LLMBudgetTracker) -> None:
        tracker.record_spend(0.10, module="news_analyzer")
        tracker.record_spend(0.20, module="fed_statement")
        tracker.record_spend(0.05, module="news_analyzer")
        report = tracker.usage_report()
        assert report["module_breakdown"]["news_analyzer"] == pytest.approx(0.15)
        assert report["module_breakdown"]["fed_statement"] == pytest.approx(0.20)

    # -- remaining ----------------------------------------------------------

    def test_daily_remaining(self, tracker: LLMBudgetTracker) -> None:
        tracker.record_spend(0.30, module="test")
        assert tracker.daily_remaining() == pytest.approx(0.70)

    def test_monthly_remaining(self, tracker: LLMBudgetTracker) -> None:
        tracker.record_spend(1.50, module="test")
        # Daily limit would have been hit at 1.00, but we're testing monthly calc
        assert tracker.monthly_remaining() == pytest.approx(3.50)

    def test_total_remaining(self, tracker: LLMBudgetTracker) -> None:
        tracker.record_spend(2.00, module="test")
        assert tracker.total_remaining() == pytest.approx(8.00)

    def test_remaining_never_negative(self, budget_file: str) -> None:
        config = LLMBudgetConfig(
            total_budget_usd=1.00, daily_limit_usd=0.50,
            monthly_limit_usd=1.00, budget_file=budget_file,
        )
        tracker = LLMBudgetTracker(config)
        tracker.record_spend(2.00, module="test")  # over budget
        assert tracker.daily_remaining() == 0.0
        assert tracker.monthly_remaining() == 0.0
        assert tracker.total_remaining() == 0.0

    # -- persistence --------------------------------------------------------

    def test_persistence_roundtrip(self, budget_file: str) -> None:
        config = LLMBudgetConfig(
            total_budget_usd=25.00, daily_limit_usd=1.00,
            monthly_limit_usd=20.00, budget_file=budget_file,
        )
        t1 = LLMBudgetTracker(config)
        t1.record_spend(0.50, module="news_analyzer", model="haiku",
                        tokens_in=500, tokens_out=200)
        t1.record_spend(0.30, module="fed_statement", model="haiku",
                        tokens_in=1000, tokens_out=300)

        # Create new tracker from same file
        t2 = LLMBudgetTracker(config)
        assert t2.daily_spent() == pytest.approx(0.80)
        assert t2.total_spent() == pytest.approx(0.80)
        report = t2.usage_report()
        assert report["module_breakdown"]["news_analyzer"] == pytest.approx(0.50)

    def test_persistence_creates_parent_dirs(self, tmp_path: Path) -> None:
        deep_path = str(tmp_path / "a" / "b" / "budget.json")
        config = LLMBudgetConfig(budget_file=deep_path)
        tracker = LLMBudgetTracker(config)
        tracker.record_spend(0.01, module="test")
        assert Path(deep_path).exists()

    def test_missing_budget_file_starts_fresh(self, tmp_path: Path) -> None:
        config = LLMBudgetConfig(budget_file=str(tmp_path / "nonexistent.json"))
        tracker = LLMBudgetTracker(config)
        assert tracker.total_spent() == 0.0
        assert tracker.daily_spent() == 0.0

    def test_corrupted_budget_file_starts_fresh(self, budget_file: str) -> None:
        Path(budget_file).write_text("not json {{{{")
        config = LLMBudgetConfig(budget_file=budget_file)
        tracker = LLMBudgetTracker(config)
        assert tracker.total_spent() == 0.0

    # -- records trimming ---------------------------------------------------

    def test_records_capped_at_500(self, budget_file: str) -> None:
        config = LLMBudgetConfig(
            total_budget_usd=100000.0,
            daily_limit_usd=100000.0,
            monthly_limit_usd=100000.0,
            budget_file=budget_file,
        )
        tracker = LLMBudgetTracker(config)
        for i in range(520):
            tracker.record_spend(0.001, module=f"mod_{i % 5}")
        data = json.loads(Path(budget_file).read_text())
        assert len(data["records"]) == 500

    # -- usage_report -------------------------------------------------------

    def test_usage_report_format(self, tracker: LLMBudgetTracker) -> None:
        tracker.record_spend(0.05, module="test", model="haiku",
                             tokens_in=100, tokens_out=50)
        report = tracker.usage_report()

        assert "total_spent_usd" in report
        assert "total_budget_usd" in report
        assert "total_remaining_usd" in report
        assert "daily_spent_usd" in report
        assert "daily_limit_usd" in report
        assert "daily_remaining_usd" in report
        assert "monthly_spent_usd" in report
        assert "monthly_limit_usd" in report
        assert "monthly_remaining_usd" in report
        assert "module_breakdown" in report
        assert "recent_records" in report
        assert len(report["recent_records"]) == 1

    def test_usage_report_recent_records_capped(self, tracker: LLMBudgetTracker) -> None:
        for i in range(15):
            tracker.record_spend(0.001, module="test")
        report = tracker.usage_report()
        assert len(report["recent_records"]) == 10  # last 10

    # -- day rollover -------------------------------------------------------

    def test_different_day_resets_daily(self, tracker: LLMBudgetTracker) -> None:
        with patch.object(LLMBudgetTracker, "_today", return_value="2026-03-01"):
            tracker.record_spend(0.90, module="test")
            assert tracker.can_spend(0.20) is False  # over daily

        with patch.object(LLMBudgetTracker, "_today", return_value="2026-03-02"):
            assert tracker.can_spend(0.20) is True  # new day

    # -- month rollover -----------------------------------------------------

    def test_different_month_resets_monthly(self, tracker: LLMBudgetTracker) -> None:
        with (
            patch.object(LLMBudgetTracker, "_today", return_value="2026-01-15"),
            patch.object(LLMBudgetTracker, "_month", return_value="2026-01"),
        ):
            tracker.record_spend(4.90, module="test")

        with (
            patch.object(LLMBudgetTracker, "_today", return_value="2026-02-01"),
            patch.object(LLMBudgetTracker, "_month", return_value="2026-02"),
        ):
            assert tracker.can_spend(0.50) is True  # new month

    # -- config access ------------------------------------------------------

    def test_config_property(self, tracker: LLMBudgetTracker) -> None:
        assert tracker.config.total_budget_usd == 10.00
        assert tracker.config.daily_limit_usd == 1.00
        assert tracker.config.monthly_limit_usd == 5.00


# ---------------------------------------------------------------------------
# MODEL_PRICING sanity
# ---------------------------------------------------------------------------


class TestModelPricing:
    """Verify pricing table structure."""

    def test_haiku_in_table(self) -> None:
        assert "claude-haiku-4-5-20251001" in MODEL_PRICING

    def test_sonnet_in_table(self) -> None:
        assert "claude-sonnet-4-5-20250929" in MODEL_PRICING

    def test_pricing_keys(self) -> None:
        for model, prices in MODEL_PRICING.items():
            assert "input" in prices
            assert "output" in prices
            assert prices["input"] > 0
            assert prices["output"] > 0

    def test_haiku_cheaper_than_sonnet(self) -> None:
        haiku = MODEL_PRICING["claude-haiku-4-5-20251001"]
        sonnet = MODEL_PRICING["claude-sonnet-4-5-20250929"]
        assert haiku["input"] < sonnet["input"]
        assert haiku["output"] < sonnet["output"]
