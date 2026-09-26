"""The settle path's ledger identity: the merge, the stamp and recovery's fail-soft (#2357).

Driven through the REAL ``LiveTrader._settle_expired`` on a real ``PnLTracker`` and
``SettlementBus``; only the ledger's recovery read is stood in for, and it records the scope
it was asked for.

- ``_settle_expired`` merges a recovered identity under the registry's own metadata
  (in-memory wins), live_trader.py ~4866-4868.
- It stamps ``LiveTrader._ledger_model_id`` on a LEDGER-domain event that has no model_id
  after that, so the ledger can tell a genuine miss from a book that has none. An event
  that already names a model is never overwritten, and a non-ledger domain is untouched.
(The record/recovery drift pin lives beside the record harness, in
``test_alpha_ledger_crypto.py``.)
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

WEATHER = "KXHIGHDEN-26SEP23-B80.5"


class _Ledger:
    """The recovery read only: answers with ``recovered`` and records each scope asked."""

    def __init__(self, recovered: dict[str, Any] | None = None, raises: Exception | None = None):
        self.recovered = recovered
        self.raises = raises
        self.asked: list[str] = []

    def lookup_open_identity(self, contract_id: str, *, model_id: str) -> dict[str, Any] | None:
        self.asked.append(model_id)
        if self.raises is not None:
            raise self.raises
        return self.recovered


class _Recorder:
    def __init__(self) -> None:
        self.events: list[SettlementEvent] = []

    def on_settlement(self, event: SettlementEvent) -> None:
        self.events.append(event)


def _settle_one(
    cid: str,
    sig_data: dict[str, Any],
    tmp_path: Path,
    monkeypatch,
    *,
    tournament: str = "t_model",
    production: str = "",
    ledger: _Ledger | None = None,
) -> tuple[SettlementEvent, _Ledger]:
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
            tournament_model_id=tournament,
            production_model_id=production,
        ),
        client=type("PaperMarketClient", (), {})(),
        strategy=AsyncMock(spec=TradingStrategy),
        risk_manager=risk_manager,
        executor=AsyncMock(spec=TradeExecutor),
        pnl_tracker=tracker,
    )
    ledger = ledger or _Ledger()
    trader._alpha_ledger = ledger
    recorder = _Recorder()
    bus = SettlementBus()
    bus.subscribe(recorder)  # type: ignore[arg-type]
    trader._settlement_bus = bus
    trader._contract_settler = lambda ids: [(cid, False)]
    if sig_data:
        trader._signal_registry[cid] = sig_data
    trader._settle_expired()
    assert len(recorder.events) == 1
    return recorder.events[0], ledger


# ── the stamp ──────────────────────────────────────────────────────────────────


def test_a_ledger_domain_event_that_lost_its_identity_carries_the_books_own_id(
    tmp_path, monkeypatch
):
    event, ledger = _settle_one(WEATHER, {}, tmp_path, monkeypatch)
    assert event.domain == "weather"
    assert event.model_id == "t_model" and event.model_version is None
    assert ledger.asked == ["t_model"]


def test_a_production_only_book_is_stamped_with_its_production_id(tmp_path, monkeypatch):
    """The stamp is `_ledger_model_id()`, not the tournament id alone."""
    event, ledger = _settle_one(
        WEATHER, {}, tmp_path, monkeypatch, tournament="", production="p_model"
    )
    assert event.model_id == "p_model"
    assert ledger.asked == ["p_model"]


def test_a_non_weather_ledger_domain_is_stamped_too(tmp_path, monkeypatch):
    """The gate is exactly `_LEDGER_DOMAINS`, not weather alone."""
    event, _ledger = _settle_one("KXNFLGAME-26SEP21PHIDAL-PHI", {}, tmp_path, monkeypatch)
    assert event.domain == "nfl"
    assert event.model_id == "t_model"


def test_an_event_that_already_names_a_model_is_never_overwritten(tmp_path, monkeypatch):
    """A restored registry entry whose metadata names model "old", in a book now configured
    "new": the event keeps "old" (the model that predicted it), the stamp does not apply."""
    sig_data = {
        "domain": "weather",
        "side": "yes",
        "model_prob": 0.6,
        "metadata": {"model_id": "old"},
    }
    event, _ledger = _settle_one(WEATHER, sig_data, tmp_path, monkeypatch, tournament="new")
    assert event.model_id == "old"


def test_the_registrys_own_model_id_beats_the_stamp(tmp_path, monkeypatch):
    """`sig_data["model_id"]` (set at registration from the tournament id) wins over it."""
    sig_data = {"domain": "weather", "side": "yes", "model_prob": 0.6, "model_id": "sig_model"}
    event, _ledger = _settle_one(WEATHER, sig_data, tmp_path, monkeypatch, tournament="t_model")
    assert event.model_id == "sig_model"


def test_the_metadatas_model_id_beats_the_registry_entrys_top_level_one(tmp_path, monkeypatch):
    """#2357 T8, BOTH present: the entry's metadata `model_id` wins over its top-level one.

    The metadata's is what `mint_signal_provenance` stamped at RECORD time, i.e. the ledger
    row's own identity; the top-level one is the tournament id copied in for the rec
    publisher. And `model_version` comes ONLY from the metadata, so the natural key's
    (model_id, model_version) pair must come from that one source, or an event could carry
    one model's id with another model's version."""
    sig_data = {
        "domain": "weather",
        "side": "yes",
        "model_prob": 0.6,
        "model_id": "sig_model",
        "metadata": {"model_id": "meta_model", "model_version": 3, "prediction_id": "p-1"},
    }
    event, ledger = _settle_one(WEATHER, sig_data, tmp_path, monkeypatch, tournament="t_model")
    assert (event.model_id, event.model_version, event.prediction_id) == ("meta_model", 3, "p-1")
    assert ledger.asked == []  # a version in memory: nothing to recover


def test_control_a_non_ledger_domain_event_is_not_stamped(tmp_path, monkeypatch):
    """Only the ledger reads a stamped id; every other domain's event is left as it was
    (model_id None when neither the registry nor the signal carried one)."""
    event, _ledger = _settle_one(
        "KXPRESPARTY-28-R",
        {"domain": "politics", "side": "yes", "model_prob": 0.6, "price_cents": 9},
        tmp_path,
        monkeypatch,
    )
    assert event.domain == "politics"
    assert event.model_id is None


# ── the merge (the real code path, not a copy) ───────────────────────────────────


def test_the_real_merge_puts_the_registrys_metadata_over_the_recovered_identity(
    tmp_path, monkeypatch
):
    """The registry entry survived but lacks a model_version, so recovery runs; the merge
    takes the recovered identity and lays the registry's non-None metadata over it."""
    ledger = _Ledger(
        recovered={
            "prediction_id": "p-recovered",
            "model_id": "t_model",
            "model_version": 4,
            "regime_id": "1",
        }
    )
    sig_data = {
        "domain": "weather",
        "side": "yes",
        "model_prob": 0.6,
        "metadata": {"model_id": "meta_model", "regime_id": "9", "prediction_id": None},
    }
    event, _ = _settle_one(WEATHER, sig_data, tmp_path, monkeypatch, ledger=ledger)
    assert ledger.asked == ["t_model"]
    assert event.prediction_id == "p-recovered"  # the metadata's None does not erase it
    assert event.model_version == 4  # recovered: the metadata had none
    assert event.model_id == "meta_model"  # the in-memory metadata wins
    assert event.regime_id == "9"


# ── recovery is fail-soft ────────────────────────────────────────────────────────


def test_recovery_is_fail_soft_on_any_ledger_error(tmp_path, monkeypatch):
    """A ValueError, not a RuntimeError: the settle still publishes, with the book's
    stamped id and no recovered identity."""
    ledger = _Ledger(raises=ValueError("ledger exploded"))
    event, _ = _settle_one(WEATHER, {}, tmp_path, monkeypatch, ledger=ledger)
    assert ledger.asked == ["t_model"]
    assert event.prediction_id is None
    assert event.model_id == "t_model"
