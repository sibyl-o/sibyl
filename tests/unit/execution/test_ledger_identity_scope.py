"""A settling book stamps its own identity only where the ledger reads it (#2357).

The settle path stamps ``LiveTrader._ledger_model_id`` on a LEDGER-domain event that lost
its identity, so the ledger can tell a genuine miss from a book that has none. A
non-ledger domain's event is left exactly as it was. (The record/recovery drift pin lives
beside the record harness, in ``test_alpha_ledger_crypto.py``.)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig
from sibyl.execution.trade_executor import TradeExecutor
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent
from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.kill_switch import KillSwitch
from sibyl.risk.risk_manager import RiskManager
from sibyl.trading.strategy import TradingStrategy


class _Ledger:
    """The recovery read only: never finds a row (the registry is gone, the row closed)."""

    def lookup_open_identity(self, contract_id: str, *, model_id: str) -> dict[str, Any] | None:
        return None


class _Recorder:
    def __init__(self) -> None:
        self.events: list[SettlementEvent] = []

    def on_settlement(self, event: SettlementEvent) -> None:
        self.events.append(event)


def _settle_one(cid: str, sig_data: dict[str, Any], tmp_path: Path, monkeypatch) -> SettlementEvent:
    monkeypatch.chdir(tmp_path)
    risk_manager = MagicMock(spec=RiskManager)
    risk_manager.kill_switch = MagicMock(spec=KillSwitch)
    tracker = PnLTracker(initial_equity_cents=100_000_000)
    tracker.record_fill(cid, Side.YES, 9, 36)
    trader = LiveTrader(
        config=LiveTraderConfig(
            mode="paper",
            contract_ids=[cid],
            poll_interval_seconds=0.01,
            tournament_model_id="t_model",
        ),
        client=type("PaperMarketClient", (), {})(),
        strategy=AsyncMock(spec=TradingStrategy),
        risk_manager=risk_manager,
        executor=AsyncMock(spec=TradeExecutor),
        pnl_tracker=tracker,
    )
    trader._alpha_ledger = _Ledger()
    recorder = _Recorder()
    bus = SettlementBus()
    bus.subscribe(recorder)  # type: ignore[arg-type]
    trader._settlement_bus = bus
    trader._contract_settler = lambda ids: [(cid, False)]
    if sig_data:
        trader._signal_registry[cid] = sig_data
    trader._settle_expired()
    assert len(recorder.events) == 1
    return recorder.events[0]


def test_a_ledger_domain_event_that_lost_its_identity_carries_the_books_own_id(
    tmp_path, monkeypatch
):
    event = _settle_one("KXHIGHDEN-26SEP23-B80.5", {}, tmp_path, monkeypatch)
    assert event.domain == "weather"
    assert event.model_id == "t_model" and event.model_version is None


def test_control_a_non_ledger_domain_event_is_not_stamped(tmp_path, monkeypatch):
    """Only the ledger reads a stamped id; every other domain's event is left as it was
    (model_id None when neither the registry nor the signal carried one)."""
    event = _settle_one(
        "KXPRESPARTY-28-R",
        {"domain": "politics", "side": "yes", "model_prob": 0.6, "price_cents": 9},
        tmp_path,
        monkeypatch,
    )
    assert event.domain == "politics"
    assert event.model_id is None
