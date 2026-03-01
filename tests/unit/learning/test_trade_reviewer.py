"""Tests for ClaudeTradeReviewer — post-settlement trade review."""

from __future__ import annotations

import json
from datetime import datetime, UTC
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent
from sibyl.learning.trade_reviewer import (
    ClaudeTradeReviewer,
    TradeReview,
    TradeReviewerConfig,
)


# ============================================================
# Helpers
# ============================================================


def _make_event(
    *,
    contract_id: str = "KXBTC-2603-UP",
    predicted_prob: float = 0.72,
    outcome: bool = True,
    realized_pnl_cents: int = 500,
    side: str = "yes",
    domain: str = "crypto",
    settled_at: datetime | None = None,
) -> SettlementEvent:
    """Create a SettlementEvent for testing."""
    return SettlementEvent(
        contract_id=contract_id,
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=realized_pnl_cents,
        side=side,
        domain=domain,
        settled_at=settled_at or datetime.now(UTC),
    )


def _mock_anthropic_response(data: dict) -> MagicMock:
    """Create a mock anthropic response with text content."""
    content_block = MagicMock()
    content_block.text = json.dumps(data)
    response = MagicMock()
    response.content = [content_block]
    return response


# ============================================================
# Init Tests
# ============================================================


class TestInit:
    """ClaudeTradeReviewer initialization."""

    def test_default_config(self, tmp_path):
        """Creates with default config when none provided."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)

        assert reviewer._config.model == "claude-haiku-4-5-20251001"
        assert reviewer._config.min_pnl_cents_to_review == 100
        assert reviewer.review_count == 0

    def test_disables_llm_no_api_key(self, tmp_path):
        """LLM disabled when no API key available."""
        config = TradeReviewerConfig(api_key="", log_dir=str(tmp_path))

        with patch.dict("os.environ", {}, clear=True):
            reviewer = ClaudeTradeReviewer(config=config)

        assert reviewer._use_llm is False
        assert reviewer._client is None

    @patch("sibyl.learning.trade_reviewer._HAS_ANTHROPIC", True)
    def test_enables_llm_with_api_key(self, tmp_path):
        """LLM enabled when API key is set and anthropic available."""
        config = TradeReviewerConfig(
            api_key="sk-test-key", enabled=True, log_dir=str(tmp_path)
        )

        with patch("sibyl.learning.trade_reviewer.anthropic") as mock_anthropic:
            reviewer = ClaudeTradeReviewer(config=config)

        assert reviewer._use_llm is True

    def test_disables_llm_when_not_enabled(self, tmp_path):
        """LLM disabled when config.enabled is False."""
        config = TradeReviewerConfig(
            api_key="sk-test-key", enabled=False, log_dir=str(tmp_path)
        )
        reviewer = ClaudeTradeReviewer(config=config)

        assert reviewer._use_llm is False


# ============================================================
# on_settlement Tests
# ============================================================


class TestOnSettlement:
    """Settlement event handling."""

    def test_skips_small_pnl(self, tmp_path):
        """Trades with |PnL| below threshold are skipped."""
        config = TradeReviewerConfig(
            min_pnl_cents_to_review=100, log_dir=str(tmp_path)
        )
        reviewer = ClaudeTradeReviewer(config=config)

        event = _make_event(realized_pnl_cents=50)  # Below 100 threshold
        reviewer.on_settlement(event)

        assert reviewer.review_count == 0

    def test_skips_small_negative_pnl(self, tmp_path):
        """Small negative PnL is also skipped (uses abs)."""
        config = TradeReviewerConfig(
            min_pnl_cents_to_review=100, log_dir=str(tmp_path)
        )
        reviewer = ClaudeTradeReviewer(config=config)

        event = _make_event(realized_pnl_cents=-50)
        reviewer.on_settlement(event)

        assert reviewer.review_count == 0

    def test_reviews_large_pnl(self, tmp_path):
        """Trades with |PnL| above threshold are reviewed."""
        config = TradeReviewerConfig(
            min_pnl_cents_to_review=100, log_dir=str(tmp_path)
        )
        reviewer = ClaudeTradeReviewer(config=config)

        event = _make_event(realized_pnl_cents=500)
        reviewer.on_settlement(event)

        assert reviewer.review_count == 1

    def test_reviews_large_negative_pnl(self, tmp_path):
        """Large negative PnL is also reviewed."""
        config = TradeReviewerConfig(
            min_pnl_cents_to_review=100, log_dir=str(tmp_path)
        )
        reviewer = ClaudeTradeReviewer(config=config)

        event = _make_event(realized_pnl_cents=-500)
        reviewer.on_settlement(event)

        assert reviewer.review_count == 1


# ============================================================
# review Tests
# ============================================================


class TestReview:
    """Trade review output."""

    def test_review_returns_trade_review(self, tmp_path):
        """review() returns a TradeReview dataclass."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)

        event = _make_event()
        result = reviewer.review(event)

        assert isinstance(result, TradeReview)
        assert result.contract_id == "KXBTC-2603-UP"
        assert result.domain == "crypto"


