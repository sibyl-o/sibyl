"""Tests for the CryptoCompare sentiment data fetcher."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx

from sibyl.domains.crypto.data.sentiment_fetcher import (
    ASSET_COIN_IDS,
    CryptoSentimentFetcher,
    SentimentSnapshot,
)


class TestSentimentSnapshot:
    """Tests for the SentimentSnapshot dataclass."""

    def test_default_snapshot_is_default(self):
        """Default snapshot has is_default=True."""
        snap = SentimentSnapshot()
        assert snap.is_default is True

    def test_non_default_snapshot(self):
        """Snapshot with any non-zero value is not default."""
        snap = SentimentSnapshot(social_volume=0.5)
        assert snap.is_default is False

    def test_non_default_with_subscribers(self):
        """Snapshot with subscribers is not default."""
        snap = SentimentSnapshot(reddit_subscribers=100)
        assert snap.is_default is False


class TestCryptoSentimentFetcher:
    """Tests for CryptoSentimentFetcher."""

    def _make_response(self, data: dict) -> MagicMock:
        """Create a mock httpx.Response."""
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        resp.json.return_value = data
        return resp

    def test_fetch_returns_snapshot(self):
        """Successful fetch returns a populated SentimentSnapshot."""
        data = {
            "Data": {
                "General": {"Points": 1000},
                "Reddit": {"subscribers": 5000, "active_users": 100},
                "Twitter": {"followers": 50000},
            },
        }
        mock_resp = self._make_response(data)

        fetcher = CryptoSentimentFetcher()
        with patch("sibyl.domains.crypto.data.sentiment_fetcher.httpx.Client") as mock_cls:
            mock_client = MagicMock()
            mock_client.get.return_value = mock_resp
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_cls.return_value = mock_client

            result = fetcher.fetch("BTC")

        assert isinstance(result, SentimentSnapshot)
        assert result.reddit_subscribers == 5000
        assert result.reddit_active_users == 100
        assert result.twitter_followers == 50000
        assert result.social_volume > 0.0
        assert not result.is_default

    def test_fetch_graceful_failure_network_error(self):
        """Network error returns default snapshot, no crash."""
        fetcher = CryptoSentimentFetcher()
        with patch("sibyl.domains.crypto.data.sentiment_fetcher.httpx.Client") as mock_cls:
            mock_client = MagicMock()
            mock_client.get.side_effect = httpx.ConnectError("connection failed")
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_cls.return_value = mock_client

            result = fetcher.fetch("BTC")

        assert result.is_default

    def test_fetch_graceful_failure_http_error(self):
        """HTTP 500 returns default snapshot."""
        fetcher = CryptoSentimentFetcher()
        with patch("sibyl.domains.crypto.data.sentiment_fetcher.httpx.Client") as mock_cls:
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
            mock_cls.return_value = mock_client

            result = fetcher.fetch("BTC")

        assert result.is_default

    def test_parse_response_extracts_fields(self):
        """_parse_response extracts Reddit, Twitter, and social volume."""
        data = {
            "Data": {
                "General": {"Points": 500000},
                "Reddit": {"subscribers": 10000, "active_users": 500},
                "Twitter": {"followers": 100000},
            },
        }
        fetcher = CryptoSentimentFetcher()
        result = fetcher._parse_response(data)

        assert result.reddit_subscribers == 10000
        assert result.reddit_active_users == 500
        assert result.twitter_followers == 100000
        assert 0.0 < result.social_volume <= 1.0

    def test_parse_response_handles_missing_fields(self):
        """Missing nested fields default to zero."""
        data = {"Data": {}}
        fetcher = CryptoSentimentFetcher()
        result = fetcher._parse_response(data)

        assert result.reddit_subscribers == 0
        assert result.twitter_followers == 0
        assert result.social_volume == 0.0

    def test_unknown_asset_returns_defaults(self):
        """Unknown asset (no coin ID) returns default snapshot immediately."""
        fetcher = CryptoSentimentFetcher()
        result = fetcher.fetch("UNKNOWN_COIN_XYZ")
        assert result.is_default

    def test_api_key_passed_in_header(self):
        """API key is included in request headers when provided."""
        data = {"Data": {"General": {"Points": 0}, "Reddit": {}, "Twitter": {}}}
        mock_resp = self._make_response(data)

        fetcher = CryptoSentimentFetcher(api_key="test-key-123")
        with patch("sibyl.domains.crypto.data.sentiment_fetcher.httpx.Client") as mock_cls:
            mock_client = MagicMock()
            mock_client.get.return_value = mock_resp
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_cls.return_value = mock_client

            fetcher.fetch("BTC")

            # Verify the get call included the authorization header
            call_kwargs = mock_client.get.call_args
            headers = call_kwargs.kwargs.get("headers", {})
            assert headers.get("authorization") == "Apikey test-key-123"

    def test_no_api_key_no_auth_header(self):
        """No API key means no authorization header."""
        data = {"Data": {"General": {"Points": 0}, "Reddit": {}, "Twitter": {}}}
        mock_resp = self._make_response(data)

        fetcher = CryptoSentimentFetcher(api_key="")
        with patch("sibyl.domains.crypto.data.sentiment_fetcher.httpx.Client") as mock_cls:
            mock_client = MagicMock()
            mock_client.get.return_value = mock_resp
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_cls.return_value = mock_client

            fetcher.fetch("BTC")

            call_kwargs = mock_client.get.call_args
            headers = call_kwargs.kwargs.get("headers", {})
            assert "authorization" not in headers

    def test_social_volume_normalization(self):
        """Social volume is normalized to [0, 1] using log scale."""
        fetcher = CryptoSentimentFetcher()

        # Zero points → 0.0
        result = fetcher._parse_response(
            {"Data": {"General": {"Points": 0}, "Reddit": {}, "Twitter": {}}},
        )
        assert result.social_volume == 0.0

        # Very large points → capped at 1.0
        result = fetcher._parse_response(
            {"Data": {"General": {"Points": 10_000_000}, "Reddit": {}, "Twitter": {}}},
        )
        assert result.social_volume == 1.0

    def test_reddit_engagement_ratio_from_reddit_activity(self):
        """Overall sentiment derived from Reddit active/subscriber ratio."""
        fetcher = CryptoSentimentFetcher()

        # High activity ratio → positive sentiment
        result = fetcher._parse_response(
            {
                "Data": {
                    "General": {"Points": 100},
                    "Reddit": {"subscribers": 1000, "active_users": 100},
                    "Twitter": {},
                },
            }
        )
        assert result.reddit_engagement_ratio > 0.0

        # Low activity ratio → negative sentiment
        result = fetcher._parse_response(
            {
                "Data": {
                    "General": {"Points": 100},
                    "Reddit": {"subscribers": 100000, "active_users": 10},
                    "Twitter": {},
                },
            }
        )
        assert result.reddit_engagement_ratio < 0.0

    def test_asset_coin_ids_mapping(self):
        """BTC and ETH have known CryptoCompare coin IDs."""
        assert "BTC" in ASSET_COIN_IDS
        assert "ETH" in ASSET_COIN_IDS
        assert isinstance(ASSET_COIN_IDS["BTC"], int)

    def test_fetch_case_insensitive(self):
        """Asset lookup is case-insensitive."""
        fetcher = CryptoSentimentFetcher()
        data = {"Data": {"General": {"Points": 100}, "Reddit": {}, "Twitter": {}}}
        mock_resp = self._make_response(data)

        with patch("sibyl.domains.crypto.data.sentiment_fetcher.httpx.Client") as mock_cls:
            mock_client = MagicMock()
            mock_client.get.return_value = mock_resp
            mock_client.__enter__ = MagicMock(return_value=mock_client)
            mock_client.__exit__ = MagicMock(return_value=False)
            mock_cls.return_value = mock_client

            result = fetcher.fetch("btc")

        assert not result.is_default
