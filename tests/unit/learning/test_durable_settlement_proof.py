"""Supplied settlement evidence survives delivery and gates completion receipts."""

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.learning.durable_settlement import DurableSettlementBus, ForecastSettlementDelivery
from sibyl.learning.pg_event_bus import _deserialize_settlement, _serialize_settlement
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent

TARGET = {"station_id": "KNYC", "metric": "daily_high", "date": "2026-09-16"}
SOURCE = {"provider": "nws", "station_id": "KNYC", "final": True}


def proof_event():
    return SettlementEvent(
        "KXHIGHNY-26SEP16-T80",
        0.7,
        True,
        0,
        "yes",
        "weather",
        datetime(2026, 9, 17, tzinfo=UTC),
        prediction_id="wx-p1",
        model_id="wx",
        model_version=1,
        realized_value=85.0,
        weather_target=TARGET,
        realized_source=SOURCE,
    )


class Sink:
    def __init__(self):
        self.events = []

    def on_settlement(self, event):
        self.events.append(event)


def bus_at(path):
    return DurableSettlementBus(path, scope="proof/weather", domains=["weather"])


@pytest.mark.parametrize("channel", ["settlement", "measurement"])
def test_proof_survives_admission_restart_and_pg_json_roundtrips(tmp_path, channel):
    event = proof_event()
    assert _deserialize_settlement(_serialize_settlement(event)) == event
    assert SettlementBus._deserialize_event(DurableSettlementBus._payload(event)) == event
    bus = bus_at(tmp_path / "proof.sqlite")
    bus.admit(event, channel, targets=["proof/v1"])
    bus.stop()
    recovered = bus_at(tmp_path / "proof.sqlite")
    sink = Sink()
    subscribe = recovered.subscribe if channel == "settlement" else recovered.subscribe_measurement
    subscribe(sink, subscriber_id="proof/v1")
    try:
        recovered.replay_pending()
        assert sink.events == [event]
        assert recovered.stats()["durable_pending"] == 0
    finally:
        recovered.stop()


@pytest.mark.parametrize("field", ["weather_target", "realized_source"])
@pytest.mark.parametrize("replacement", [None, {}, {"conflict": True}])
def test_duplicate_proof_conflict_retains_original(tmp_path, field, replacement):
    bus = bus_at(tmp_path / "proof.sqlite")
    event = proof_event()
    try:
        receipt = bus.admit(event, "measurement", targets=["proof/v1"])
        with pytest.raises(ValueError, match="conflict"):
            bus.admit(replace(event, **{field: replacement}), "measurement", targets=["proof/v1"])
        import json

        stored = json.loads(
            bus._sql.execute(
                "SELECT payload FROM events WHERE event_key=?", (receipt.event_key,)
            ).fetchone()[0]
        )
        assert stored[field] == getattr(event, field)
    finally:
        bus.stop()


@pytest.mark.parametrize("channel", ["settlement", "measurement"])
@pytest.mark.parametrize("missing", ["realized_source", "weather_target", "realized_value", None])
@pytest.mark.parametrize("already_seen", [False, True])
def test_receipt_requires_all_supplied_evidence_after_restart(
    tmp_path, channel, missing, already_seen
):
    event = proof_event()
    row = {
        "prediction_id": event.prediction_id,
        "settled_at": event.settled_at,
        "outcome": True,
        "realized_value": 85.0,
        "weather_target": TARGET,
        "realized_source": SOURCE,
    }
    if missing:
        row[missing] = None
    db = Mock()
    db.fetch_all_dicts.return_value = [row]
    db.execute_returning.return_value = None if channel == "settlement" else (0,)
    ledger = AlphaEventLedger(db=db)
    if already_seen:
        ledger._seen.add(ledger._settlement_key(event))
    path = tmp_path / "proof.sqlite"
    bus = bus_at(path)
    bus.admit(event, channel, targets=["ledger/v1", "scorer/v1"])
    bus.stop()
    recovered = bus_at(path)
    subscribe = recovered.subscribe if channel == "settlement" else recovered.subscribe_measurement
    subscribe(
        ledger if channel == "settlement" else ForecastSettlementDelivery(ledger),
        subscriber_id="ledger/v1",
    )
    scorer = Sink()
    subscribe(scorer, subscriber_id="scorer/v1")
    try:
        recovered.replay_pending()
        assert bool(scorer.events) is (missing is None)
        assert recovered.stats()["durable_pending"] == (0 if missing is None else 2)
    finally:
        recovered.stop()


