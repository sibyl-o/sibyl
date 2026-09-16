"""Weather targets survive durable prediction/settlement serialization unchanged."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

from sibyl.domains.weather.contract_geometry import WeatherTarget
from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.learning.pg_event_bus import _deserialize_settlement, _serialize_settlement
from sibyl.learning.settlement_bus import SettlementEvent
from sibyl.markets.base import Side
from sibyl.trading.signal import Signal


def target():
    fixture = Path(__file__).parents[2] / "fixtures/weather/kalshi_chicago_20260616.json"
    market = next(
        m for m in json.loads(fixture.read_text())["markets"] if m["ticker"].endswith("B75.5")
    )
    return WeatherTarget.from_market(market).to_dict()


def test_target_and_scalar_proof_roundtrip_across_pg_wire():
    snapshot = target()
    proof = {
        "kind": "kalshi_final_expiration_value",
        "target_id": snapshot["target_id"],
        "station": "KMDW",
        "product": "nws_daily_climate",
    }
    event = SettlementEvent(
        contract_id=snapshot["contract_id"],
        predicted_prob=0.1,
        outcome=False,
        realized_pnl_cents=0,
        side="yes",
        domain="weather",
        settled_at=datetime.now(UTC),
        weather_target=snapshot,
        realized_source=proof,
    )
    restored = _deserialize_settlement(json.loads(json.dumps(_serialize_settlement(event))))
    assert restored.weather_target == snapshot
    assert restored.realized_source == proof
    old = _deserialize_settlement(
        {
            k: v
            for k, v in _serialize_settlement(event).items()
            if k not in {"weather_target", "realized_source"}
        }
    )
    assert old.weather_target is old.realized_source is None


def test_prediction_insert_stores_snapshot_not_ticker_inference():
    snapshot = target()
    db = MagicMock()
    signal = Signal(
        contract_id=snapshot["contract_id"],
        side=Side.YES,
        quantity=0,
        price_cents=40,
        edge_cents=0,
        model_prob=0.1,
        confidence=0.7,
        strategy="weather",
        domain="weather",
        metadata={"model_id": "weather_v1", "model_version": 1, "weather_target": snapshot},
    )
    ledger = AlphaEventLedger(db=db)
    assert ledger.record_prediction(signal) is not None
    sql, args = db.execute.call_args.args
    assert "weather_target" in sql
    stored = dict(zip(ledger._INSERT_COLUMNS, args, strict=True))
    assert json.loads(stored["weather_target"]) == snapshot


def test_forecast_settlement_stores_separate_proof_without_overwriting_target():
    db = MagicMock()
    db.execute_returning.return_value = (1,)
    ledger = AlphaEventLedger(db=db)
    proof = {"kind": "kalshi_final_expiration_value", "target_id": target()["target_id"]}
    assert (
        ledger.mark_settled_forecasts(
            contract_id=target()["contract_id"],
            model_id="weather_v1",
            model_version=1,
            outcome=False,
            realized_value=77,
            settled_at=datetime.now(UTC),
            realized_source=proof,
        )
        == 1
    )
    sql, args = db.execute_returning.call_args.args
    assert "realized_source=" in sql
    assert "weather_target=" not in sql
    assert any(isinstance(a, str) and a.startswith("{") and json.loads(a) == proof for a in args)
