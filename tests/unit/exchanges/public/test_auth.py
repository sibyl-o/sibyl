"""Tests for Public.com authentication."""

from __future__ import annotations

import pytest

pytest.importorskip("public_api_sdk", reason="public_api_sdk not installed")

from sibyl.exchanges.public.auth import PublicAuth


class TestFromEnv:
    """Test PublicAuth.from_env() factory."""

    def test_reads_correct_vars(self, monkeypatch):
        monkeypatch.setenv("PUBLIC_API_SECRET", "test-secret-key")
        monkeypatch.setenv("PUBLIC_ACCOUNT_ID", "ACCT123")

        auth = PublicAuth.from_env()

        assert auth.api_secret == "test-secret-key"
        assert auth.account_id == "ACCT123"
        assert auth.validity_minutes == 15

    def test_missing_secret_raises(self, monkeypatch):
        monkeypatch.delenv("PUBLIC_API_SECRET", raising=False)
        monkeypatch.setenv("PUBLIC_ACCOUNT_ID", "ACCT123")

        with pytest.raises(ValueError, match="PUBLIC_API_SECRET"):
            PublicAuth.from_env()

    def test_missing_account_raises(self, monkeypatch):
        monkeypatch.setenv("PUBLIC_API_SECRET", "test-secret-key")
        monkeypatch.delenv("PUBLIC_ACCOUNT_ID", raising=False)

        with pytest.raises(ValueError, match="PUBLIC_ACCOUNT_ID"):
            PublicAuth.from_env()

    def test_empty_secret_raises(self, monkeypatch):
        monkeypatch.setenv("PUBLIC_API_SECRET", "")
        monkeypatch.setenv("PUBLIC_ACCOUNT_ID", "ACCT123")

        with pytest.raises(ValueError, match="PUBLIC_API_SECRET"):
            PublicAuth.from_env()


class TestSdkConfig:
    """Test SDK config property methods."""

    def test_sdk_auth_config(self):
        auth = PublicAuth(api_secret="my-secret", account_id="ACCT1", validity_minutes=30)
        config = auth.sdk_auth_config

        assert config.api_secret_key == "my-secret"
        assert config.validity_minutes == 30

    def test_sdk_client_config(self):
        auth = PublicAuth(api_secret="s", account_id="ACCT42")
        config = auth.sdk_client_config

        assert config.default_account_number == "ACCT42"

    def test_frozen_dataclass(self):
        auth = PublicAuth(api_secret="s", account_id="a")
        with pytest.raises(AttributeError):
            auth.api_secret = "changed"
