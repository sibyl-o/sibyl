"""Real-disk recovery contracts for factory settlement delivery."""

from datetime import UTC, datetime

import pytest

from sibyl.learning.settlement_bus import SettlementEvent


def event():
    return SettlementEvent(
        "KXTEST", 0.6, True, 0, "yes", "weather", datetime(2026, 9, 16, tzinfo=UTC)
    )


class Sink:
    def __init__(self, fail=False):
        self.events = []
        self.fail = fail

    def on_settlement(self, value):
        if self.fail:
            raise RuntimeError("unavailable")
        self.events.append(value)


def make(path):
    from sibyl.learning.durable_settlement import DurableSettlementBus

    return DurableSettlementBus(path, scope="paper/weather", domains=["weather"])


def test_measurement_survives_admission_crash_and_targets_only_original_consumer(tmp_path):
    path = tmp_path / "delivery.sqlite"
    bus = make(path)
    bus.subscribe_measurement(Sink(), subscriber_id="scoreboard/v1")
    receipt = bus.publish_measurement(event())
    assert receipt.durable
    bus.stop()
    recovered = make(path)
    money, scoring, added = Sink(), Sink(), Sink()
    recovered.subscribe(money, subscriber_id="money/v1")
    recovered.subscribe_measurement(scoring, subscriber_id="scoreboard/v1")
    recovered.subscribe_measurement(added, subscriber_id="new/v1")
    recovered.replay_pending()
    recovered.replay_pending()
    assert scoring.events == [event()]
    assert money.events == added.events == []
    recovered.stop()


def test_failed_receipt_retained_without_exhaustion_and_unknown_target_retained(tmp_path):
    path = tmp_path / "delivery.sqlite"
    bus = make(path)
    sink = Sink(True)
    bus.subscribe(sink, subscriber_id="consumer/v1")
    bus.publish(event())
    for _ in range(12):
        bus.replay_pending()
    assert bus.stats()["durable_pending"] == 1
    bus.stop()
    bus = make(path)
    bus.replay_pending()
    assert bus.stats()["durable_pending"] == 1
    recovered = Sink()
    bus.subscribe(recovered, subscriber_id="consumer/v1")
    bus.replay_pending()
    assert recovered.events == [event()]
    assert bus.stats()["durable_pending"] == 0
    bus.stop()


def test_scope_and_one_writer_ownership_fail_closed(tmp_path):
    path = tmp_path / "delivery.sqlite"
    bus = make(path)
    with pytest.raises(RuntimeError, match="owned"):
        make(path)
    bus.stop()
    from sibyl.learning.durable_settlement import DurableSettlementBus

    with pytest.raises(ValueError, match="scope"):
        DurableSettlementBus(path, scope="live/weather", domains=["weather"])


def test_republication_is_idempotent_and_domain_scope_enforced(tmp_path):
    bus = make(tmp_path / "delivery.sqlite")
    sink = Sink()
    bus.subscribe(sink, subscriber_id="consumer/v1")
    assert bus.publish(event()).event_key == bus.publish(event()).event_key
    bus.replay_pending()
    assert sink.events == [event()]
    from dataclasses import replace

    with pytest.raises(ValueError, match="domain"):
        bus.publish(replace(event(), domain="crypto"))
    bus.stop()


def test_pg_wrapper_preserves_durable_receipt_on_outage(tmp_path):
    from sibyl.learning.pg_event_bus import PgEventBus

    bus = PgEventBus(
        enable_pg=False,
        durable_path=tmp_path / "bus.sqlite",
        delivery_scope="weather/paper",
        domain_scope=["weather"],
    )
    sink = Sink()
    bus.subscribe(sink, subscriber_id="counter/v1")
    receipt = bus.publish(event())
    assert receipt.durable
    bus.replay_pending()
    assert sink.events == [event()]
    bus.stop()


def test_pg_outbox_recovers_without_repeating_local_callback(tmp_path):
    from sibyl.learning.durable_pg_relay import DurablePgRelay

    bus = make(tmp_path / "bus.sqlite")
    bus.publish_pg = True
    sink = Sink()
    bus.subscribe(sink, subscriber_id="counter/v1")
    receipt = bus.publish(event())
    bus.replay_pending()

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, sql, args):
            self.sql = sql
            if sql.startswith("INSERT"):
                publications.add(args[0])

        def fetchall(self):
            return []

    class Connection:
        def cursor(self):
            return Cursor()

        def close(self):
            pass

    publications = set()
    relay = DurablePgRelay(bus, lambda: Connection(), "producer")
    relay.tick()
    assert publications == {receipt.event_key}
    assert bus.stats()["outbox_pending"] == 0
    bus.replay_pending()
    assert sink.events == [event()]
    bus.stop()