# ============================================================
# _review_heuristic Tests
# ============================================================


class TestReviewHeuristic:
    """Rule-based review logic."""

    def test_correct_when_high_prob_and_outcome(self, tmp_path):
        """Model correct: prob > 0.5 and outcome is True."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)

        event = _make_event(predicted_prob=0.75, outcome=True)
        result = reviewer._review_heuristic(event)

        assert result.verdict == "correct"
        assert result.what_model_got_right == "Directional call"
        assert result.used_llm is False

    def test_correct_when_low_prob_and_no_outcome(self, tmp_path):
        """Model correct: prob <= 0.5 and outcome is False."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)

        event = _make_event(predicted_prob=0.30, outcome=False)
        result = reviewer._review_heuristic(event)

        assert result.verdict == "correct"

    def test_incorrect_when_model_wrong(self, tmp_path):
        """Model wrong: prob > 0.5 but outcome is False."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)

        event = _make_event(predicted_prob=0.80, outcome=False)
        result = reviewer._review_heuristic(event)

        assert result.verdict == "incorrect"
        assert result.what_model_missed == "Outcome direction"

    def test_marginal_when_prob_near_half(self, tmp_path):
        """Marginal verdict when probability is near 0.5."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)

        event = _make_event(predicted_prob=0.52, outcome=True)
        result = reviewer._review_heuristic(event)

        assert result.verdict == "marginal"

    def test_suggestions_for_confident_wrong(self, tmp_path):
        """Confident-wrong trades get investigation suggestions."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)

        event = _make_event(predicted_prob=0.85, outcome=False)
        result = reviewer._review_heuristic(event)

        assert len(result.feature_suggestions) >= 1
        assert "confident" in result.feature_suggestions[0].lower()

    def test_crypto_domain_suggestion(self, tmp_path):
        """Crypto losses get macro regime check suggestion."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)

        event = _make_event(
            predicted_prob=0.80, outcome=False, domain="crypto"
        )
        result = reviewer._review_heuristic(event)

        suggestions_text = " ".join(result.feature_suggestions)
        assert "macro" in suggestions_text.lower() or "regime" in suggestions_text.lower()

    def test_confidence_is_low(self, tmp_path):
        """Heuristic reviews have low confidence."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)

        result = reviewer._review_heuristic(_make_event())
        assert result.confidence_in_review == 0.3

    def test_reviewed_at_populated(self, tmp_path):
        """reviewed_at is set to current time."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)

        result = reviewer._review_heuristic(_make_event())
        assert result.reviewed_at != ""


# ============================================================
# _review_llm Tests
# ============================================================


class TestReviewLLM:
    """Claude-powered review (mocked)."""

    @patch("sibyl.learning.trade_reviewer._HAS_ANTHROPIC", True)
    def test_review_llm_parses_response(self, tmp_path):
        """Parses Claude JSON response into TradeReview."""
        config = TradeReviewerConfig(
            api_key="sk-test", enabled=True, log_dir=str(tmp_path)
        )
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response({
            "verdict": "incorrect",
            "what_model_got_right": "Direction was plausible",
            "what_model_missed": "Macro shift occurred",
            "information_available_at_entry": "FOMC minutes released",
            "feature_suggestions": ["Add FOMC proximity feature"],
            "confidence_in_review": 0.85,
        })

        with patch("sibyl.learning.trade_reviewer.anthropic") as mock_mod:
            mock_mod.Anthropic.return_value = mock_client
            reviewer = ClaudeTradeReviewer(config=config)

        # Replace client with our mock
        reviewer._client = mock_client
        reviewer._use_llm = True

        result = reviewer._review_llm(_make_event())

        assert result.verdict == "incorrect"
        assert result.what_model_got_right == "Direction was plausible"
        assert result.what_model_missed == "Macro shift occurred"
        assert len(result.feature_suggestions) == 1
        assert result.confidence_in_review == 0.85
        assert result.used_llm is True

    @patch("sibyl.learning.trade_reviewer._HAS_ANTHROPIC", True)
    def test_review_llm_falls_back_on_exception(self, tmp_path):
        """Falls back to heuristic when Claude call fails."""
        config = TradeReviewerConfig(
            api_key="sk-test", enabled=True, log_dir=str(tmp_path)
        )
        mock_client = MagicMock()
        mock_client.messages.create.side_effect = Exception("API error")

        with patch("sibyl.learning.trade_reviewer.anthropic") as mock_mod:
            mock_mod.Anthropic.return_value = mock_client
            reviewer = ClaudeTradeReviewer(config=config)

        reviewer._client = mock_client
        reviewer._use_llm = True

        # review() should catch the exception and fall back
        result = reviewer.review(_make_event())

        assert result.used_llm is False
        assert result.verdict in ("correct", "incorrect", "marginal")

    @patch("sibyl.learning.trade_reviewer._HAS_ANTHROPIC", True)
    def test_review_llm_tracks_cost(self, tmp_path):
        """Each LLM review increments daily cost."""
        config = TradeReviewerConfig(
            api_key="sk-test", enabled=True, log_dir=str(tmp_path)
        )
        mock_client = MagicMock()
        mock_client.messages.create.return_value = _mock_anthropic_response({
            "verdict": "correct",
            "confidence_in_review": 0.7,
        })

        with patch("sibyl.learning.trade_reviewer.anthropic") as mock_mod:
            mock_mod.Anthropic.return_value = mock_client
            reviewer = ClaudeTradeReviewer(config=config)

        reviewer._client = mock_client
        reviewer._use_llm = True

        assert reviewer.daily_cost_usd == 0.0
        reviewer._review_llm(_make_event())
        assert reviewer.daily_cost_usd > 0.0


