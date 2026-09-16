"""Measurement identity must not activate the optional validator outcome bridge."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.learning.settlement_bus import SettlementBus

from .test_alpha_ledger_crypto import _FakeLedgerDb, _sig
from .test_live_trader import _make_market_data, _make_orderbook, _make_trader


def _setup(monkeypatch, tmp_path, *, enabled=False, factory_identity=True):
    monkeypatch.chdir(tmp_path)
    signal = _sig("KXFEDDECISION-26SEP-H0", domain="economics")
    trader, mocks = _make_trader(contract_ids=[signal.contract_id], signals=[signal])
    trader._cycle_signals = []
    trader._config.tournament_model_id = "crypto_primary" if enabled else ""
    trader._config.production_model_id = "econ_pinned"
    if factory_identity:
        trader._config.domain_model_identities = {
            "economics": ("econ_pinned", 3, "models/econ_pinned")
        }
    else:
        trader._alpha_model_cache = {"econ_pinned": (3, "models/econ_pinned")}
    db = _FakeLedgerDb()
    trader._alpha_ledger = AlphaEventLedger(db=db)
    events = []
    trader._settlement_bus = SettlementBus()
    trader._settlement_bus.subscribe(SimpleNamespace(on_settlement=events.append))
    trader._contract_settler = lambda ids: [(signal.contract_id, True)]
    mocks["pnl_tracker"].open_position_ids = {signal.contract_id}
    mocks["pnl_tracker"].settle_contract.return_value = 100
    mocks["pnl_tracker"]._positions = {}
    for name in (
        "_write_validator_outcome_row",
        "_append_settlement_record",
        "_save_full_checkpoint",
        "_save_settled_ids",
        "_shadow_ledger_settlement",
    ):
        monkeypatch.setattr(trader, name, Mock())
    return trader, mocks, signal, db, events


async def _decide(trader, signal, route):
    if route == "cycle":
        await trader._process_cycle_signals([signal], positions=[])
    else:
        await trader._handle_market_data(
            signal.contract_id,
            _make_market_data(signal.contract_id),
            _make_orderbook(signal.contract_id),
            positions=[],
        )


def _assert_measurement_identity(trader, db, events):
    assert len(db.rows) == 1
    assert len(events) == 1
    assert {
        db.rows[0]["model_id"],
        events[0].model_id,
        trader._append_settlement_record.call_args.args[0]["model_id"],
    } == {"econ_pinned"}


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["cycle", "tick"])
@pytest.mark.parametrize("factory_identity", [True, False])
async def test_no_tournament_keeps_measurement_without_enabling_validator(
    monkeypatch, tmp_path, route, factory_identity
):
    trader, mocks, signal, db, events = _setup(
        monkeypatch, tmp_path, factory_identity=factory_identity
    )
    await _decide(trader, signal, route)
    mocks["executor"].submit_signal.assert_awaited_once()
    trader._settle_expired()

    _assert_measurement_identity(trader, db, events)
    trader._write_validator_outcome_row.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("route", ["cycle", "tick"])
async def test_enabled_primary_book_attributes_all_four_sinks_to_signal_domain(
    monkeypatch, tmp_path, route
):
    trader, mocks, signal, db, events = _setup(monkeypatch, tmp_path, enabled=True)
    await _decide(trader, signal, route)
    mocks["executor"].submit_signal.assert_awaited_once()
    trader._settle_expired()

    _assert_measurement_identity(trader, db, events)
    trader._write_validator_outcome_row.assert_called_once()
    assert trader._write_validator_outcome_row.call_args.kwargs["model_id"] == "econ_pinned"


@pytest.mark.parametrize("old_model_id", ["", "previously_eligible"])
@pytest.mark.parametrize("remint", [True, False])
def test_restored_record_preserves_legacy_eligibility(monkeypatch, tmp_path, old_model_id, remint):
    trader, _mocks, signal, _db, _events = _setup(monkeypatch, tmp_path)
    trader._signal_registry[signal.contract_id] = {
        "model_id": old_model_id,
        "domain": signal.domain,
        "model_prob": signal.model_prob,
        "side": signal.side.value,
        "price_cents": signal.price_cents,
        "quantity": signal.quantity,
        "metadata": {},
    }
    if remint:
        assert trader._record_alpha_prediction(signal) is not None
    # Supplying a recovered version prevents an unrelated crash-identity lookup.
    trader._signal_registry[signal.contract_id]["metadata"]["model_version"] = 3
    trader._settle_expired()

    assert trader._write_validator_outcome_row.call_count == int(bool(old_model_id))
    if old_model_id:
        expected = "econ_pinned" if remint else old_model_id
        assert trader._write_validator_outcome_row.call_args.kwargs["model_id"] == expected
