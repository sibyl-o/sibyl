"""Tests for PgEventBus — in-memory fallback and serialization."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from unittest.mock import MagicMock

from sibyl.learning.pg_event_bus import (
    PgEventBus,
    _deserialize_settlement,
    _serialize_settlement,
)
from sibyl.learning.settlement_bus import SettlementEvent

# ── Serialization ───────────────────────────────────────────────────


class TestSerialization:
    def test_roundtrip(self):
        event = SettlementEvent(
            contract_id="KXBTC-26MAR-UP",
            predicted_prob=0.72,
            outcome=True,
            realized_pnl_cents=350,
            side="yes",
            domain="crypto",
            settled_at=datetime(2026, 3, 26, 12, 0, tzinfo=UTC),
        )
        payload = _serialize_settlement(event)
        restored = _deserialize_settlement(payload)

        assert restored.contract_id == event.contract_id
        assert restored.predicted_prob == event.predicted_prob
        assert restored.outcome is True
        assert restored.realized_pnl_cents == 350
        assert restored.side == "yes"
        assert restored.domain == "crypto"
        assert isinstance(restored.settled_at, datetime)

    def test_serialize_fields(self):
        event = SettlementEvent(
            contract_id="C001",
            predicted_prob=0.5,
            outcome=False,
            realized_pnl_cents=-100,
            side="no",
            domain="nfl",
            settled_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        payload = _serialize_settlement(event)
        assert payload["contract_id"] == "C001"
        assert payload["outcome"] is False
        assert "settled_at" in payload

    def test_deserialize_string_settled_at(self):
        payload = {
            "contract_id": "C001",
            "predicted_prob": 0.5,
            "outcome": True,
            "realized_pnl_cents": 0,
            "side": "yes",
            "domain": "test",
            "settled_at": "2026-03-26T12:00:00+00:00",
        }
        event = _deserialize_settlement(payload)
        assert isinstance(event.settled_at, datetime)


# ── In-memory fallback (no PG) ─────────────────────────────────────


class TestInMemoryFallback:
    def test_subscribe_and_publish(self):
        bus = PgEventBus(enable_pg=False)
        subscriber = MagicMock()
        subscriber.on_settlement = MagicMock()
        bus.subscribe(subscriber)

        event = SettlementEvent(
            contract_id="C001",
            predicted_prob=0.6,
            outcome=True,
            realized_pnl_cents=200,
            side="yes",
            domain="crypto",
            settled_at=datetime.now(UTC),
        )
        bus.publish(event)
        subscriber.on_settlement.assert_called_once_with(event)

    def test_subscriber_count(self):
        bus = PgEventBus(enable_pg=False)
        assert bus.subscriber_count == 0
        sub = MagicMock()
        sub.on_settlement = MagicMock()
        bus.subscribe(sub)
        assert bus.subscriber_count == 1

    def test_total_failures_zero(self):
        bus = PgEventBus(enable_pg=False)
        assert bus.total_failures == 0

    def test_pg_not_available(self):
        bus = PgEventBus(enable_pg=False)
        assert bus.pg_available is False

    def test_start_stop_noop(self):
        bus = PgEventBus(enable_pg=False)
        bus.start()  # should not raise
        bus.stop()  # should not raise

    def test_replay_returns_empty(self):
        bus = PgEventBus(enable_pg=False)
        events = bus.replay_since(datetime.now(UTC))
        assert events == []

    def test_env_password_fallback_passed_to_psycopg2(self, monkeypatch):
        """No-arg ``PgEventBus()`` must read ``DB_PASSWORD`` from env.

        Pre-fix, ``self._password`` defaulted to ``""`` and ``_try_connect``
        passed that empty string to ``psycopg2.connect``. PG rejected the
        auth, the bare ``except Exception`` swallowed it, and the bus
        silently fell back to in-memory. Production Festina runs hit this
        every Tuesday — fix is to fall back to the same env var that
        ``SibylDatabase`` uses.
        """
        captured: dict = {}

        class _FakeConn:
            autocommit = False

            def cursor(self):  # pragma: no cover — unused in this test
                raise AssertionError("cursor not expected")

        def fake_connect(dsn, *, password):
            captured["dsn"] = dsn
            captured["password"] = password
            return _FakeConn()

        # Stand in a synthetic password via env so we don't depend on
        # whether the dev box has DB_PASSWORD set. The fallback path
        # reads it via ``SibylDatabaseConfig.from_env``.
        monkeypatch.setenv("DB_PASSWORD", "from-env-secret")
        # Inject the connect hook by patching the module-level psycopg2.
        import psycopg2

        monkeypatch.setattr(psycopg2, "connect", fake_connect)

        bus = PgEventBus()
        assert bus.pg_available is True
        assert captured["password"] == "from-env-secret"
        # Resolved password is cached for downstream listener/reader conns.
        assert bus._password == "from-env-secret"

    def test_explicit_password_wins_over_env(self, monkeypatch):
        """An explicit ``password=`` arg must not be overridden by env."""
        captured: dict = {}

        class _FakeConn:
            autocommit = False

        def fake_connect(dsn, *, password):
            captured["password"] = password
            return _FakeConn()

        monkeypatch.setenv("DB_PASSWORD", "from-env-secret")
        import psycopg2

        monkeypatch.setattr(psycopg2, "connect", fake_connect)

        bus = PgEventBus(password="explicit-pw")
        assert bus.pg_available is True
        assert captured["password"] == "explicit-pw"


# ── Cross-domain cache ──────────────────────────────────────────────


class TestCrossDomainCache:
    def test_publish_and_get_cached(self):
        bus = PgEventBus(enable_pg=False)
        bus.publish_cross_domain("economics_regime", "economics", {"hawkish_prob": 0.7})

        result = bus.get_cached_signal("economics_regime", "economics")
        assert result is not None
        assert result["hawkish_prob"] == 0.7

    def test_cache_miss(self):
        bus = PgEventBus(enable_pg=False)
        assert bus.get_cached_signal("nonexistent", "crypto") is None

    def test_cache_staleness(self):
        bus = PgEventBus(enable_pg=False)
        bus.publish_cross_domain("test", "crypto", {"val": 1})
        # Simulate stale entry
        bus._cross_domain_cache[("test", "crypto")] = (
            time.monotonic() - 600,  # 10 min ago
            {"val": 1},
        )
        assert bus.get_cached_signal("test", "crypto", max_age_seconds=300) is None

    def test_cache_fresh(self):
        bus = PgEventBus(enable_pg=False)
        bus.publish_cross_domain("test", "crypto", {"val": 1})
        assert bus.get_cached_signal("test", "crypto", max_age_seconds=300) is not None


# ── PG persistence (mocked) ────────────────────────────────────────


class TestPgPersistence:
    def _make_bus_with_mock_conn(self):
        bus = PgEventBus(enable_pg=False)
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = (42,)
        mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        bus._publisher_conn = mock_conn
        bus._reader_conn = mock_conn  # Notify handler reads via _reader_conn
        bus._pg_available = True
        return bus, mock_conn, mock_cursor

    def test_persist_inserts(self):
        bus, conn, cursor = self._make_bus_with_mock_conn()
        event_id = bus._persist_event("settlement", "settlement", "crypto", {"test": 1})
        assert event_id == 42
        cursor.execute.assert_called_once()
        sql = cursor.execute.call_args[0][0]
        assert "INSERT INTO sibyl_events" in sql

    def test_persist_returns_none_when_unavailable(self):
        bus = PgEventBus(enable_pg=False)
        result = bus._persist_event("settlement", "settlement", "crypto", {})
        assert result is None

    def test_publish_persists_settlement(self):
        bus, conn, cursor = self._make_bus_with_mock_conn()
        event = SettlementEvent(
            contract_id="C001",
            predicted_prob=0.6,
            outcome=True,
            realized_pnl_cents=200,
            side="yes",
            domain="crypto",
            settled_at=datetime.now(UTC),
        )
        bus.publish(event)
        cursor.execute.assert_called_once()

    def test_persist_degrades_on_error(self):
        bus, conn, cursor = self._make_bus_with_mock_conn()
        import psycopg2

        cursor.execute.side_effect = psycopg2.OperationalError("down")
        result = bus._persist_event("settlement", "settlement", "crypto", {})
        assert result is None
        assert bus._pg_available is False


# ── Notify handler ──────────────────────────────────────────────────


class TestNotifyHandler:
    def test_on_notify_settlement(self):
        bus, conn, cursor = TestPgPersistence._make_bus_with_mock_conn(None)
        # Setup: subscriber
        sub = MagicMock()
        sub.on_settlement = MagicMock()
        bus.subscribe(sub)

        # Simulate a notification from another producer
        payload = _serialize_settlement(
            SettlementEvent(
                contract_id="C001",
                predicted_prob=0.6,
                outcome=True,
                realized_pnl_cents=200,
                side="yes",
                domain="crypto",
                settled_at=datetime.now(UTC),
            )
        )
        cursor.fetchone.return_value = (payload, "other-producer:999")

        meta_json = '{"id": 1, "event_type": "settlement", "domain": "crypto"}'
        bus._on_notify("sibyl_settlement", meta_json)

        # Should have delivered to subscriber
        sub.on_settlement.assert_called_once()

    def test_on_notify_skips_self(self):
        bus, conn, cursor = TestPgPersistence._make_bus_with_mock_conn(None)
        sub = MagicMock()
        sub.on_settlement = MagicMock()
        bus.subscribe(sub)

        # Same producer_id as bus
        cursor.fetchone.return_value = ({}, bus._producer_id)
        meta_json = '{"id": 1, "event_type": "settlement", "domain": "crypto"}'
        bus._on_notify("sibyl_settlement", meta_json)

        # Should NOT deliver (self-originated)
        sub.on_settlement.assert_not_called()

    def test_on_notify_cross_domain_caches(self):
        bus, conn, cursor = TestPgPersistence._make_bus_with_mock_conn(None)
        cursor.fetchone.return_value = (
            {"hawkish_prob": 0.7},
            "other-producer:999",
        )
        meta_json = '{"id": 1, "event_type": "economics_regime", "domain": "economics"}'
        bus._on_notify("sibyl_cross_domain", meta_json)

        result = bus.get_cached_signal("economics_regime", "economics")
        assert result is not None
        assert result["hawkish_prob"] == 0.7


# ── _PgListener ─────────────────────────────────────────────────────


class TestPgListener:
    def test_stop_sets_event(self):
        from sibyl.learning.pg_event_bus import _PgListener

        mock_conn = MagicMock()
        listener = _PgListener(
            conn=mock_conn,
            channels=["sibyl_settlement"],
            on_notify=MagicMock(),
        )
        listener.stop()
        assert listener._stop_event.is_set()
