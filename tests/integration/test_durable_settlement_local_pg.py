"""Hermetic PG fixture: temporary cluster, Unix socket only, no ambient DB."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.integration


@pytest.fixture
def local_pg(tmp_path):
    if os.environ.get("SIBYL_TEST_EPHEMERAL_PG") != "1":
        pytest.skip("set SIBYL_TEST_EPHEMERAL_PG=1 for a temporary local PG cluster")
    initdb, pg_ctl = shutil.which("initdb"), shutil.which("pg_ctl")
    if not initdb or not pg_ctl:
        pytest.skip("local PostgreSQL binaries unavailable")
    # PG Unix socket paths have a short OS limit; pytest paths can exceed it.
    import tempfile

    with tempfile.TemporaryDirectory(prefix="sibyl-pg-", dir="/private/tmp") as root:
        cluster = Path(root) / "db"
        subprocess.run(
            [initdb, "-D", str(cluster), "-A", "trust", "--no-locale"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                pg_ctl,
                "-D",
                str(cluster),
                "-l",
                str(Path(root) / "log"),
                "-o",
                f"-h '' -k {root}",
                "-w",
                "start",
            ],
            check=True,
            capture_output=True,
        )
        try:
            import psycopg2

            def connect():
                return psycopg2.connect(host=root, dbname="postgres", connect_timeout=3)

            connection = connect()
            connection.autocommit = True
            with connection.cursor() as cur:
                cur.execute(
                    "CREATE TABLE sibyl_events (id BIGSERIAL PRIMARY KEY, channel TEXT, event_type TEXT, domain TEXT, payload JSONB, producer_id TEXT, created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP)"
                )
                migration = (
                    Path(__file__).resolve().parents[2]
                    / "migrations"
                    / "versions"
                    / "069_settlement_delivery_identity.py"
                )
                spec = importlib.util.spec_from_file_location("migration069", migration)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
                module.op = SimpleNamespace(execute=cur.execute)
                module.upgrade()
            connection.close()
            yield connect
        finally:
            subprocess.run(
                [pg_ctl, "-D", str(cluster), "-m", "immediate", "-w", "stop"],
                check=True,
                capture_output=True,
            )


def test_real_pg_outbox_unique_identity_and_commit_order_recovery(local_pg, tmp_path):
    from psycopg2.extras import Json

    from sibyl.learning.durable_pg_relay import DurablePgRelay
    from sibyl.learning.durable_settlement import DurableSettlementBus
    from sibyl.learning.settlement_bus import SettlementEvent

    bus = DurableSettlementBus(
        tmp_path / "journal.sqlite", scope="paper/weather", domains=["weather"], publish_pg=True
    )
    received = []

    class Sink:
        def on_settlement(self, event):
            received.append(event.contract_id)

    bus.subscribe(Sink(), subscriber_id="count/v1")
    event = SettlementEvent(
        "FIRST", 0.6, True, 0, "yes", "weather", datetime(2026, 9, 16, tzinfo=UTC)
    )
    receipt = bus.publish(event)
    relay = DurablePgRelay(bus, local_pg, "test")
    delayed, immediate = local_pg(), local_pg()
    try:
        relay.tick()
        bus.replay_pending()
        # Simulate lost local outbox ack AFTER actual PG commit: unique key prevents duplicate.
        with bus._sql:
            bus._sql.execute(
                "UPDATE events SET pg_pending=1 WHERE event_key=?", (receipt.event_key,)
            )
        relay.tick()
        with immediate.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM sibyl_events WHERE event_key=%s", (receipt.event_key,)
            )
            assert cur.fetchone()[0] == 1
        immediate.commit()
        sql = "INSERT INTO sibyl_events (event_key,delivery_scope,channel,domain,payload,delivery_targets) VALUES (%s,%s,%s,%s,%s,%s)"

        def insert(conn, name, scope="paper/weather"):
            value = replace(event, contract_id=name)
            with conn.cursor() as cur:
                cur.execute(
                    sql,
                    (
                        bus.event_key(value, "settlement"),
                        scope,
                        "settlement",
                        "weather",
                        Json(bus._payload(value)),
                        Json(["count/v1"]),
                    ),
                )

        insert(delayed, "LOWER")  # reserves lower sequence id, remains uncommitted
        insert(immediate, "HIGHER")
        insert(immediate, "OTHER-SCOPE", "live/weather")
        immediate.commit()
        relay.tick()
        bus.replay_pending()
        assert received == ["FIRST", "HIGHER"]
        delayed.commit()
        relay.tick()
        bus.replay_pending()
        assert received == ["FIRST", "HIGHER", "LOWER"]
    finally:
        delayed.close()
        immediate.close()
        relay.stop()
        bus.stop()


def test_real_pg_cache_only_recovery_preserves_snapshot_age(local_pg, tmp_path):
    from sibyl.learning.pg_event_bus import PgEventBus

    connection = local_pg()
    connection.autocommit = True
    with connection.cursor() as cur:
        cur.execute(
            "INSERT INTO sibyl_events(channel,event_type,domain,payload,created_at) "
            "VALUES ('cross_domain','regime','economics','{\"risk\":0.2}', "
            "CURRENT_TIMESTAMP - INTERVAL '25 seconds')"
        )
    bus = PgEventBus(
        dsn=connection.dsn,
        durable_path=tmp_path / "cache.sqlite",
        delivery_scope="paper/weather",
        domain_scope=["weather"],
    )
    connection.close()
    try:
        bus._relay.tick()
        assert bus.get_cached_signal("regime", "economics") == {"risk": 0.2}
        assert bus.get_cached_signal("regime", "economics", max_age_seconds=10) is None
        assert bus.stats()["durable_pending"] == 0
    finally:
        bus.stop()


def test_real_pg_forecast_upgrade_preserves_and_guards_proof(local_pg, tmp_path):
    from psycopg2.extras import Json, RealDictCursor

    from sibyl.learning.alpha_event_ledger import AlphaEventLedger
    from sibyl.learning.durable_settlement import DurableSettlementBus
    from sibyl.learning.settlement_bus import SettlementEvent

    connection = local_pg()
    try:
        with connection, connection.cursor() as cur:
            cur.execute("""CREATE TABLE alpha_event_ledger (
                prediction_id TEXT PRIMARY KEY, model_id TEXT, model_version INTEGER,
                contract_id TEXT, predicted_at TIMESTAMPTZ, outcome BOOLEAN,
                settled_at TIMESTAMPTZ, settled_price_cents INTEGER, gross_pnl_cents INTEGER,
                cost_cents INTEGER, realized_pnl_cents INTEGER, settle_reason TEXT,
                time_to_resolution_hours DOUBLE PRECISION, realized_value DOUBLE PRECISION,
                realized_source JSONB, weather_target JSONB, is_backtest BOOLEAN
            )""")

        class Db:
            def execute_returning(self, sql, params):
                with connection, connection.cursor() as cur:
                    cur.execute(sql, params)
                    return cur.fetchone()

            def fetch_all_dicts(self, sql, params):
                with connection, connection.cursor(cursor_factory=RealDictCursor) as cur:
                    cur.execute(sql, params)
                    return [dict(row) for row in cur.fetchall()]

        db = Db()
        source = {"provider": "nws", "station_id": "KNYC", "final": True}
        target = {"station_id": "KNYC", "metric": "daily_high"}
        cases = [
            ({"realized_source": None, "realized_value": None, "weather_target": None}, True),
            ({}, True),
            ({"realized_source": {"provider": "other", "station_id": "KBOS"}}, False),
            ({"realized_source": {}}, False),
            ({"realized_value": 84.0}, False),
            ({"weather_target": {"station_id": "KBOS"}}, False),
            ({"outcome": False}, False),
        ]
        for index, (changes, complete) in enumerate(cases):
            event = SettlementEvent(
                f"WX-{index}",
                0.7,
                True,
                0,
                "yes",
                "weather",
                datetime(2026, 9, 17, tzinfo=UTC),
                prediction_id=f"p{index}",
                model_id="wx",
                model_version=1,
                realized_value=85.0,
                weather_target=target,
                realized_source=source,
            )
            with connection, connection.cursor() as cur:
                cur.execute(
                    "INSERT INTO alpha_event_ledger (prediction_id,model_id,model_version,contract_id,weather_target) VALUES (%s,%s,%s,%s,%s)",
                    (
                        event.prediction_id,
                        event.model_id,
                        event.model_version,
                        event.contract_id,
                        Json(target),
                    ),
                )
            ledger = AlphaEventLedger(db=db)
            assert ledger.on_measurement_settlement_durable(event)
            query = "SELECT * FROM alpha_event_ledger WHERE prediction_id=%s"
            before = db.fetch_all_dicts(query, (event.prediction_id,))[0]
            bus = DurableSettlementBus(
                tmp_path / f"upgrade-{index}.sqlite", scope="proof", domains=["weather"]
            )
            scorer = []
            bus.subscribe(ledger, subscriber_id="ledger/v1")
            bus.subscribe(SimpleNamespace(on_settlement=scorer.append), subscriber_id="scorer/v1")
            try:
                bus.publish(replace(event, realized_pnl_cents=60, **changes))
                bus.replay_pending()
                after = db.fetch_all_dicts(query, (event.prediction_id,))[0]
                assert after["realized_source"] == source
                assert after["realized_value"] == 85.0
                assert bool(scorer) is complete
                assert bus.stats()["durable_pending"] == (0 if complete else 2)
                if complete:
                    assert after["gross_pnl_cents"] == 60
                    assert after["settle_reason"] is None
                else:
                    assert after == before
            finally:
                bus.stop()
    finally:
        connection.close()