def test_scoreboard_durable_callback_reports_unavailable_database(tmp_path):
    from sibyl.monitoring.scoreboard import ScoreboardSubscriber

    scorer = ScoreboardSubscriber(defer=False)
    scorer._db_instance = None
    scorer._db_init_attempted = True
    from unittest.mock import PropertyMock, patch

    with patch.object(type(scorer), "_db", new_callable=PropertyMock, return_value=None):
        with pytest.raises(RuntimeError, match="database"):
            scorer.on_settlement_durable(event())
    scorer.close()


def test_alpha_durable_callback_reports_unavailable_database():
    from unittest.mock import PropertyMock, patch

    from sibyl.learning.alpha_event_ledger import AlphaEventLedger

    ledger = AlphaEventLedger()
    with patch.object(type(ledger), "_db", new_callable=PropertyMock, return_value=None):
        with pytest.raises(RuntimeError, match="database"):
            ledger.on_settlement_durable(
                __import__("dataclasses").replace(event(), prediction_id="proof")
            )


def test_forecast_admission_restarts_into_backfill_before_score(tmp_path):
    from dataclasses import replace

    from sibyl.learning.durable_settlement import ForecastSettlementDelivery

    path = tmp_path / "bus.sqlite"
    bus = make(path)
    calls = []

    class Ledger:
        def on_measurement_settlement_durable(self, value):
            calls.append("ledger")
            return True

    class Score:
        def on_settlement(self, value):
            assert calls == ["ledger"]
            calls.append("score")

    bus.subscribe_measurement(
        ForecastSettlementDelivery(Ledger()), subscriber_id="forecast-ledger/v1"
    )
    bus.subscribe_measurement(Score(), subscriber_id="scoreboard/v1")
    bus.publish_measurement(
        replace(event(), prediction_id="proof", model_id="model", model_version=0)
    )
    bus.stop()  # crash boundary: neither ledger nor scorer ran
    assert calls == []
    bus = make(path)
    bus.subscribe_measurement(
        ForecastSettlementDelivery(Ledger()), subscriber_id="forecast-ledger/v1"
    )
    bus.subscribe_measurement(Score(), subscriber_id="scoreboard/v1")
    bus.replay_pending()
    assert calls == ["ledger", "score"]
    bus.stop()


@pytest.mark.parametrize(
    "side,outcome", [("yes", True), ("yes", False), ("no", True), ("no", False)]
)
def test_position_preview_is_pure_and_matches_exact_fifo_settlement(side, outcome):
    from sibyl.markets.base import Side
    from sibyl.monitoring.pnl_tracker import PnLTracker

    tracker = PnLTracker(initial_equity_cents=10000)
    tracker.record_fill("KXTEST", Side(side), 31, 2)
    tracker.record_fill("KXTEST", Side(side), 36, 1)
    before = tracker.position_fill_lots("KXTEST")
    preview = tracker.preview_settlement("KXTEST", outcome)
    assert tracker.position_fill_lots("KXTEST") == before
    assert tracker.realized_pnl_cents == 0
    assert tracker.settle_contract("KXTEST", outcome) == preview


def test_checkpoint_reemission_uses_prediction_identity_not_publication_clock(tmp_path):
    from dataclasses import replace
    from datetime import timedelta

    bus = make(tmp_path / "bus.sqlite")
    bus.subscribe(Sink(), subscriber_id="counter/v1")
    first = replace(event(), prediction_id="decision", model_id="model", model_version=0)
    second = replace(first, settled_at=first.settled_at + timedelta(seconds=10))
    assert bus.publish(first).event_key == bus.publish(second).event_key
    with pytest.raises(ValueError, match="conflict"):
        bus.publish(replace(first, outcome=False))
    bus.stop()


