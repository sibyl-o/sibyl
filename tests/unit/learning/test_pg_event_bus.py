"""Tests for PgEventBus — in-memory fallback and serialization."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime, timedelta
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

    def test_trace_id_roundtrip(self):
        """Audit R-P1-1: trace_id survives the serialize → PG → deserialize loop."""
        event = SettlementEvent(
            contract_id="KXBTC-26MAR-UP",
            predicted_prob=0.72,
            outcome=True,
            realized_pnl_cents=350,
            side="yes",
            domain="crypto",
            settled_at=datetime(2026, 3, 26, 12, 0, tzinfo=UTC),
            trace_id="34393f90511d",
        )
        payload = _serialize_settlement(event)
        assert payload["trace_id"] == "34393f90511d"
        restored = _deserialize_settlement(payload)
        assert restored.trace_id == "34393f90511d"

    def test_bracket_geometry_roundtrip(self):
        """Scalar-bracket geometry must survive the cross-process PG loop — else
        the bracket remediation is silently undone on gmk (PgEventBus is live)."""
        event = SettlementEvent(
            contract_id="KXETH-26JUN0213-B2080",
            predicted_prob=0.11,
            outcome=False,
            realized_pnl_cents=0,
            side="yes",
            domain="crypto",
            settled_at=datetime(2026, 6, 2, 21, 0, tzinfo=UTC),
            strike_type="between",
            floor_strike=2070.0,
            cap_strike=2089.99,
        )
        payload = _serialize_settlement(event)
        assert payload["strike_type"] == "between"
        assert payload["floor_strike"] == 2070.0
        assert payload["cap_strike"] == 2089.99
        restored = _deserialize_settlement(payload)
        assert restored.strike_type == "between"
        assert restored.floor_strike == 2070.0
        assert restored.cap_strike == 2089.99

    def test_quantity_roundtrip_and_omitted_when_none(self):
        """WS-3: the fee input must survive the cross-process PG loop (the
        strike_type trap — silently stripping it re-opens the cost_cents-NULL
        hole), and forecast/record-only events stay compact without the key."""
        event = SettlementEvent(
            contract_id="KXMLBGAME-26AUG05-SEA",
            predicted_prob=0.6,
            outcome=True,
            realized_pnl_cents=400,
            side="yes",
            domain="mlb",
            settled_at=datetime(2026, 8, 5, 12, 0, tzinfo=UTC),
            quantity=25,
        )
        payload = _serialize_settlement(event)
        assert payload["quantity"] == 25
        assert _deserialize_settlement(payload).quantity == 25

        bare = SettlementEvent(
            contract_id="C001",
            predicted_prob=0.5,
            outcome=True,
            realized_pnl_cents=0,
            side="yes",
            domain="test",
            settled_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        bare_payload = _serialize_settlement(bare)
        assert "quantity" not in bare_payload
        assert _deserialize_settlement(bare_payload).quantity is None

    def test_bracket_geometry_omitted_when_none(self):
        """Threshold events stay compact — no bracket keys."""
        event = SettlementEvent(
            contract_id="C001",
            predicted_prob=0.5,
            outcome=True,
            realized_pnl_cents=0,
            side="yes",
            domain="test",
            settled_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        payload = _serialize_settlement(event)
        assert "strike_type" not in payload
        assert "floor_strike" not in payload
        assert "cap_strike" not in payload
        # absent keys → None on the restored event
        restored = _deserialize_settlement(payload)
        assert restored.strike_type is None
        assert restored.floor_strike is None

    def test_trace_id_omitted_when_none(self):
        """Don't bloat the payload with explicit nulls — drop the key."""
        event = SettlementEvent(
            contract_id="C001",
            predicted_prob=0.5,
            outcome=True,
            realized_pnl_cents=0,
            side="yes",
            domain="test",
            settled_at=datetime(2026, 1, 1, tzinfo=UTC),
            # trace_id defaults to None
        )
        payload = _serialize_settlement(event)
        assert "trace_id" not in payload

    def test_deserialize_legacy_payload_without_trace_id(self):
        """Legacy sibyl_events rows (pre-R-P1-1) lack trace_id; default to None."""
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
        assert event.trace_id is None

    def test_side_known_false_roundtrips(self):
        """MEDIUM-3: side_known=False survives serialize → PG → deserialize."""
        event = SettlementEvent(
            contract_id="C001",
            predicted_prob=0.5,
            outcome=False,
            realized_pnl_cents=-5000,
            side="",
            domain="mlb",
            settled_at=datetime(2026, 5, 30, tzinfo=UTC),
            side_known=False,
        )
        payload = _serialize_settlement(event)
        assert payload["side_known"] is False
        assert _deserialize_settlement(payload).side_known is False

    def test_side_known_true_omitted_from_payload(self):
        """The common case (True) stays out of the payload to keep it compact."""
        event = SettlementEvent(
            contract_id="C001",
            predicted_prob=0.5,
            outcome=True,
            realized_pnl_cents=0,
            side="yes",
            domain="test",
            settled_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        payload = _serialize_settlement(event)
        assert "side_known" not in payload

    def test_deserialize_legacy_payload_defaults_side_known_true(self):
        payload = {
            "contract_id": "C001",
            "predicted_prob": 0.5,
            "outcome": True,
            "realized_pnl_cents": 0,
            "side": "yes",
            "domain": "test",
            "settled_at": "2026-03-26T12:00:00+00:00",
        }
        assert _deserialize_settlement(payload).side_known is True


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
        # The failed persist spawned the reconnect daemon — stop it so it
        # doesn't outlive the test (#1815 leak guard names offenders).
        bus.stop()

    def test_publish_kill_switch_writes_to_sibyl_events(self):
        """Closes audit R-P0-1 / postmortem P1 §7 at the bus layer.

        Verifies the kill-switch trip lands as channel="kill_switch",
        event_type="trip" with the expected payload shape. The
        ``KillSwitch._trigger`` integration test in
        tests/integration/risk/test_kill_switch_recovery.py covers the
        call site; this test pins the persistence contract.
        """
        bus, conn, cursor = self._make_bus_with_mock_conn()
        bus.publish_kill_switch(
            reason="daily_loss",
            value=0.15,
            threshold=0.10,
            equity_at_trigger_cents=85_000,
            peak_equity_cents=100_000,
            positions_open=3,
            orders_open=1,
            domain="crypto",
            trace_id="abc123def456",
        )
        cursor.execute.assert_called_once()
        sql, params = cursor.execute.call_args[0]
        assert "INSERT INTO sibyl_events" in sql
        # (channel, event_type, domain, payload_json, producer_id)
        assert params[0] == "kill_switch"
        assert params[1] == "trip"
        assert params[2] == "crypto"
        # payload was wrapped in psycopg2.extras.Json — its .adapted holds the dict
        payload = params[3].adapted
        assert payload["reason"] == "daily_loss"
        assert payload["value"] == 0.15
        assert payload["threshold"] == 0.10
        assert payload["equity_at_trigger_cents"] == 85_000
        assert payload["peak_equity_cents"] == 100_000
        assert payload["positions_open"] == 3
        assert payload["orders_open"] == 1
        assert payload["trace_id"] == "abc123def456"

    def test_publish_kill_switch_omits_trace_id_when_absent(self):
        """trace_id is optional — None during teardown / restart paths."""
        bus, conn, cursor = self._make_bus_with_mock_conn()
        bus.publish_kill_switch(
            reason="manual",
            value=0.0,
            threshold=0.0,
            equity_at_trigger_cents=100_000,
            peak_equity_cents=100_000,
            domain=None,
        )
        cursor.execute.assert_called_once()
        params = cursor.execute.call_args[0][1]
        payload = params[3].adapted
        assert "trace_id" not in payload
        assert params[2] is None  # domain

    def test_publish_risk_breach_position_limits_writes_to_sibyl_events(self):
        """Audit R-RISK-1 — position-limits trip persists with channel=
        risk_breach, event_type=position_limits, full layer/reason payload."""
        bus, conn, cursor = self._make_bus_with_mock_conn()
        bus.publish_risk_breach(
            gate="position_limits",
            layer="single_position",
            reason="size_exceeds_5pct_bankroll",
            contract_id="KXNHLGAME-26MAY15-CHI",
            value=0.07,
            threshold=0.05,
            domain="nhl",
            trace_id="trace_xyz789",
        )
        cursor.execute.assert_called_once()
        sql, params = cursor.execute.call_args[0]
        assert "INSERT INTO sibyl_events" in sql
        assert params[0] == "risk_breach"
        assert params[1] == "position_limits"
        assert params[2] == "nhl"
        payload = params[3].adapted
        assert payload["gate"] == "position_limits"
        assert payload["layer"] == "single_position"
        assert payload["reason"] == "size_exceeds_5pct_bankroll"
        assert payload["contract_id"] == "KXNHLGAME-26MAY15-CHI"
        assert payload["value"] == 0.07
        assert payload["threshold"] == 0.05
        assert payload["trace_id"] == "trace_xyz789"

    def test_publish_risk_breach_cvar_minimal_payload(self):
        """The contract_id/value/threshold fields are optional — CVaR trips
        from background refits don't have a concrete signal yet."""
        bus, conn, cursor = self._make_bus_with_mock_conn()
        bus.publish_risk_breach(
            gate="cvar",
            layer="extreme_tail_risk",
            reason="GPD shape >= 1.0",
        )
        cursor.execute.assert_called_once()
        sql, params = cursor.execute.call_args[0]
        assert params[0] == "risk_breach"
        assert params[1] == "cvar"
        assert params[2] is None
        payload = params[3].adapted
        assert payload["gate"] == "cvar"
        assert payload["layer"] == "extreme_tail_risk"
        assert "contract_id" not in payload
        assert "value" not in payload
        assert "threshold" not in payload
        assert "trace_id" not in payload


# ── Reconnect + ordering — production stability surface ──────────────


class TestReconnectAndOrdering:
    """Locks the substrate the flywheel depends on:
    - Mid-publish PG failure must not drop local delivery (in-memory
      bus is the at-least-once safety net).
    - After a failed persist, _schedule_reconnect must fire so PG comes
      back when the outage ends.
    - Within a single producer instance, subscribers receive events in
      publish order (the local bus is sequential by design).
    - replay_since orders by id ASC so cross-process replay preserves
      origination order.
    """

    def _bus_with_mock_conn(self):
        bus = PgEventBus(enable_pg=False)
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchone.return_value = (42,)
        mock_conn.cursor.return_value.__enter__ = lambda s: mock_cursor
        mock_conn.cursor.return_value.__exit__ = MagicMock(return_value=False)
        bus._publisher_conn = mock_conn
        bus._reader_conn = mock_conn
        bus._pg_available = True
        return bus, mock_conn, mock_cursor

    def _settlement(self, contract_id: str, pnl_cents: int = 100):
        return SettlementEvent(
            contract_id=contract_id,
            predicted_prob=0.6,
            outcome=True,
            realized_pnl_cents=pnl_cents,
            side="yes",
            domain="crypto",
            settled_at=datetime.now(UTC),
        )

    def test_publish_delivers_locally_when_persist_fails(self):
        # Critical invariant: the in-memory bus must remain the safety
        # net. If publish() swallowed events on PG failure, settlement
        # subscribers would silently miss losses during an outage.
        bus, _, cursor = self._bus_with_mock_conn()
        import psycopg2

        cursor.execute.side_effect = psycopg2.OperationalError("down")

        sub = MagicMock()
        sub.on_settlement = MagicMock()
        bus.subscribe(sub)

        bus.publish(self._settlement("C001"))

        sub.on_settlement.assert_called_once()
        assert bus._pg_available is False
        # The failed persist spawned the reconnect daemon — stop it so it
        # doesn't outlive the test (#1815 leak guard names offenders).
        bus.stop()

    def test_persist_failure_schedules_reconnect_thread(self):
        bus, _, cursor = self._bus_with_mock_conn()
        import psycopg2

        cursor.execute.side_effect = psycopg2.OperationalError("down")
        # Sanity: no reconnect thread before the failure.
        assert bus._reconnect_thread is None

        bus._persist_event("settlement", "settlement", "crypto", {"x": 1})

        # _schedule_reconnect spawns a daemon thread; the bus stops it
        # on stop(). Verify it was started.
        assert bus._reconnect_thread is not None
        assert bus._reconnect_thread.is_alive()
        # Cleanup through the real API so the daemon doesn't outlive the
        # test (a bare flag-poke left a ≤30s zombie pre-#1815).
        bus.stop()

    def test_local_subscribers_receive_in_publish_order(self):
        # The in-memory bus is sequential, so ordering within one
        # producer is straightforward — but pin it so a future
        # async-ification doesn't silently reorder.
        bus, _, _ = self._bus_with_mock_conn()
        received: list[str] = []

        class _Recorder:
            def on_settlement(self, event):
                received.append(event.contract_id)

        bus.subscribe(_Recorder())
        for cid in ("C001", "C002", "C003", "C004", "C005"):
            bus.publish(self._settlement(cid))

        assert received == ["C001", "C002", "C003", "C004", "C005"]

    def test_local_delivery_continues_after_persist_starts_failing(self):
        # First two publishes succeed; persist starts failing on the
        # third. All five must reach the subscriber regardless.
        bus, _, cursor = self._bus_with_mock_conn()
        import psycopg2

        sentinel: list[str] = []

        class _Recorder:
            def on_settlement(self, event):
                sentinel.append(event.contract_id)

        bus.subscribe(_Recorder())

        # First two: clean.
        bus.publish(self._settlement("C001"))
        bus.publish(self._settlement("C002"))

        # PG goes down for the rest.
        cursor.execute.side_effect = psycopg2.OperationalError("down")
        bus.publish(self._settlement("C003"))
        bus.publish(self._settlement("C004"))
        bus.publish(self._settlement("C005"))

        assert sentinel == ["C001", "C002", "C003", "C004", "C005"]
        assert bus._pg_available is False
        bus.stop()

    def test_replay_orders_by_id_ascending(self):
        # Cross-process ordering guarantee: PgEventBus.replay_since reads
        # ORDER BY id ASC so subscribers replaying after a restart see
        # the same origination order as the original producers.
        bus, _, cursor = self._bus_with_mock_conn()
        # Mock fetchall to return three settlement payloads in id order.
        # The SQL is ORDER BY id ASC; the cursor mock just returns what
        # we hand it, so the test verifies the function preserves that
        # order through deserialization.
        events_in = [
            self._settlement("C001", 10),
            self._settlement("C002", 20),
            self._settlement("C003", 30),
        ]
        cursor.fetchall.return_value = [(_serialize_settlement(e), e.domain) for e in events_in]

        out = bus.replay_since(datetime.now(UTC) - timedelta(hours=1), "settlement")

        assert [e.contract_id for e in out] == ["C001", "C002", "C003"]
        assert [e.realized_pnl_cents for e in out] == [10, 20, 30]
        # Verify ORDER BY id ASC in SQL — locks the cross-process
        # ordering contract at the query level.
        sql = cursor.execute.call_args[0][0]
        assert "ORDER BY id ASC" in sql

    def test_stop_halts_reconnect_loop_promptly(self):
        # stop() must make the reconnect daemon exit PROMPTLY, not after its
        # current 30s backoff expires. The pre-#1815 loop slept FIRST and
        # checked the stop flag SECOND, so a stopped bus zombied for up to
        # 30s — and a leaked one retried forever, spraying `--- Logging
        # error ---` blocks into pytest's closed streams. Asserting the
        # thread is actually dead (not just that a flag flipped) is the
        # point: the flag was set and never promptly consumed.
        bus, _, cursor = self._bus_with_mock_conn()
        import psycopg2

        cursor.execute.side_effect = psycopg2.OperationalError("down")
        bus._persist_event("settlement", "settlement", "crypto", {"x": 1})
        thread = bus._reconnect_thread
        assert thread is not None
        assert thread.is_alive()

        bus.stop()
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        # stop() itself joins the (immediately-woken) daemon, so a returned
        # stop() means a quiesced bus — the production caller gets the same
        # guarantee this test previously had to construct by hand.
        assert bus._reconnect_thread is None

    def test_schedule_reconnect_after_stop_spawns_nothing(self):
        # stop() is terminal: a persist failure that races stop() and calls
        # _schedule_reconnect afterwards must not spawn even a short-lived
        # thread on the dead bus — "stopped" is checked at the spawn site,
        # not left to the new thread's first wait().
        bus, _, _ = self._bus_with_mock_conn()
        bus.stop()

        bus._schedule_reconnect()

        assert bus._reconnect_thread is None

    def test_reconnect_success_racing_stop_is_rolled_back(self, caplog):
        # stop() landing between the backoff timeout and _try_connect()'s
        # success must NOT resurrect the bus: no "reconnected" declaration,
        # no _pg_available=True, and the connection the racing connect just
        # installed gets closed. (The cheap end of the connect-vs-stop race;
        # full stop-vs-mid-connect serialization is a follow-up.)
        bus, _, _ = self._bus_with_mock_conn()

        class _StopLandsDuringConnect:
            """Event double: the first backoff times out (False), and stop()
            'lands' while the subsequent _try_connect() is executing, so
            is_set() reads True from then on."""

            def __init__(self):
                self.wait_calls = 0

            def wait(self, timeout=None):
                self.wait_calls += 1
                return self.wait_calls > 1

            def is_set(self):
                return self.wait_calls >= 1

            def set(self):
                pass

        bus._stop_event = _StopLandsDuringConnect()
        sentinel_conn = MagicMock()

        def _connect_installs_then_succeeds():
            bus._publisher_conn = sentinel_conn
            bus._pg_available = True
            return True

        bus._try_connect = _connect_installs_then_succeeds

        bus._reconnect_thread = None
        bus._schedule_reconnect()
        # The rollback's stop() clears bus._reconnect_thread from INSIDE the
        # daemon, so reading it here races that cleanup — poll the terminal
        # observable (the installed connection getting closed) instead.
        import time as _time

        deadline = _time.monotonic() + 2.0
        while _time.monotonic() < deadline and not sentinel_conn.close.called:
            _time.sleep(0.01)

        assert bus._pg_available is False
        sentinel_conn.close.assert_called_once()
        assert "reconnected" not in caplog.text
        assert bus._reconnect_thread is None


# ── Lifecycle-lock serialization (#1823) ────────────────────────────


class TestLifecycleLockSerialization:
    """#1823 — stop() must serialize against a MID-FLIGHT _try_connect via
    two-phase publication under a lifecycle lock, and _schedule_reconnect's
    stopped-check + alive-check + spawn must be atomic (no double-spawn).
    """

    def test_stop_during_blocked_connect_closes_and_never_publishes(self, monkeypatch):
        # stop() lands while _try_connect is still inside the blocking
        # psycopg2.connect. The connection that connect eventually returns
        # must be CLOSED and never published — pre-#1823 the post-connect
        # assignments raced stop()'s closes, so the fresh connection was
        # installed on the dead bus (leaked) and _pg_available flipped
        # back to True after stop() had set it False.
        bus = PgEventBus(dsn="host=test", password="pw", enable_pg=False)

        connect_entered = threading.Event()
        release_connect = threading.Event()
        conn_mock = MagicMock()

        def blocking_connect(dsn, *, password):
            connect_entered.set()
            assert release_connect.wait(timeout=5.0), "test orchestration stalled"
            return conn_mock

        import psycopg2

        monkeypatch.setattr(psycopg2, "connect", blocking_connect)

        result: list[bool] = []
        connector = threading.Thread(target=lambda: result.append(bus._try_connect()))
        connector.start()
        try:
            assert connect_entered.wait(timeout=5.0)
            bus.stop()  # lands while the connect is still blocked
            release_connect.set()
            connector.join(timeout=5.0)
            assert not connector.is_alive()

            assert result == [False]
            conn_mock.close.assert_called_once()
            assert bus._publisher_conn is None
            assert bus.pg_available is False
        finally:
            release_connect.set()
            connector.join(timeout=5.0)
            bus.stop()

    def test_try_connect_on_already_stopped_bus_never_dials(self, monkeypatch):
        # stop() is terminal: a _try_connect that starts AFTER stop() must
        # refuse before even opening a socket — connecting on a dead bus
        # just manufactures a connection for the teardown race to leak.
        bus = PgEventBus(dsn="host=test", password="pw", enable_pg=False)
        bus.stop()

        dialed: list[int] = []

        def counting_connect(dsn, *, password):
            dialed.append(1)
            return MagicMock()

        import psycopg2

        monkeypatch.setattr(psycopg2, "connect", counting_connect)

        assert bus._try_connect() is False
        assert dialed == []
        assert bus._publisher_conn is None
        assert bus.pg_available is False

    def test_concurrent_schedule_reconnect_spawns_exactly_one_thread(self, monkeypatch):
        # Two persist failures racing into _schedule_reconnect must spawn
        # ONE daemon, not two. Pre-#1823 TOCTOU: both racers pass the
        # alive-check before either assigns _reconnect_thread. The fake
        # Thread class barriers inside __init__ — which sits exactly in
        # that check→assign window — so on unfixed code both racers
        # deterministically meet there (2 constructions), while under the
        # lifecycle lock only one racer can ever reach the constructor
        # (the other blocks on the lock, then sees the live thread).
        bus = PgEventBus(enable_pg=False)

        real_thread = threading.Thread  # racers must be REAL threads
        window_barrier = threading.Barrier(2, timeout=0.2)
        constructed: list[object] = []

        class FakeThread:
            def __init__(self, *, target=None, daemon=None, name=None):
                constructed.append(self)
                self.name = name
                self._started = False
                try:
                    # Meet the other racer inside the TOCTOU window. On
                    # fixed code the other racer is lock-blocked and never
                    # arrives — the 0.2s timeout breaks the barrier and
                    # this (sole) constructor proceeds.
                    window_barrier.wait()
                except threading.BrokenBarrierError:
                    pass

            def start(self):
                self._started = True

            def is_alive(self):
                return self._started

            def join(self, timeout=None):
                pass

        ready = threading.Barrier(2, timeout=5.0)

        def racer():
            ready.wait()
            bus._schedule_reconnect()

        racer_1 = real_thread(target=racer)
        racer_2 = real_thread(target=racer)
        monkeypatch.setattr(threading, "Thread", FakeThread)
        try:
            racer_1.start()
            racer_2.start()
            racer_1.join(timeout=5.0)
            racer_2.join(timeout=5.0)
            assert not racer_1.is_alive() and not racer_2.is_alive()

            assert len(constructed) == 1
            assert sum(1 for th in constructed if th._started) == 1  # type: ignore[attr-defined]
        finally:
            monkeypatch.undo()
            bus.stop()

    def test_stop_teardown_runs_outside_lifecycle_lock(self):
        # #1823 panel BLOCKER — stop() must NOT hold _lifecycle_lock across
        # blocking teardown (listener.stop() + conn.close()). The re-entry
        # hazard is real: _PgListener.run calls _on_notify on its own thread,
        # _on_notify -> _local_bus.publish runs subscribers synchronously,
        # a subscriber's derived publish that fails persist reaches
        # _schedule_reconnect, which takes _lifecycle_lock. If stop() holds
        # the lock across a stalled close, that whole notify path stalls
        # behind it. The listener double here needs the lock from inside
        # its stop() — exactly what a teardown-concurrent notify path needs.
        bus = PgEventBus(enable_pg=False)
        acquired: list[bool] = []

        class _LockNeedingListener:
            def stop(self_inner):
                got = bus._lifecycle_lock.acquire(timeout=1.0)
                acquired.append(got)
                if got:
                    bus._lifecycle_lock.release()

        bus._listener = _LockNeedingListener()  # type: ignore[assignment]
        bus.stop()

        assert acquired == [True], (
            "listener teardown ran while stop() still held _lifecycle_lock "
            "— the notify->persist-fail->_schedule_reconnect path would stall"
        )
        assert bus._listener is None

    def test_schedule_reconnect_not_blocked_by_stalled_close(self):
        # The pinned observable form of the same BLOCKER: while stop() is
        # stalled inside a blocking publisher-conn close(), a concurrent
        # _schedule_reconnect (a persist failure racing the teardown) must
        # complete within a tight bound instead of queueing behind the
        # teardown on _lifecycle_lock.
        bus = PgEventBus(enable_pg=False)
        close_entered = threading.Event()
        release_close = threading.Event()

        class _BlockingCloseConn:
            def close(self_inner):
                close_entered.set()
                release_close.wait(timeout=5.0)

        bus._publisher_conn = _BlockingCloseConn()
        bus._pg_available = True

        stopper = threading.Thread(target=bus.stop)
        stopper.start()
        try:
            assert close_entered.wait(timeout=5.0), "stop() never reached close()"

            done = threading.Event()

            def _racer():
                bus._schedule_reconnect()
                done.set()

            racer = threading.Thread(target=_racer, daemon=True)
            racer.start()
            assert done.wait(timeout=1.0), (
                "_schedule_reconnect stalled behind stop()'s blocking teardown"
            )
            # Stopped bus: the locked stopped-check refused the spawn.
            assert bus._reconnect_thread is None
        finally:
            release_close.set()
            stopper.join(timeout=5.0)
            assert not stopper.is_alive()
            bus.stop()

    def test_stale_conn_persist_failure_does_not_clobber_fresh_conn(self):
        # #1823 panel (4-leg majority) — the degrade path gains connection
        # identity. A persist that captured old conn A and fails AFTER the
        # reconnect daemon published fresh conn B + _pg_available=True must
        # NOT clobber the fresh True (and must not spawn a reconnect for a
        # conn that is no longer current).
        bus = PgEventBus(enable_pg=False)
        import psycopg2

        conn_b = MagicMock()  # the fresh conn a reconnect just published

        conn_a = MagicMock()  # the stale conn this persist captured
        cursor_a = MagicMock()
        conn_a.cursor.return_value.__enter__ = lambda s: cursor_a
        conn_a.cursor.return_value.__exit__ = MagicMock(return_value=False)

        def _reconnect_lands_then_a_fails(*args, **kwargs):
            # Interleave: the daemon's phase-2 publish lands between A's
            # capture and A's failure.
            bus._publisher_conn = conn_b
            bus._pg_available = True
            raise psycopg2.OperationalError("stale socket")

        cursor_a.execute.side_effect = _reconnect_lands_then_a_fails

        bus._publisher_conn = conn_a
        bus._pg_available = True

        assert bus._persist_event("settlement", "settlement", "crypto", {"x": 1}) is None
        assert bus._pg_available is True, "stale conn's failure clobbered the fresh reconnect"
        assert bus._publisher_conn is conn_b
        assert bus._reconnect_thread is None

        # ...while a failure on the CURRENT conn (B) still degrades.
        cursor_b = MagicMock()
        conn_b.cursor.return_value.__enter__ = lambda s: cursor_b
        conn_b.cursor.return_value.__exit__ = MagicMock(return_value=False)
        cursor_b.execute.side_effect = psycopg2.OperationalError("down")

        assert bus._persist_event("settlement", "settlement", "crypto", {"x": 2}) is None
        assert bus._pg_available is False
        bus.stop()

    def test_try_connect_closes_displaced_publisher_conn(self, monkeypatch):
        # #1823 panel (OpenAI HIGH) — phase-2 publish over an EXISTING
        # publisher conn must swap-and-close the displaced one, not leak it.
        # (Reachable when a reconnect succeeds while a previous — possibly
        # half-dead — connection is still installed.)
        bus = PgEventBus(dsn="host=test", password="pw", enable_pg=False)
        old_conn = MagicMock()
        bus._publisher_conn = old_conn
        bus._pg_available = True

        fresh = MagicMock()
        import psycopg2

        monkeypatch.setattr(psycopg2, "connect", lambda dsn, *, password: fresh)

        assert bus._try_connect() is True
        assert bus._publisher_conn is fresh
        old_conn.close.assert_called_once()
        assert bus.pg_available is True
        bus.stop()
        fresh.close.assert_called_once()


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


def test_publish_data_quality_halt_persists_to_data_quality_channel():
    """The halt-toggle wrapper routes to sibyl_events on channel='data_quality'."""
    from sibyl.learning.pg_event_bus import PgEventBus

    bus = PgEventBus(enable_pg=False)
    calls: list[tuple] = []
    bus._persist_event = lambda channel, event_type, domain, payload: calls.append(  # type: ignore[method-assign]
        (channel, event_type, domain, payload)
    )
    bus.publish_data_quality_halt(
        domain="equities",
        env="paper",
        event_type="halt_started",
        extra={"reason": "bad feed", "expires_at": "2026-06-15T06:00:00+00:00"},
    )
    assert len(calls) == 1
    channel, event_type, domain, payload = calls[0]
    assert channel == "data_quality"
    assert event_type == "halt_started"
    assert domain == "equities"
    assert payload["env"] == "paper" and payload["reason"] == "bad feed"