def test_measurement_adapter_passes_supplied_source_to_backfill():
    event = proof_event()
    db = Mock()
    db.fetch_all_dicts.return_value = [
        {
            "settled_at": event.settled_at,
            "outcome": True,
            "realized_value": 85.0,
            "weather_target": TARGET,
            "realized_source": SOURCE,
        }
    ]
    ledger = AlphaEventLedger(db=db)
    ledger.mark_settled_forecasts = Mock(return_value=1)
    assert ledger.on_measurement_settlement_durable(event)
    assert ledger.mark_settled_forecasts.call_args.kwargs["realized_source"] == SOURCE


@pytest.mark.parametrize("channel", ["settlement", "measurement"])
def test_matching_binary_outcome_does_not_ack_conflicting_source(tmp_path, channel):
    event = proof_event()
    db = Mock()
    db.fetch_all_dicts.return_value = [
        {
            "settled_at": event.settled_at,
            "outcome": True,
            "realized_value": 85.0,
            "weather_target": TARGET,
            "realized_source": {"provider": "other"},
        }
    ]
    db.execute_returning.return_value = ("wx-p1",) if channel == "settlement" else (1,)
    ledger = AlphaEventLedger(db=db)
    callback = (
        ledger.on_settlement_durable
        if channel == "settlement"
        else ledger.on_measurement_settlement_durable
    )
    assert callback(event) is False