# ============================================================
# Persistence Tests
# ============================================================


class TestPersistence:
    """Review persistence to parquet."""

    def test_save_review_creates_parquet(self, tmp_path):
        """_save_review creates a parquet file for the domain."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)

        review = TradeReview(
            contract_id="KXBTC-2603-UP",
            domain="crypto",
            verdict="correct",
            reviewed_at="2026-02-28T10:00:00",
        )
        reviewer._save_review(review)

        parquet_path = tmp_path / "reviews_crypto.parquet"
        assert parquet_path.exists()

        df = pd.read_parquet(parquet_path)
        assert len(df) == 1
        assert df.iloc[0]["contract_id"] == "KXBTC-2603-UP"
        assert df.iloc[0]["verdict"] == "correct"

    def test_save_review_appends(self, tmp_path):
        """Multiple saves append to the same file."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)

        for i in range(3):
            review = TradeReview(
                contract_id=f"CONTRACT-{i}",
                domain="nfl",
                reviewed_at="2026-02-28T10:00:00",
            )
            reviewer._save_review(review)

        df = pd.read_parquet(tmp_path / "reviews_nfl.parquet")
        assert len(df) == 3


# ============================================================
# get_reviews Tests
# ============================================================


class TestGetReviews:
    """Review retrieval and filtering."""

    def test_get_all_reviews(self, tmp_path):
        """Returns all collected reviews."""
        config = TradeReviewerConfig(
            min_pnl_cents_to_review=0, log_dir=str(tmp_path)
        )
        reviewer = ClaudeTradeReviewer(config=config)

        for domain in ["crypto", "nfl", "crypto"]:
            event = _make_event(domain=domain, realized_pnl_cents=200)
            reviewer.on_settlement(event)

        all_reviews = reviewer.get_reviews()
        assert len(all_reviews) == 3

    def test_get_reviews_filters_by_domain(self, tmp_path):
        """Filters reviews by domain when specified."""
        config = TradeReviewerConfig(
            min_pnl_cents_to_review=0, log_dir=str(tmp_path)
        )
        reviewer = ClaudeTradeReviewer(config=config)

        for domain in ["crypto", "nfl", "crypto"]:
            event = _make_event(domain=domain, realized_pnl_cents=200)
            reviewer.on_settlement(event)

        crypto_reviews = reviewer.get_reviews(domain="crypto")
        assert len(crypto_reviews) == 2

        nfl_reviews = reviewer.get_reviews(domain="nfl")
        assert len(nfl_reviews) == 1


# ============================================================
# Properties Tests
# ============================================================


class TestProperties:
    """review_count and daily_cost_usd."""

    def test_review_count(self, tmp_path):
        """review_count tracks number of reviews."""
        config = TradeReviewerConfig(
            min_pnl_cents_to_review=0, log_dir=str(tmp_path)
        )
        reviewer = ClaudeTradeReviewer(config=config)

        assert reviewer.review_count == 0
        reviewer.on_settlement(_make_event(realized_pnl_cents=200))
        assert reviewer.review_count == 1
        reviewer.on_settlement(_make_event(realized_pnl_cents=300))
        assert reviewer.review_count == 2

    def test_daily_cost_usd_starts_zero(self, tmp_path):
        """Daily cost starts at zero."""
        config = TradeReviewerConfig(log_dir=str(tmp_path))
        reviewer = ClaudeTradeReviewer(config=config)
        assert reviewer.daily_cost_usd == 0.0


# ============================================================
# SettlementBus Integration Tests
# ============================================================


class TestSettlementBusIntegration:
    """Integration with SettlementBus pub/sub."""

    def test_subscribe_and_receive(self, tmp_path):
        """Reviewer receives events when subscribed to bus."""
        config = TradeReviewerConfig(
            min_pnl_cents_to_review=0, log_dir=str(tmp_path)
        )
        reviewer = ClaudeTradeReviewer(config=config)

        bus = SettlementBus()
        bus.subscribe(reviewer)

        event = _make_event(realized_pnl_cents=200)
        bus.publish(event)

        assert reviewer.review_count == 1
