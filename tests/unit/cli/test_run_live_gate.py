"""Tests for the LIVE-mode two-flag gate added 2026-04-19.

Pre-fix `sibyl run --no-paper --yes` was enough to route real orders
to Public.com / Alpaca / Kraken / IBKR. The audit flagged that as
CRITICAL — a stray --yes from CI or shell history could route real
orders. Now LIVE on a real-money exchange refuses unless --i-mean-it
is also passed.

Also enforces ADR-002: LIVE on kalshi/polymarket/deribit is refused
unless SIBYL_ALLOW_PREDMKT_LIVE=1.
"""

from __future__ import annotations

import os

import pytest
import typer

from sibyl.cli.trading import (
    _ADR002_FORBIDDEN_LIVE,
    _REAL_MONEY_EXCHANGES,
    _enforce_live_gate,
)


class TestRealMoneyExchangeSet:
    def test_includes_real_brokers(self):
        assert "alpaca" in _REAL_MONEY_EXCHANGES
        assert "public" in _REAL_MONEY_EXCHANGES
        assert "kraken" in _REAL_MONEY_EXCHANGES
        assert "ibkr" in _REAL_MONEY_EXCHANGES

    def test_excludes_prediction_markets(self):
        assert "kalshi" not in _REAL_MONEY_EXCHANGES
        assert "polymarket" not in _REAL_MONEY_EXCHANGES


class TestADR002Forbidden:
    def test_set_matches_adr002(self):
        assert _ADR002_FORBIDDEN_LIVE == frozenset({"kalshi", "polymarket", "deribit"})


class TestRealMoneyTwoFlagGate:
    """Real-money exchanges refuse --yes alone; require --i-mean-it."""

    @pytest.mark.parametrize("exchange", ["alpaca", "public", "kraken", "ibkr"])
    def test_yes_only_refuses(self, exchange: str):
        with pytest.raises(typer.Exit) as exc_info:
            _enforce_live_gate(exchange, yes=True, i_mean_it=False)
        assert exc_info.value.exit_code == 1

    @pytest.mark.parametrize("exchange", ["alpaca", "public", "kraken", "ibkr"])
    def test_yes_plus_i_mean_it_passes(self, exchange: str):
        # No exception → gate passed.
        _enforce_live_gate(exchange, yes=True, i_mean_it=True)


class TestADR002Gate:
    """Prediction-market exchanges refused regardless of flags without env override."""

    @pytest.mark.parametrize("exchange", ["kalshi", "polymarket", "deribit"])
    def test_predmkt_refused_without_env(self, exchange: str, monkeypatch):
        monkeypatch.delenv("SIBYL_ALLOW_PREDMKT_LIVE", raising=False)
        with pytest.raises(typer.Exit) as exc_info:
            _enforce_live_gate(exchange, yes=True, i_mean_it=True)
        assert exc_info.value.exit_code == 1

    @pytest.mark.parametrize("exchange", ["kalshi", "polymarket", "deribit"])
    def test_predmkt_passes_with_env_override(self, exchange: str, monkeypatch):
        monkeypatch.setenv("SIBYL_ALLOW_PREDMKT_LIVE", "1")
        # Must still pass two-flag gate; for predmkt the gate just falls
        # through to the legacy single-flag confirm path. With --yes set,
        # no prompt fires and the function returns None.
        _enforce_live_gate(exchange, yes=True, i_mean_it=True)

    def test_predmkt_env_value_not_1_still_refuses(self, monkeypatch):
        # Env must literally be "1", not "true" or other truthy.
        monkeypatch.setenv("SIBYL_ALLOW_PREDMKT_LIVE", "true")
        with pytest.raises(typer.Exit):
            _enforce_live_gate("kalshi", yes=True, i_mean_it=True)


class TestPaperExchangesNotGated:
    """Exchange names not in either set just fall through (legacy path)."""

    def test_unknown_exchange_with_yes_passes(self):
        # Unknown name → legacy path, --yes is enough.
        _enforce_live_gate("custom_paper_venue", yes=True, i_mean_it=False)
