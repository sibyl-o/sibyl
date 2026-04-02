"""Tests for EquityFinnhubNewsFetcher and _headline_sentiment."""

from __future__ import annotations

import pytest

from sibyl.domains.equities.data.finnhub_news_fetcher import (
    EquityFinnhubNewsFetcher,
    _headline_sentiment,
)


# ------------------------------------------------------------------ #
#  _headline_sentiment                                                #
# ------------------------------------------------------------------ #


class TestHeadlineSentiment:
    def test_positive_headline(self) -> None:
        assert _headline_sentiment("Stock surges on strong earnings") == 1.0

    def test_negative_headline(self) -> None:
        assert _headline_sentiment("Company crashes after fraud investigation") == -1.0

    def test_neutral_headline(self) -> None:
        assert _headline_sentiment("Company announces new product") == 0.0

    def test_optimistic_stem_matches(self) -> None:
        assert _headline_sentiment("Analysts are optimistic about outlook") == 1.0

    def test_acceleration_stem_matches(self) -> None:
        assert _headline_sentiment("Revenue acceleration drives stock higher") == 1.0

    def test_investigating_stem_matches(self) -> None:
        assert _headline_sentiment("SEC investigating the company") == -1.0

    def test_dropped_matches_negative(self) -> None:
        assert _headline_sentiment("Stock dropped after earnings miss") == -1.0

    def test_mixed_sentiment_pos_wins(self) -> None:
        # "surges" + "strong" = 2 positive, "recession" = 1 negative -> pos wins
        assert (
            _headline_sentiment("Stock surges on strong growth despite recession fears")
            == 1.0
        )

    def test_empty_string_neutral(self) -> None:
        assert _headline_sentiment("") == 0.0

    def test_no_keywords_neutral(self) -> None:
        assert _headline_sentiment("Quarterly report released today") == 0.0

    def test_multiple_positive_keywords(self) -> None:
        assert _headline_sentiment("Earnings beat expectations, stock soars to record high") == 1.0

    def test_multiple_negative_keywords(self) -> None:
        assert _headline_sentiment("Stock plunges after lawsuit and layoffs announced") == -1.0

    def test_case_insensitive(self) -> None:
        assert _headline_sentiment("STOCK SURGES ON STRONG RESULTS") == 1.0
        assert _headline_sentiment("company crashes after FRAUD") == -1.0

    def test_tie_returns_zero(self) -> None:
        # One positive (bullish), one negative (bearish)
        assert _headline_sentiment("Bullish outlook despite bearish market") == 0.0


# ------------------------------------------------------------------ #
#  EquityFinnhubNewsFetcher                                           #
# ------------------------------------------------------------------ #


class TestEquityFinnhubNewsFetcher:
    def test_init_with_explicit_key(self) -> None:
        fetcher = EquityFinnhubNewsFetcher(api_key="test-key")
        assert fetcher._api_key == "test-key"

    def test_init_without_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
        fetcher = EquityFinnhubNewsFetcher()
        assert fetcher._api_key == ""

    def test_init_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FINNHUB_API_KEY", "env-key-123")
        fetcher = EquityFinnhubNewsFetcher()
        assert fetcher._api_key == "env-key-123"

    def test_require_key_raises_without_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
        fetcher = EquityFinnhubNewsFetcher()
        with pytest.raises(ValueError, match="FINNHUB_API_KEY"):
            fetcher._require_key()

    def test_require_key_returns_key(self) -> None:
        fetcher = EquityFinnhubNewsFetcher(api_key="my-key")
        assert fetcher._require_key() == "my-key"

    @pytest.mark.asyncio
    async def test_fetch_news_no_key_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
        fetcher = EquityFinnhubNewsFetcher()
        with pytest.raises(ValueError, match="FINNHUB_API_KEY"):
            await fetcher.fetch_news("AAPL")
        await fetcher.close()
