"""Tests for Polymarket HMAC-SHA256 authentication."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from unittest.mock import patch

import pytest

from sibyl.exchanges.polymarket.auth import PolymarketAuth


# A deterministic test secret (base64url-encoded)
TEST_SECRET_RAW = b"test-secret-key-for-hmac-signing"
TEST_SECRET_B64 = base64.urlsafe_b64encode(TEST_SECRET_RAW).decode()


@pytest.fixture
def auth() -> PolymarketAuth:
    return PolymarketAuth(
        api_key="test-api-key-uuid",
        api_secret=TEST_SECRET_B64,
        passphrase="test-passphrase",
        address="0x1234567890abcdef1234567890abcdef12345678",
    )


class TestPolymarketAuth:
    """Test PolymarketAuth header generation."""

    def test_sign_returns_five_headers(self, auth: PolymarketAuth) -> None:
        headers = auth.sign("GET", "/book", timestamp=1700000000)
        assert len(headers) == 5
        assert "POLY_ADDRESS" in headers
        assert "POLY_SIGNATURE" in headers
        assert "POLY_TIMESTAMP" in headers
        assert "POLY_API_KEY" in headers
        assert "POLY_PASSPHRASE" in headers

    def test_sign_timestamp_in_headers(self, auth: PolymarketAuth) -> None:
        headers = auth.sign("GET", "/book", timestamp=1700000000)
        assert headers["POLY_TIMESTAMP"] == "1700000000"

    def test_sign_api_key_in_headers(self, auth: PolymarketAuth) -> None:
        headers = auth.sign("GET", "/book", timestamp=1700000000)
        assert headers["POLY_API_KEY"] == "test-api-key-uuid"

    def test_sign_passphrase_in_headers(self, auth: PolymarketAuth) -> None:
        headers = auth.sign("GET", "/book", timestamp=1700000000)
        assert headers["POLY_PASSPHRASE"] == "test-passphrase"

    def test_sign_address_in_headers(self, auth: PolymarketAuth) -> None:
        headers = auth.sign("GET", "/book", timestamp=1700000000)
        assert headers["POLY_ADDRESS"] == "0x1234567890abcdef1234567890abcdef12345678"

    def test_sign_get_without_body(self, auth: PolymarketAuth) -> None:
        """GET request signature: message = timestamp + GET + path."""
        ts = 1700000000
        headers = auth.sign("GET", "/book", timestamp=ts)

        # Manually compute expected signature
        message = f"{ts}GET/book"
        expected = hmac.new(
            TEST_SECRET_RAW, message.encode("utf-8"), hashlib.sha256
        )
        expected_sig = base64.urlsafe_b64encode(expected.digest()).decode("utf-8")

        assert headers["POLY_SIGNATURE"] == expected_sig

    def test_sign_post_with_body(self, auth: PolymarketAuth) -> None:
        """POST request with body: message = timestamp + POST + path + body."""
        ts = 1700000000
        body = '{"order": {"tokenId": "abc123"}}'
        headers = auth.sign("POST", "/order", body=body, timestamp=ts)

        message = f"{ts}POST/order{body}"
        expected = hmac.new(
            TEST_SECRET_RAW, message.encode("utf-8"), hashlib.sha256
        )
        expected_sig = base64.urlsafe_b64encode(expected.digest()).decode("utf-8")

        assert headers["POLY_SIGNATURE"] == expected_sig

    def test_sign_body_single_quotes_replaced(self, auth: PolymarketAuth) -> None:
        """Body with single quotes converted to double quotes for signing."""
        ts = 1700000000
        body = "{'key': 'value'}"
        headers = auth.sign("POST", "/order", body=body, timestamp=ts)

        # The replacement should happen in the message
        message = f'{ts}POST/order{{"key": "value"}}'
        expected = hmac.new(
            TEST_SECRET_RAW, message.encode("utf-8"), hashlib.sha256
        )
        expected_sig = base64.urlsafe_b64encode(expected.digest()).decode("utf-8")

        assert headers["POLY_SIGNATURE"] == expected_sig

    def test_sign_method_uppercased(self, auth: PolymarketAuth) -> None:
        """Method is uppercased before signing."""
        h1 = auth.sign("get", "/book", timestamp=1700000000)
        h2 = auth.sign("GET", "/book", timestamp=1700000000)
        assert h1["POLY_SIGNATURE"] == h2["POLY_SIGNATURE"]

    def test_sign_auto_timestamp(self, auth: PolymarketAuth) -> None:
        """When no timestamp given, one is auto-generated."""
        headers = auth.sign("GET", "/book")
        ts = int(headers["POLY_TIMESTAMP"])
        assert ts > 1700000000  # Some reasonable time after 2023

    def test_different_paths_produce_different_signatures(self, auth: PolymarketAuth) -> None:
        ts = 1700000000
        h1 = auth.sign("GET", "/book", timestamp=ts)
        h2 = auth.sign("GET", "/order", timestamp=ts)
        assert h1["POLY_SIGNATURE"] != h2["POLY_SIGNATURE"]


class TestPolymarketAuthFromEnv:
    """Test environment variable loading."""

    def test_from_env_success(self) -> None:
        env = {
            "POLYMARKET_API_KEY": "key-123",
            "POLYMARKET_API_SECRET": TEST_SECRET_B64,
            "POLYMARKET_PASSPHRASE": "pass-456",
            "POLYMARKET_ADDRESS": "0xabc",
        }
        with patch.dict(os.environ, env, clear=False):
            auth = PolymarketAuth.from_env()
            assert auth.api_key == "key-123"
            assert auth.api_secret == TEST_SECRET_B64
            assert auth.passphrase == "pass-456"
            assert auth.address == "0xabc"

    def test_from_env_missing_api_key(self) -> None:
        env = {
            "POLYMARKET_API_SECRET": TEST_SECRET_B64,
            "POLYMARKET_PASSPHRASE": "pass",
            "POLYMARKET_ADDRESS": "0xabc",
        }
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(ValueError, match="POLYMARKET_API_KEY"):
                PolymarketAuth.from_env()

    def test_from_env_missing_secret(self) -> None:
        env = {
            "POLYMARKET_API_KEY": "key",
            "POLYMARKET_PASSPHRASE": "pass",
            "POLYMARKET_ADDRESS": "0xabc",
        }
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(ValueError, match="POLYMARKET_API_SECRET"):
                PolymarketAuth.from_env()

    def test_from_env_missing_passphrase(self) -> None:
        env = {
            "POLYMARKET_API_KEY": "key",
            "POLYMARKET_API_SECRET": TEST_SECRET_B64,
            "POLYMARKET_ADDRESS": "0xabc",
        }
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(ValueError, match="POLYMARKET_PASSPHRASE"):
                PolymarketAuth.from_env()

    def test_from_env_missing_address(self) -> None:
        env = {
            "POLYMARKET_API_KEY": "key",
            "POLYMARKET_API_SECRET": TEST_SECRET_B64,
            "POLYMARKET_PASSPHRASE": "pass",
        }
        with patch.dict(os.environ, env, clear=True):
            with pytest.raises(ValueError, match="POLYMARKET_ADDRESS"):
                PolymarketAuth.from_env()
