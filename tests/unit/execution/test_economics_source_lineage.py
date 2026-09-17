"""Carry the admitted original-release source through both real consumer paths."""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

from sibyl.cli.factory import _make_economics_settler
from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.learning.pg_event_bus import _deserialize_settlement, _serialize_settlement
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent
from sibyl.markets.base import MarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitch
from sibyl.risk.risk_manager import RiskManager
from sibyl.trading.strategy import TradingStrategy


def _make_trader(*, contract_ids, settlement_bus):
    risk = MagicMock(spec=RiskManager)
    risk.kill_switch = MagicMock(spec=KillSwitch)
    pnl = MagicMock(spec=PnLTracker)
    trader = LiveTrader(
        config=LiveTraderConfig(mode="paper", contract_ids=contract_ids),
        client=AsyncMock(spec=MarketClient),
        strategy=AsyncMock(spec=TradingStrategy),
        risk_manager=risk,
        executor=AsyncMock(spec=TradeExecutor),
        pnl_tracker=pnl,
        settlement_bus=settlement_bus,
    )
    return trader, {"pnl_tracker": pnl}


class SettlementDb:
    """Capture the real ledger SQL boundary without a remote database."""

    def __init__(self):
        self.stored = []

    def execute_returning(self, query, params):
        # Capture bound fields for both direct and evidence-preserving writes.
        # PostgreSQL integration tests verify COALESCE/predicate semantics.
        assignments = query.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
        bound = re.findall(r"\b(\w+)=(?:%s|COALESCE\(%s)", assignments)
        self.stored.append(dict(zip(bound, params[: len(bound)], strict=True)))
        return (1,)


def _batch(tmp_path, monkeypatch):
    import httpx

    monkeypatch.setenv("SIBYL_ECONOMICS_RELEASE_ARCHIVE", str(tmp_path / "archive"))
    url = "https://www.bls.gov/news.release/archives/cpi_08122025.htm"
    source = """<pre>8:30 a.m. (ET) Tuesday, August 12, 2025
    CONSUMER PRICE INDEX - JULY 2025
    The Consumer Price Index for All Urban Consumers (CPI-U) increased 0.2 percent
    on a seasonally adjusted basis in July.</pre>"""

    def fetch(request_url, **kwargs):
        html = source if request_url == url else f'<a href="{url}">release</a>'
        return httpx.Response(200, text=html, request=httpx.Request("GET", request_url))

    monkeypatch.setattr(httpx, "get", fetch)
    cid = "KXCPI-25JUL-T0.1"
    return cid, _make_economics_settler()({cid})


def test_executed_settlement_keeps_archived_source_through_bus_and_ledger(tmp_path, monkeypatch):
    cid, batch = _batch(tmp_path, monkeypatch)
    bus = SettlementBus()
    received = []
    bus.subscribe(type("Collector", (), {"on_settlement": lambda self, e: received.append(e)})())
    trader, mocks = _make_trader(contract_ids=[cid], settlement_bus=bus)
    trader._contract_settler = lambda ids: batch
    trader._signal_registry[cid] = {
        "model_prob": 0.65,
        "side": "YES",
        "price_cents": 50,
        "domain": "economics",
        "metadata": {},
    }
    mocks["pnl_tracker"].open_position_ids = {cid}
    mocks["pnl_tracker"].settle_contract.return_value = 500
    trader._settle_expired()
    assert len(received) == 1
    event = received[0]
    proof = batch.provenance[cid]["realized_source"]
    assert event.realized_source == proof
    assert event.realized_value == 0.2
    assert _deserialize_settlement(_serialize_settlement(event)).realized_source == proof

    db = SettlementDb()
    ledger = AlphaEventLedger(db=db)
    event = replace(
        event, prediction_id="already-recorded-prediction", model_id="econ", model_version=1
    )
    ledger.mark_settled(event)
    assert len(db.stored) == 1
    assert json.loads(db.stored[0]["realized_source"]) == proof


def test_forecast_settlement_keeps_source_for_every_model_identity(tmp_path, monkeypatch):
    cid, batch = _batch(tmp_path, monkeypatch)
    proof = batch.provenance[cid]["realized_source"]
    bus = SettlementBus()
    received = []
    bus.subscribe_measurement(
        type("Collector", (), {"on_settlement": lambda self, e: received.append(e)})()
    )
    trader, mocks = _make_trader(contract_ids=[cid], settlement_bus=bus)
    trader._process_ledger_domain = lambda: "economics"
    mocks["pnl_tracker"].open_position_ids = set()
    trader._contract_settler = lambda ids: batch
    rows = [
        dict(
            contract_id=cid,
            prediction_id=f"p{v}",
            model_id="econ",
            model_version=v,
            predicted_prob=0.65,
        )
        for v in (1, 2)
    ]

    class ForecastDb(SettlementDb):
        def fetch_all_dicts(self, query, params):
            return rows

    db = ForecastDb()
    trader._alpha_ledger = AlphaEventLedger(db=db)
    trader._settle_signal_forecasts()
    assert len(db.stored) == 2
    assert all(json.loads(row["realized_source"]) == proof for row in db.stored)
    assert {event.model_version for event in received} == {1, 2}
    assert all(event.realized_source == proof for event in received)


def test_pending_file_replay_preserves_source_reference(tmp_path, monkeypatch):
    cid, batch = _batch(tmp_path, monkeypatch)
    proof = batch.provenance[cid]["realized_source"]
    event = SettlementEvent(
        cid,
        0.65,
        True,
        0,
        "yes",
        "economics",
        datetime.now(UTC),
        realized_value=0.2,
        realized_source=proof,
    )
    path = tmp_path / "pending.jsonl"
    bus = SettlementBus(persistence_path=path)

    def fail(self, event):
        raise OSError("consumer unavailable")

    bus.subscribe(type("Unavailable", (), {"on_settlement": fail})())
    bus.publish(event)
    replay = SettlementBus(persistence_path=path).replay_events()
    assert replay[0].realized_source == proof
