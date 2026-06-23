"""Verify that create_market_client wires the venue cost model into PaperMarketClient."""

from __future__ import annotations

from sibyl.cli.factory import create_market_client
from sibyl.config.schema import DomainConfig, RiskConfig, SibylConfig, TraderConfig
from sibyl.execution.trade_executor import KALSHI_COSTS
from sibyl.markets.paper_client import PaperMarketClient


def _cfg() -> SibylConfig:
    return SibylConfig(
        risk=RiskConfig(bankroll_cents=50_000),
        domains={"nfl": DomainConfig(enabled=True, model_dir="/tmp/test_models")},
        trader=TraderConfig(mode="paper", paper_spread_cents=6),
    )


def test_paper_kalshi_client_gets_kalshi_fee_model():
    cfg = _cfg()
    client = create_market_client(cfg, exchange="kalshi", paper=True)
    assert isinstance(client, PaperMarketClient)
    assert client._fee_model is KALSHI_COSTS