@pytest.mark.parametrize("channel", ["settlement", "measurement"])
@pytest.mark.parametrize("source", [SOURCE, {}])
def test_ledger_source_write_commits_before_receipt_and_survives_reopen(
    tmp_path, channel, source, prior_forecast=False, incoming=None, complete=True
):
    """Run actual ledger UPDATE statements on a hermetic SQLite DB port.

    PostgreSQL's updating CTE is unwrapped for SQLite; its JSONB driver decoding
    is reproduced here. This checks field binding/commit/restart, not PG semantics.
    """
    import json
    import sqlite3

    class Db:
        def __init__(self):
            self.conn = sqlite3.connect(tmp_path / "ledger.sqlite")
            self.conn.row_factory = sqlite3.Row
            self.conn.create_function(
                "jsonb_equal",
                2,
                lambda left, right: (
                    None if left is None or right is None else json.loads(left) == json.loads(right)
                ),
            )
            self.conn.execute("""CREATE TABLE IF NOT EXISTS alpha_event_ledger (
                prediction_id TEXT PRIMARY KEY, model_id TEXT, model_version INTEGER,
                contract_id TEXT, predicted_at TEXT, outcome INTEGER, settled_at TEXT,
                settled_price_cents INTEGER, gross_pnl_cents INTEGER, cost_cents INTEGER,
                realized_pnl_cents INTEGER, settle_reason TEXT, time_to_resolution_hours REAL,
                realized_value REAL, realized_source TEXT, weather_target TEXT, is_backtest INTEGER
            )""")

        def execute_returning(self, sql, params):
            counting = sql.startswith("WITH upd AS (")
            if counting:
                sql = sql.removeprefix("WITH upd AS (").removesuffix(") SELECT count(*) FROM upd")
            # PostgreSQL JSONB equality ignores object key ordering. Preserve
            # that semantics while adapting only its casts/CTE for SQLite.
            for field in ("weather_target", "realized_source"):
                sql = sql.replace(f"{field}=%s::jsonb", f"jsonb_equal({field},%s)")
            sql = sql.replace("::jsonb", "").replace("::double precision", "")
            with self.conn:
                values = tuple(
                    value.isoformat() if isinstance(value, datetime) else value for value in params
                )
                rows = self.conn.execute(sql.replace("%s", "?"), values).fetchall()
            return (len(rows),) if counting else tuple(rows[0]) if rows else None

        def fetch_all_dicts(self, sql, params):
            rows = [dict(row) for row in self.conn.execute(sql.replace("%s", "?"), params)]
            for row in rows:
                for field in ("weather_target", "realized_source"):
                    if row.get(field) is not None:
                        row[field] = json.loads(row[field])
            return rows

    event = replace(proof_event(), realized_source=source, **(incoming or {}))
    db = Db()
    with db.conn:
        db.conn.execute(
            "INSERT INTO alpha_event_ledger (prediction_id,model_id,model_version,contract_id,weather_target) VALUES (?,?,?,?,?)",
            (
                event.prediction_id,
                event.model_id,
                event.model_version,
                event.contract_id,
                json.dumps(TARGET),
            ),
        )
    bus = bus_at(tmp_path / "journal.sqlite")
    ledger = AlphaEventLedger(db=db)
    if prior_forecast:
        assert ledger.on_measurement_settlement_durable(proof_event())
        before = db.fetch_all_dicts("SELECT * FROM alpha_event_ledger", ())[0]
    subscribe = bus.subscribe if channel == "settlement" else bus.subscribe_measurement
    subscribe(
        ledger if channel == "settlement" else ForecastSettlementDelivery(ledger),
        subscriber_id="ledger/v1",
    )
    try:
        bus.admit(event, channel)
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == (0 if complete else 1)
        row = db.fetch_all_dicts("SELECT * FROM alpha_event_ledger", ())[0]
        if prior_forecast:
            assert row["realized_source"] == SOURCE
            assert row["realized_value"] == 85.0
            if complete:
                assert row["gross_pnl_cents"] == event.realized_pnl_cents
                assert row["settle_reason"] is None
            else:
                assert row == before, "conflicting proof must not mutate any ledger field"
        else:
            assert row["realized_source"] == source
            assert row["realized_value"] == event.realized_value
        # Simulate the separate journal receipt not surviving after effect commit.
        with bus._sql:
            bus._sql.execute("UPDATE deliveries SET done=0")
    finally:
        bus.stop()
        db.conn.close()
    db = Db()
    recovered = bus_at(tmp_path / "journal.sqlite")
    ledger = AlphaEventLedger(db=db)
    subscribe = recovered.subscribe if channel == "settlement" else recovered.subscribe_measurement
    subscribe(
        ledger if channel == "settlement" else ForecastSettlementDelivery(ledger),
        subscriber_id="ledger/v1",
    )
    try:
        recovered.replay_pending()
        assert recovered.stats()["durable_pending"] == (0 if complete else 1)
        assert db.fetch_all_dicts("SELECT * FROM alpha_event_ledger", ())[0]["realized_source"] == (
            SOURCE if prior_forecast else source
        )
    finally:
        recovered.stop()
        db.conn.close()


@pytest.mark.parametrize(
    "source,incoming,complete",
    [
        (None, {"realized_value": None, "weather_target": None}, True),
        (SOURCE, {}, True),
        ({"provider": "other", "station_id": "KBOS"}, {}, False),
        ({}, {}, False),
        (SOURCE, {"realized_value": 84.0}, False),
        (SOURCE, {"weather_target": {"station_id": "KBOS"}}, False),
        (SOURCE, {"outcome": False}, False),
    ],
)
def test_forecast_to_position_upgrade_preserves_prior_evidence(
    tmp_path, source, incoming, complete
):
    test_ledger_source_write_commits_before_receipt_and_survives_reopen(
        tmp_path,
        "settlement",
        source,
        prior_forecast=True,
        incoming={"realized_pnl_cents": 60, **incoming},
        complete=complete,
    )


def test_position_identity_recovery_preserves_recorded_target():
    db = Mock()
    db.fetch_all_dicts.return_value = [
        {"prediction_id": "wx-p1", "model_id": "wx", "model_version": 1, "weather_target": TARGET}
    ]
    ledger = AlphaEventLedger(db=db)
    assert ledger.lookup_open_identity("KXHIGHNY-26SEP16-T80")["weather_target"] == TARGET
    assert "weather_target" in db.fetch_all_dicts.call_args.args[0]


def test_unattributable_position_with_proof_cannot_acknowledge_lost_evidence():
    ledger = AlphaEventLedger(db=Mock())
    event = replace(proof_event(), prediction_id=None, model_id=None, model_version=None)
    assert ledger.on_settlement_durable(event) is False