def test_pg_recovery_scopes_and_recovers_late_lower_id_commit(tmp_path):
    from dataclasses import replace

    from sibyl.learning.durable_pg_relay import DurablePgRelay

    bus = make(tmp_path / "bus.sqlite")
    sink = Sink()
    bus.subscribe(sink, subscriber_id="count/v1")
    later = replace(event(), contract_id="LATER")
    earlier = replace(event(), contract_id="EARLIER")
    rows = [
        (2, bus.event_key(later, "settlement"), "settlement", bus._payload(later), ["count/v1"])
    ]

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, sql, args):
            assert "delivery_scope=%s" in sql
            assert args[0] == bus.scope
            assert args[1] == ["weather"]
            self.after = args[2]

        def fetchall(self):
            return [r for r in rows if r[0] > self.after][:500]

    class Connection:
        def cursor(self):
            return Cursor()

        def close(self):
            pass

    attempts = []

    def connect():
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("PG down on first connection")
        return Connection()

    relay = DurablePgRelay(bus, connect, "producer")
    with pytest.raises(OSError):
        relay.tick()
    relay.tick()
    bus.replay_pending()
    rows.insert(
        0,
        (
            1,
            bus.event_key(earlier, "settlement"),
            "settlement",
            bus._payload(earlier),
            ["count/v1"],
        ),
    )
    relay.tick()  # connection 1 committed AFTER id=2; no high-water skip
    bus.replay_pending()
    assert [e.contract_id for e in sink.events] == ["LATER", "EARLIER"]
    relay.tick()
    bus.replay_pending()
    assert len(sink.events) == 2
    relay.stop()
    bus.stop()


