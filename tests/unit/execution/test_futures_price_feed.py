"""Tests for FuturesPriceFeed — real-dollar futures pricing from the settle parquet."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pandas as pd
import pytest

from sibyl.execution.price_feed import FuturesPriceFeed, _futures_root
from sibyl.markets.base import Order, OrderStatus, Side
from sibyl.markets.paper_client import PaperMarketClient


class _FakeRegistry:
    """front_month(root) → contract_month, mirroring FuturesContractRegistry."""

    def __init__(self, months: dict[str, str]):
        self._months = months

    def front_month(self, root: str, as_of):
        if root not in self._months:
            raise KeyError(root)
        return SimpleNamespace(contract_month=self._months[root])


def _write_parquet(directory, root: str, settle_cents: int):
    pd.DataFrame({"adjusted_settle_cents": [settle_cents - 5, settle_cents]}).to_parquet(
        directory / f"{root}_continuous.parquet"
    )


@pytest.mark.parametrize(
    "cid,expected",
    [
        ("NGN26", "NG"),
        ("MESM26", "MES"),
        ("6EU26", "6E"),
        ("VXN26", "VX"),
        ("KXNFL-KC", None),  # Kalshi id → not futures → skipped
        ("AB", None),  # too short
    ],
)
def test_futures_root_extraction(cid, expected):
    assert _futures_root(cid) == expected


def _client():
    return PaperMarketClient(initial_balance_cents=100_000_000, ioc_mode=False)


def test_registers_rolled_front_month_at_real_settle(tmp_path):
    # Config pins the stale VXM26, but the strategy emits the rolled front-month VXN26.
    _write_parquet(tmp_path, "NG", 322)
    _write_parquet(tmp_path, "VX", 1640)
    client = _client()
    feed = FuturesPriceFeed(
        client,
        registry=_FakeRegistry({"NG": "N26", "VX": "N26"}),
        parquet_dir=str(tmp_path),
        half_spread_cents=0,
    )

    asyncio.run(feed.update(["NGN26", "VXM26"]))  # what the config contract_ids hold

    md_ng = asyncio.run(client.get_market_data("NGN26"))
    assert md_ng.last_price_cents == 322  # real settle, not 50¢
    md_vx = asyncio.run(client.get_market_data("VXN26"))
    assert md_vx.last_price_cents == 1640  # the ROLLED front-month is registered
    # The stale config contract (VXM26) is also priced via pass-2 (harmless).
    md_vxm = asyncio.run(client.get_market_data("VXM26"))
    assert md_vxm.last_price_cents == 1640


def test_binary_seed_is_reregistered_real_dollar_not_clamped(tmp_path):
    # The LiveTrader contract-refresh may register a futures contract at 50¢ binary
    # first; the feed must RE-register it real_dollar (not set_price, which would
    # clamp the real settle to 99¢ on the binary market).
    _write_parquet(tmp_path, "ES", 7549)
    client = _client()
    client.register_contract("ESM26", mid_price_cents=50)  # binary 50¢ seed
    assert not client.is_real_dollar("ESM26")
    feed = FuturesPriceFeed(
        client, registry=_FakeRegistry({"ES": "M26"}), parquet_dir=str(tmp_path)
    )
    asyncio.run(feed.update(["ESM26"]))
    md = asyncio.run(client.get_market_data("ESM26"))
    assert md.last_price_cents == 7549  # real_dollar, NOT clamped to 99
    assert client.is_real_dollar("ESM26")


def test_strategy_sell_on_rolled_contract_fills(tmp_path):
    # The exact frozen-VX scenario: the strategy sells VXN26, which used to be
    # "Contract VXN26 not registered". Now it's registered real_dollar and fills.
    _write_parquet(tmp_path, "VX", 1640)
    client = _client()
    feed = FuturesPriceFeed(
        client, registry=_FakeRegistry({"VX": "N26"}), parquet_dir=str(tmp_path)
    )
    asyncio.run(feed.update(["VXM26"]))

    order = Order(order_id="v1", contract_id="VXN26", side=Side.SELL, price_cents=1639, quantity=1)
    result = asyncio.run(client.place_order(order))
    assert result.status == OrderStatus.FILLED
    assert result.avg_fill_price_cents == 1640


def test_second_update_refreshes_price_without_reregistering(tmp_path):
    _write_parquet(tmp_path, "NG", 322)
    client = _client()
    feed = FuturesPriceFeed(
        client, registry=_FakeRegistry({"NG": "N26"}), parquet_dir=str(tmp_path)
    )
    asyncio.run(feed.update(["NGN26"]))
    assert "NGN26" in feed._registered

    # Price moves; a second cycle should update via set_price (no clamp to 99).
    _write_parquet(tmp_path, "NG", 401)
    asyncio.run(feed.update(["NGN26"]))
    assert asyncio.run(client.get_market_data("NGN26")).last_price_cents == 401


def test_missing_parquet_is_skipped(tmp_path):
    # No NG parquet → nothing registered, no error (fail-soft).
    client = _client()
    feed = FuturesPriceFeed(
        client, registry=_FakeRegistry({"NG": "N26"}), parquet_dir=str(tmp_path)
    )
    asyncio.run(feed.update(["NGN26"]))
    assert "NGN26" not in feed._registered


def test_non_futures_contract_ignored(tmp_path):
    _write_parquet(tmp_path, "NG", 322)
    client = _client()
    feed = FuturesPriceFeed(
        client, registry=_FakeRegistry({"NG": "N26"}), parquet_dir=str(tmp_path)
    )
    # A Kalshi id mixed in must not be priced off a futures parquet.
    asyncio.run(feed.update(["KXNFL-KC"]))
    assert feed._registered == set()
