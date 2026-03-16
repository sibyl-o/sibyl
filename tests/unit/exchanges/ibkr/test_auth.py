"""Tests for IBKR TWS connection configuration."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from sibyl.exchanges.ibkr.auth import (
    DEFAULT_HOST,
    LIVE_PORT,
    PAPER_PORT,
    IBKRAuth,
)


class TestIBKRAuth:
    """Test suite for IBKRAuth connection config."""

    def test_defaults(self):
        auth = IBKRAuth()
        assert auth.host == DEFAULT_HOST
        assert auth.port == PAPER_PORT
        assert auth.client_id == 1
        assert auth.paper is True

    def test_live_mode(self):
        auth = IBKRAuth(port=LIVE_PORT, paper=False)
        assert auth.port == LIVE_PORT
        assert auth.paper is False

    def test_is_gateway_paper(self):
        auth = IBKRAuth(port=PAPER_PORT)
        assert auth.is_gateway is True

    def test_is_gateway_live(self):
        auth = IBKRAuth(port=LIVE_PORT)
        assert auth.is_gateway is True

    def test_is_not_gateway_tws(self):
        auth = IBKRAuth(port=7497)
        assert auth.is_gateway is False

    def test_frozen(self):
        auth = IBKRAuth()
        with pytest.raises(AttributeError):
            auth.port = 9999  # type: ignore[misc]


class TestIBKRAuthFromEnv:
    """Test from_env() environment variable loading."""

    def test_defaults_from_env(self):
        with patch.dict(os.environ, {}, clear=False):
            # Remove any IBKR env vars
            env = {k: v for k, v in os.environ.items() if not k.startswith("IBKR_")}
            with patch.dict(os.environ, env, clear=True):
                auth = IBKRAuth.from_env()
                assert auth.host == DEFAULT_HOST
                assert auth.port == PAPER_PORT
                assert auth.paper is True
                assert auth.client_id == 1

    def test_custom_from_env(self):
        with patch.dict(
            os.environ,
            {
                "IBKR_HOST": "192.168.1.100",
                "IBKR_PORT": "4001",
                "IBKR_CLIENT_ID": "5",
                "IBKR_PAPER": "false",
            },
        ):
            auth = IBKRAuth.from_env()
            assert auth.host == "192.168.1.100"
            assert auth.port == 4001
            assert auth.client_id == 5
            assert auth.paper is False

    def test_paper_true_variants(self):
        for val in ("true", "1", "yes", "True", "YES"):
            with patch.dict(os.environ, {"IBKR_PAPER": val}):
                auth = IBKRAuth.from_env()
                assert auth.paper is True

    def test_paper_false(self):
        with patch.dict(os.environ, {"IBKR_PAPER": "false"}):
            auth = IBKRAuth.from_env()
            assert auth.paper is False
            # Default port changes to live
            assert auth.port == LIVE_PORT