def test_ownership_is_enforced_in_another_process(tmp_path):
    import os
    import subprocess
    import sys

    path = tmp_path / "bus.sqlite"
    bus = make(path)
    code = """from pathlib import Path
from sibyl.learning.durable_settlement import DurableSettlementBus
try:
    DurableSettlementBus(Path(__import__('sys').argv[1]), scope='paper/weather', domains=['weather'])
except RuntimeError as exc:
    assert 'owned' in str(exc)
else:
    raise AssertionError('second process acquired journal')
"""
    try:
        result = subprocess.run(
            [sys.executable, "-c", code, str(path)], env=os.environ, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stderr
    finally:
        bus.stop()


def test_offline_mapping_never_guesses_class_name_or_changes_source(tmp_path):
    import json

    from sibyl.learning.settlement_recovery import import_legacy_deliveries

    source = tmp_path / "legacy.jsonl"
    raw = json.dumps({"subscriber_type": "Sink", "event": make_payload(event())}) + "\nMALFORMED\n"
    source.write_text(raw)
    path = tmp_path / "bus.sqlite"
    bus = make(path)
    report = import_legacy_deliveries(bus, source, {1: ("settlement", "explicit/v1")})
    assert report == {"imported": 1, "retained_source_lines": 2}
    assert source.read_text() == raw
    bus.stop()
    bus = make(path)
    wrong, right = Sink(), Sink()
    bus.subscribe(wrong, subscriber_id="Sink")
    bus.subscribe(right, subscriber_id="explicit/v1")
    bus.replay_pending()
    assert right.events == [event()]
    assert wrong.events == []
    bus.stop()


def make_payload(value):
    from sibyl.learning.durable_settlement import DurableSettlementBus

    return DurableSettlementBus._payload(value)


def test_durable_scoreboard_acknowledges_already_persisted_partition():
    from dataclasses import replace

    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id
    from sibyl.monitoring.scoreboard import ScoreboardSubscriber

    scorer = ScoreboardSubscriber(db=object(), defer=False)
    value = replace(
        event(),
        domain="crypto",
        contract_id="KXBTC-26JUN0117-T100",
        model_id="btc",
        model_version=0,
    )
    eid = scalar_bracket_event_id(value.contract_id)
    assert eid is not None
    scorer._scored_events.add(("crypto", "btc", 0, eid))
    assert scorer.on_settlement_durable(value) is True


def test_durable_pg_lifecycle_recovers_cache_after_connect_and_read_outage(tmp_path, monkeypatch):
    import threading

    import psycopg2

    from sibyl.learning.durable_pg_relay import DurablePgRelay
    from sibyl.learning.pg_event_bus import PgEventBus

    seen = threading.Event()
    connections = []
    attempts = []

    class Cursor:
        def __init__(self, connection):
            self.connection = connection

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def execute(self, sql, args=None):
            self.cache_query = "cross_domain" in sql
            if self.cache_query and self.connection.fail:
                self.connection.fail = False
                raise OSError("lost reader")

        def fetchall(self):
            if self.cache_query:
                seen.set()
                return [("regime", "economics", {"risk": 0.2}, 25.0)]
            return []

    class Connection:
        def __init__(self, fail):
            self.fail, self.closed = fail, False

        def cursor(self):
            return Cursor(self)

        def close(self):
            self.closed = True

    def connect(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("initial outage")
        value = Connection(fail=len(attempts) == 2)
        connections.append(value)
        return value

    monkeypatch.setattr(PgEventBus, "_try_connect", lambda self: False)
    monkeypatch.setattr(psycopg2, "connect", connect)
    monkeypatch.setattr(DurablePgRelay, "POLL_SECONDS", 0.01, raising=False)
    bus = PgEventBus(
        enable_pg=True,
        dsn="unused",
        durable_path=tmp_path / "bus.sqlite",
        delivery_scope="paper/weather",
        domain_scope=["weather"],
    )
    try:
        bus.start()
        bus.start()
        assert seen.wait(2), "cache-only recovery did not reconnect"
        # Callback executes immediately after fetch; wait for the actual cache observation.
        import time

        deadline = time.monotonic() + 1
        while bus.get_cached_signal("regime", "economics") is None and time.monotonic() < deadline:
            seen.wait(0.001)
        assert bus.get_cached_signal("regime", "economics") == {"risk": 0.2}
        assert bus.get_cached_signal("regime", "economics", max_age_seconds=10) is None
    finally:
        bus.stop()
    assert len(attempts) >= 3
    assert all(c.closed for c in connections)
    assert not bus._relay._thread.is_alive()


def test_cache_recovery_cannot_replace_newer_local_signal(tmp_path):
    from sibyl.learning.pg_event_bus import PgEventBus

    bus = PgEventBus(
        enable_pg=False,
        durable_path=tmp_path / "bus.sqlite",
        delivery_scope="paper/weather",
        domain_scope=["weather"],
    )
    try:
        bus.publish_cross_domain("regime", "economics", {"risk": 0.7})
        bus._receive_cache_snapshot("regime", "economics", {"risk": 0.2}, 25)
        assert bus.get_cached_signal("regime", "economics") == {"risk": 0.7}
    finally:
        bus.stop()


@pytest.mark.parametrize("target", ["ledger", "scoreboard"])
def test_factory_refuses_admission_when_required_measurement_target_cannot_construct(
    tmp_path, monkeypatch, target
):
    from sibyl.cli.factory import create_settlement_subscribers
    from sibyl.learning import alpha_event_ledger
    from sibyl.monitoring import scoreboard

    monkeypatch.setenv("SIBYL_SETTLEMENT_STATE_DIR", str(tmp_path))
    module, name = (
        (alpha_event_ledger, "AlphaEventLedger")
        if target == "ledger"
        else (scoreboard, "ScoreboardSubscriber")
    )
    bus = None

    def fail(*args, **kwargs):
        raise RuntimeError("required target unavailable")

    try:
        with monkeypatch.context() as local_patch:
            local_patch.setattr(module, name, fail)
            with pytest.raises(RuntimeError, match="required"):
                bus, _ = create_settlement_subscribers(["weather"], enable_pg_bus=False)
    finally:
        if bus is not None:
            bus.stop()
    # Failed startup releases journal ownership; fixed startup can claim it.
    recovered, subscribers = create_settlement_subscribers(["weather"], enable_pg_bus=False)
    recovered.stop()
    for subscriber in subscribers:
        if isinstance(subscriber, scoreboard.ScoreboardSubscriber):
            subscriber.close()


@pytest.mark.parametrize("stored_scalar,complete", [(None, False), (84.0, False), (85.0, True)])
def test_forecast_receipt_requires_admitted_scalar_to_be_persisted(
    tmp_path, stored_scalar, complete
):
    from dataclasses import replace

    from sibyl.learning.alpha_event_ledger import AlphaEventLedger
    from sibyl.learning.durable_settlement import ForecastSettlementDelivery

    class Db:
        def execute_returning(self, sql, params):
            return (0,)

        def fetch_all_dicts(self, sql, params):
            return [
                {"outcome": True, "settled_at": event().settled_at, "realized_value": stored_scalar}
            ]

    bus = make(tmp_path / "scalar.sqlite")
    bus.subscribe_measurement(
        ForecastSettlementDelivery(AlphaEventLedger(db=Db())), subscriber_id="forecast-ledger/v1"
    )
    scorer = Sink()
    bus.subscribe_measurement(scorer, subscriber_id="scoreboard/v1")
    value = replace(event(), model_id="wx", model_version=0, realized_value=85.0)
    try:
        bus.publish_measurement(value)
        bus.replay_pending()
        assert bool(scorer.events) is complete
        assert bus.stats()["durable_pending"] == (0 if complete else 2)
    finally:
        bus.stop()
