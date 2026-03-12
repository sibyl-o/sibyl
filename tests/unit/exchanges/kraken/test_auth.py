"""Tests for Kraken HMAC-SHA512 authentication."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from unittest.mock import patch

import pytest

from sibyl.exchanges.kraken.auth import KrakenAuth


class TestKrakenAuth:
    """Test suite for KrakenAuth signing and env loading."""

    @pytest.fixture()
    def auth(self) -> KrakenAuth:
        # A known base64-encoded secret for deterministic tests
        secret = base64.b64encode(b"test-secret-key-32bytes!12345678").decode()
        return KrakenAuth(api_key="test-key-123", api_secret=secret)

    def test_sign_produces_required_headers(self, auth: KrakenAuth):
        headers = auth.sign("/0/private/Balance", nonce=1234567890, post_data="nonce=1234567890")
        assert "API-Key" in headers
        assert "API-Sign" in headers
        assert headers["API-Key"] == "test-key-123"

    def test_sign_is_deterministic(self, auth: KrakenAuth):
        h1 = auth.sign("/0/private/Balance", nonce=100, post_data="nonce=100")
        h2 = auth.sign("/0/private/Balance", nonce=100, post_data="nonce=100")
        assert h1["API-Sign"] == h2["API-Sign"]

    def test_sign_changes_with_nonce(self, auth: KrakenAuth):
        h1 = auth.sign("/0/private/Balance", nonce=100, post_data="nonce=100")
        h2 = auth.sign("/0/private/Balance", nonce=200, post_data="nonce=200")
        assert h1["API-Sign"] != h2["API-Sign"]

    def test_sign_changes_with_path(self, auth: KrakenAuth):
        h1 = auth.sign("/0/private/Balance", nonce=100, post_data="nonce=100")
        h2 = auth.sign("/0/private/AddOrder", nonce=100, post_data="nonce=100")
        assert h1["API-Sign"] != h2["API-Sign"]

    def test_sign_changes_with_body(self, auth: KrakenAuth):
        h1 = auth.sign("/0/private/AddOrder", nonce=100, post_data="nonce=100&pair=XXBTZUSD")
        h2 = auth.sign("/0/private/AddOrder", nonce=100, post_data="nonce=100&pair=XETHZUSD")
        assert h1["API-Sign"] != h2["API-Sign"]

    def test_sign_matches_expected_algorithm(self, auth: KrakenAuth):
        """Verify the HMAC-SHA512 algorithm manually."""
        nonce = 9999
        post_data = "nonce=9999"
        url_path = "/0/private/Balance"

        headers = auth.sign(url_path, nonce, post_data)

        # Manual computation
        sha256_hash = hashlib.sha256((str(nonce) + post_data).encode()).digest()
        secret_bytes = base64.b64decode(auth.api_secret)
        expected_hmac = hmac.new(
            secret_bytes,
            url_path.encode() + sha256_hash,
            hashlib.sha512,
        ).digest()
        expected_sig = base64.b64encode(expected_hmac).decode()

        assert headers["API-Sign"] == expected_sig

    def test_signature_is_valid_base64(self, auth: KrakenAuth):
        headers = auth.sign("/0/private/Balance", nonce=100, post_data="nonce=100")
        decoded = base64.b64decode(headers["API-Sign"])
        assert len(decoded) == 64  # SHA-512 produces 64 bytes


class TestKrakenAuthFromEnv:
    """Test from_env() environment variable loading."""

    def test_from_env_success(self):
        secret = base64.b64encode(b"mysecret").decode()
        with patch.dict(
            os.environ,
            {
                "KRAKEN_API_KEY": "key-abc",
                "KRAKEN_API_SECRET": secret,
            },
        ):
            auth = KrakenAuth.from_env()
            assert auth.api_key == "key-abc"
            assert auth.api_secret == secret

    def test_from_env_missing_key(self):
        with patch.dict(os.environ, {"KRAKEN_API_SECRET": "sec"}, clear=False):
            env = os.environ.copy()
            env.pop("KRAKEN_API_KEY", None)
            with patch.dict(os.environ, env, clear=True):
                with pytest.raises(ValueError, match="KRAKEN_API_KEY"):
                    KrakenAuth.from_env()

    def test_from_env_missing_secret(self):
        with patch.dict(os.environ, {"KRAKEN_API_KEY": "key"}, clear=False):
            env = os.environ.copy()
            env.pop("KRAKEN_API_SECRET", None)
            with patch.dict(os.environ, env, clear=True):
                with pytest.raises(ValueError, match="KRAKEN_API_SECRET"):
                    KrakenAuth.from_env()

    def test_generate_nonce_is_increasing(self):
        n1 = KrakenAuth.generate_nonce()
        n2 = KrakenAuth.generate_nonce()
        assert n2 >= n1
        assert n1 > 0
