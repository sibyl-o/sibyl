"""Tests for the CryptoCompare news sentiment analyzer."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import httpx
import pytest

from sibyl.domains.crypto.data.news_sentiment import (
    BEARISH_TERMS,
    BULLISH_TERMS,
    CRYPTOCOMPARE_NEWS_URL,
    NewsSentimentAnalyzer,
    NewsSentimentConfig,
    NewsSentimentSnapshot,
)

# ── Snapshot tests ──────────────────────────────────────────────────


class TestNewsSentimentSnapshot:
    """Tests for the NewsSentimentSnapshot frozen dataclass."""

    def test_default_snapshot_is_default(self):
        snap = NewsSentimentSnapshot()
        assert snap.is_default is True

    def test_non_default_with_score(self):
        snap = NewsSentimentSnapshot(news_sentiment_score=0.5)
        assert snap.is_default is False

    def test_non_default_with_volume(self):
        snap = NewsSentimentSnapshot(news_sentiment_volume=0.3)
        assert snap.is_default is False

    def test_non_default_with_article_count(self):
        snap = NewsSentimentSnapshot(article_count=5)
        assert snap.is_default is False

    def test_frozen(self):
        snap = NewsSentimentSnapshot()
        with pytest.raises(AttributeError):
            snap.news_sentiment_score = 0.5  # type: ignore[misc]

    def test_all_fields_populated(self):
        snap = NewsSentimentSnapshot(
            news_sentiment_score=0.75,
            news_sentiment_volume=0.6,
            article_count=30,
        )
        assert snap.news_sentiment_score == 0.75
        assert snap.news_sentiment_volume == 0.6
        assert snap.article_count == 30
        assert snap.is_default is False


# ── Config tests ────────────────────────────────────────────────────


class TestNewsSentimentConfig:
    """Tests for the NewsSentimentConfig dataclass."""

    def test_defaults(self):
        cfg = NewsSentimentConfig()
        assert cfg.api_key == ""
        assert cfg.timeout == 10.0
        assert cfg.max_articles == 50
        assert cfg.lookback_hours == 24
        assert cfg.base_url == CRYPTOCOMPARE_NEWS_URL

    def test_custom_values(self):
        cfg = NewsSentimentConfig(
            api_key="my-key",
            timeout=5.0,
            max_articles=100,
            lookback_hours=48,
            base_url="https://custom.api/news/",
        )
        assert cfg.api_key == "my-key"
        assert cfg.timeout == 5.0
        assert cfg.max_articles == 100
        assert cfg.lookback_hours == 48
        assert cfg.base_url == "https://custom.api/news/"


# ── Headline scoring tests ─────────────────────────────────────────


class TestScoreHeadline:
    """Tests for NewsSentimentAnalyzer._score_headline()."""

    def test_neutral_headline(self):
        score = NewsSentimentAnalyzer._score_headline(
            "Bitcoin price holds steady at $50k",
        )
        assert score == 0.0

    def test_bullish_headline(self):
        score = NewsSentimentAnalyzer._score_headline(
            "Bitcoin rally pushes price to all-time high",
        )
        assert score > 0.0
        assert score <= 1.0

    def test_bearish_headline(self):
        score = NewsSentimentAnalyzer._score_headline(
            "Major hack leads to crypto crash and dump",
        )
        assert score < 0.0
        assert score >= -1.0

    def test_mixed_headline(self):
        """Headline with equal bullish and bearish terms scores 0.0."""
        score = NewsSentimentAnalyzer._score_headline(
            "Rally ends in crash",
        )
        # 1 bullish (rally), 1 bearish (crash) → (1-1)/2 = 0.0
        assert score == 0.0

    def test_case_insensitive(self):
        score_lower = NewsSentimentAnalyzer._score_headline("bullish rally")
        score_upper = NewsSentimentAnalyzer._score_headline("BULLISH RALLY")
        assert score_lower == score_upper

    def test_empty_headline(self):
        score = NewsSentimentAnalyzer._score_headline("")
        assert score == 0.0

    def test_purely_bullish(self):
        """Score should be 1.0 when all matches are bullish."""
        score = NewsSentimentAnalyzer._score_headline(
            "Bullish surge and rally!",
        )
        assert score == 1.0

    def test_purely_bearish(self):
        """Score should be -1.0 when all matches are bearish."""
        score = NewsSentimentAnalyzer._score_headline(
            "Crash dump plunge",
        )
        assert score == -1.0

    def test_multi_word_term(self):
        """Multi-word terms like 'all-time high' are matched."""
        score = NewsSentimentAnalyzer._score_headline(
            "Bitcoin hits all-time high",
        )
        assert score > 0.0

    def test_etf_approved(self):
        score = NewsSentimentAnalyzer._score_headline(
            "SEC says ETF approved for bitcoin",
        )
        assert score > 0.0


# ── Fetch / API tests ──────────────────────────────────────────────


def _make_mock_client(response_data: dict | None = None, *, error: Exception | None = None):
    """Helper: build mock httpx.Client context manager."""
    mock_client = MagicMock()
    if error is not None:
        mock_client.get.side_effect = error
    else:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = response_data or {}
        mock_client.get.return_value = mock_resp
    mock_client.__enter__ = MagicMock(return_value=mock_client)
    mock_client.__exit__ = MagicMock(return_value=False)
    return mock_client


def _recent_article(title: str, offset_hours: float = 1.0) -> dict:
    """Build a recent article dict for testing."""
    return {
        "title": title,
        "published_on": int(time.time() - offset_hours * 3600),
    }


class TestNewsSentimentAnalyzerFetch:
    """Tests for NewsSentimentAnalyzer.fetch()."""

    def test_fetch_returns_snapshot(self):
        """Successful fetch returns a populated snapshot."""
        data = {
            "Data": [
                _recent_article("Bitcoin rally surges to new high"),
                _recent_article("Market holds steady"),
                _recent_article("Bearish outlook as crash looms"),
            ]
        }
        mock_client = _make_mock_client(data)

        analyzer = NewsSentimentAnalyzer()
        with patch("sibyl.domains.crypto.data.news_sentiment.httpx.Client") as mock_cls:
            mock_cls.return_value = mock_client
            result = analyzer.fetch("BTC")

        assert isinstance(result, NewsSentimentSnapshot)
        assert result.article_count == 3
        assert not result.is_default

    def test_graceful_failure_network_error(self):
        """Network error returns default snapshot."""
        mock_client = _make_mock_client(error=httpx.ConnectError("connection failed"))
        analyzer = NewsSentimentAnalyzer()
        with patch("sibyl.domains.crypto.data.news_sentiment.httpx.Client") as mock_cls:
            mock_cls.return_value = mock_client
            result = analyzer.fetch("BTC")
        assert result.is_default

    def test_graceful_failure_http_error(self):
        """HTTP 500 returns default snapshot."""
        mock_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "500",
            request=MagicMock(),
            response=MagicMock(),
        )
        mock_client.get.return_value = mock_resp
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)

        analyzer = NewsSentimentAnalyzer()
        with patch("sibyl.domains.crypto.data.news_sentiment.httpx.Client") as mock_cls:
            mock_cls.return_value = mock_client
            result = analyzer.fetch("BTC")
        assert result.is_default

    def test_graceful_failure_malformed_json(self):
        """Malformed JSON (missing Data key) returns default."""
        mock_client = _make_mock_client({"error": "bad request"})
        analyzer = NewsSentimentAnalyzer()
        with patch("sibyl.domains.crypto.data.news_sentiment.httpx.Client") as mock_cls:
            mock_cls.return_value = mock_client
            result = analyzer.fetch("BTC")
        assert result.is_default

    def test_api_key_passed_as_param(self):
        """API key is passed as query parameter when provided."""
        data = {"Data": [_recent_article("Bitcoin rally")]}
        mock_client = _make_mock_client(data)

        config = NewsSentimentConfig(api_key="test-key-123")
        analyzer = NewsSentimentAnalyzer(config)
        with patch("sibyl.domains.crypto.data.news_sentiment.httpx.Client") as mock_cls:
            mock_cls.return_value = mock_client
            analyzer.fetch("BTC")

            call_kwargs = mock_client.get.call_args
            params = call_kwargs.kwargs.get("params", {})
            assert params.get("api_key") == "test-key-123"

    def test_no_api_key_no_param(self):
        """No API key means no api_key param."""
        data = {"Data": [_recent_article("Bitcoin steady")]}
        mock_client = _make_mock_client(data)

        analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key=""))
        with patch("sibyl.domains.crypto.data.news_sentiment.httpx.Client") as mock_cls:
            mock_cls.return_value = mock_client
            analyzer.fetch("BTC")

            call_kwargs = mock_client.get.call_args
            params = call_kwargs.kwargs.get("params", {})
            assert "api_key" not in params

    def test_asset_case_insensitive(self):
        """Asset is uppercased in the categories param."""
        data = {"Data": [_recent_article("ETH update")]}
        mock_client = _make_mock_client(data)

        analyzer = NewsSentimentAnalyzer()
        with patch("sibyl.domains.crypto.data.news_sentiment.httpx.Client") as mock_cls:
            mock_cls.return_value = mock_client
            analyzer.fetch("eth")

            call_kwargs = mock_client.get.call_args
            params = call_kwargs.kwargs.get("params", {})
            assert params.get("categories") == "ETH"


# ── _parse_response tests ──────────────────────────────────────────


class TestParseResponse:
    """Tests for NewsSentimentAnalyzer._parse_response()."""

    def test_empty_articles_returns_default(self):
        analyzer = NewsSentimentAnalyzer()
        result = analyzer._parse_response({"Data": []})
        assert result.is_default

    def test_data_not_list_returns_default(self):
        """If Data is not a list (e.g. dict), return default."""
        analyzer = NewsSentimentAnalyzer()
        result = analyzer._parse_response({"Data": {"error": "bad"}})
        assert result.is_default

    def test_lookback_filter(self):
        """Articles older than lookback_hours are excluded."""
        old_article = {
            "title": "Old bullish rally",
            "published_on": int(time.time() - 48 * 3600),  # 48 hours ago
        }
        recent_article = _recent_article("Recent crash")

        config = NewsSentimentConfig(lookback_hours=24)
        analyzer = NewsSentimentAnalyzer(config)
        result = analyzer._parse_response({"Data": [old_article, recent_article]})

        # Only the recent article should be scored
        assert result.article_count == 1
        assert result.news_sentiment_score < 0.0  # bearish

    def test_max_articles_cap(self):
        """Only max_articles articles are scored."""
        articles = [_recent_article(f"Article {i}") for i in range(100)]
        config = NewsSentimentConfig(max_articles=10)
        analyzer = NewsSentimentAnalyzer(config)
        result = analyzer._parse_response({"Data": articles})

        assert result.article_count == 10

    def test_volume_normalization(self):
        """Volume is article_count / max_articles, capped at 1.0."""
        articles = [_recent_article(f"Article {i}") for i in range(25)]
        config = NewsSentimentConfig(max_articles=50)
        analyzer = NewsSentimentAnalyzer(config)
        result = analyzer._parse_response({"Data": articles})

        assert result.news_sentiment_volume == pytest.approx(0.5, abs=0.01)
        assert result.article_count == 25

    def test_volume_capped_at_one(self):
        """Volume never exceeds 1.0 even with more articles than max."""
        # All 60 articles are recent, but only first 50 are scored
        articles = [_recent_article(f"Article {i}") for i in range(60)]
        config = NewsSentimentConfig(max_articles=50)
        analyzer = NewsSentimentAnalyzer(config)
        result = analyzer._parse_response({"Data": articles})

        assert result.news_sentiment_volume <= 1.0
        assert result.article_count == 50

    def test_articles_with_missing_title(self):
        """Articles with no title are skipped."""
        articles = [
            _recent_article("Bullish rally"),
            {"published_on": int(time.time())},  # no title
            {"published_on": int(time.time()), "title": ""},  # empty title
        ]
        analyzer = NewsSentimentAnalyzer()
        result = analyzer._parse_response({"Data": articles})

        # Only the first article has a valid title
        assert result.article_count == 1

    def test_articles_with_non_string_title(self):
        """Articles with non-string title are skipped."""
        articles = [
            {"published_on": int(time.time()), "title": 12345},
            _recent_article("Valid headline"),
        ]
        analyzer = NewsSentimentAnalyzer()
        result = analyzer._parse_response({"Data": articles})
        assert result.article_count == 1

    def test_non_dict_articles_filtered(self):
        """Non-dict entries in the Data list are skipped."""
        articles = [
            "not a dict",
            42,
            _recent_article("Valid bullish headline"),
        ]
        analyzer = NewsSentimentAnalyzer()
        result = analyzer._parse_response({"Data": articles})
        assert result.article_count == 1

    def test_all_neutral_headlines(self):
        """All neutral headlines produce score of 0.0."""
        articles = [
            _recent_article("Bitcoin price at $50,000"),
            _recent_article("Market update for today"),
        ]
        analyzer = NewsSentimentAnalyzer()
        result = analyzer._parse_response({"Data": articles})
        assert result.news_sentiment_score == 0.0
        assert result.article_count == 2


# ── Keyword lists integrity ────────────────────────────────────────


class TestKeywordLists:
    """Sanity checks for the keyword lists."""

    def test_bullish_terms_nonempty(self):
        assert len(BULLISH_TERMS) > 0

    def test_bearish_terms_nonempty(self):
        assert len(BEARISH_TERMS) > 0

    def test_no_overlap(self):
        """Bullish and bearish term lists should not overlap."""
        overlap = set(BULLISH_TERMS) & set(BEARISH_TERMS)
        assert overlap == set()

    def test_all_lowercase(self):
        """All terms should be lowercase for consistent matching."""
        for term in BULLISH_TERMS + BEARISH_TERMS:
            assert term == term.lower(), f"Term not lowercase: {term}"


# ── Rate-limit tripwire + response TTL cache (quota incident 2026-07-23) ──


def _mock_client(monkeypatch, body: dict):
    """Patch httpx.Client so every GET returns `body` as HTTP 200; return the mock."""
    client = MagicMock()
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = body
    resp.raise_for_status.return_value = None
    client.get.return_value = resp
    cm = MagicMock()
    cm.__enter__.return_value = client
    cm.__exit__.return_value = False
    monkeypatch.setattr(
        "sibyl.domains.crypto.data.news_sentiment.httpx.Client", MagicMock(return_value=cm)
    )
    return client


_RATE_LIMITED_BODY = {
    "Response": "Error",
    "Message": "You are over your rate limit please upgrade your account!",
    "Type": 99,
    "Data": {},
}


class TestRateLimitTripwire:
    """CryptoCompare returns rate-limit errors as HTTP 200 bodies (Type=99) —
    they must be LOUD, not silent all-zero degradation (the PR-A2b class)."""

    def test_rate_limited_fetch_logs_warning(self, monkeypatch, caplog):
        _mock_client(monkeypatch, _RATE_LIMITED_BODY)
        analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key="k"))
        with caplog.at_level("WARNING"):
            snap = analyzer.fetch("BTC")
        assert snap.is_default
        assert any("rate limit" in r.message.lower() for r in caplog.records)

    def test_rate_limited_headlines_logs_warning_returns_empty(self, monkeypatch, caplog):
        _mock_client(monkeypatch, _RATE_LIMITED_BODY)
        analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key="k"))
        with caplog.at_level("WARNING"):
            titles = analyzer.fetch_headlines("ETH")
        assert titles == []
        assert any("rate limit" in r.message.lower() for r in caplog.records)

    def test_rate_limited_response_is_cached_no_hammering(self, monkeypatch):
        # During a limited window, re-fetching every cycle burns quota for nothing —
        # the limited body must be cached like any other response.
        client = _mock_client(monkeypatch, _RATE_LIMITED_BODY)
        analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key="k"))
        analyzer.fetch("BTC")
        analyzer.fetch("BTC")
        analyzer.fetch_headlines("BTC")
        assert client.get.call_count == 1

    def test_normal_body_no_warning(self, monkeypatch, caplog):
        body = {"Data": [{"title": "BTC rally", "published_on": int(time.time())}]}
        _mock_client(monkeypatch, body)
        analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key="k"))
        with caplog.at_level("WARNING"):
            snap = analyzer.fetch("BTC")
        assert not snap.is_default
        assert not any("rate limit" in r.message.lower() for r in caplog.records)


class TestResponseTTLCache:
    """One HTTP call per asset per TTL window serves both fetch() and
    fetch_headlines() — bounds daily quota regardless of caller cadence
    (the 5-min signal-cache refresh burned 484 calls/day against a 100/day cap)."""

    def test_config_default_ttl(self):
        assert NewsSentimentConfig().ttl_seconds == 1800.0

    def test_second_fetch_within_ttl_uses_cache(self, monkeypatch):
        body = {"Data": [{"title": "BTC surge", "published_on": int(time.time())}]}
        client = _mock_client(monkeypatch, body)
        analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key="k"))
        s1 = analyzer.fetch("BTC")
        s2 = analyzer.fetch("BTC")
        assert client.get.call_count == 1
        assert s1 == s2

    def test_cache_shared_between_fetch_and_headlines(self, monkeypatch):
        body = {"Data": [{"title": "BTC surge", "published_on": int(time.time())}]}
        client = _mock_client(monkeypatch, body)
        analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key="k"))
        analyzer.fetch("BTC")
        titles = analyzer.fetch_headlines("BTC")
        assert client.get.call_count == 1
        assert titles == ["BTC surge"]

    def test_assets_cached_independently(self, monkeypatch):
        body = {"Data": []}
        client = _mock_client(monkeypatch, body)
        analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key="k"))
        analyzer.fetch("BTC")
        analyzer.fetch("ETH")
        assert client.get.call_count == 2

    def test_ttl_zero_disables_cache(self, monkeypatch):
        body = {"Data": []}
        client = _mock_client(monkeypatch, body)
        analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key="k", ttl_seconds=0.0))
        analyzer.fetch("BTC")
        analyzer.fetch("BTC")
        assert client.get.call_count == 2

    def test_expired_entry_refetches(self, monkeypatch):
        body = {"Data": []}
        client = _mock_client(monkeypatch, body)
        analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key="k", ttl_seconds=1800.0))
        analyzer.fetch("BTC")
        # Age the cache entry past the TTL
        key, (ts, data) = next(iter(analyzer._response_cache.items()))
        analyzer._response_cache[key] = (ts - 1801.0, data)
        analyzer.fetch("BTC")
        assert client.get.call_count == 2


class TestNonRateLimitErrorBodies:
    """Panel (GLM): a non-rate-limit Error body (e.g. invalid key) cached silently
    for the full TTL would make a config error look like 'no news' for 30 minutes."""

    def test_error_body_logs_warning(self, monkeypatch, caplog):
        body = {"Response": "Error", "Message": "Invalid api key", "Type": 1, "Data": {}}
        _mock_client(monkeypatch, body)
        analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key="bad"))
        with caplog.at_level("WARNING"):
            snap = analyzer.fetch("BTC")
        assert snap.is_default
        assert any("Invalid api key" in r.message for r in caplog.records)

    def test_error_body_not_double_warned_as_rate_limit(self, monkeypatch, caplog):
        body = {"Response": "Error", "Message": "Invalid api key", "Type": 1, "Data": {}}
        _mock_client(monkeypatch, body)
        analyzer = NewsSentimentAnalyzer(NewsSentimentConfig(api_key="bad"))
        with caplog.at_level("WARNING"):
            analyzer.fetch("BTC")
        assert not any("rate limit" in r.message.lower() for r in caplog.records)
