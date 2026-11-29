"""Tests for monitoring/feed_health.py — the market-data feed-outage detector."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.monitoring.feed_health import (
    CLASS_OK,
    CLASS_OUTAGE,
    CLASS_PARTIAL,
    STATE_GREEN,
    STATE_RED,
    STATE_YELLOW,
    FeedHealthMonitor,
    classify_cycle,
)


class _FakeNotifier:
    """Records notify() calls instead of hitting the network."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def notify(self, *, event_type, message, details, severity):  # type: ignore[no-untyped-def]
        self.calls.append(
            {
                "event_type": event_type,
                "message": message,
                "details": details,
                "severity": severity,
            }
        )
        return True


# ---------------------------------------------------------------------------
# Pure classifier
# ---------------------------------------------------------------------------


class TestClassifyCycle:
    def test_full_response_is_ok(self) -> None:
        r = classify_cycle(300, 300)
        assert r.classification == CLASS_OK
        assert r.is_outage is False
        assert r.should_write_data is True

    def test_single_bad_symbol_is_tolerated(self) -> None:
        # 9/10 returned — one delisted ticker must NOT trip an outage.
        r = classify_cycle(10, 9)
        assert r.classification == CLASS_PARTIAL
        assert r.is_outage is False
        assert r.should_write_data is True

    def test_zero_received_is_outage(self) -> None:
        r = classify_cycle(300, 0)
        assert r.classification == CLASS_OUTAGE
        assert r.is_outage is True
        # Critical: must NOT write empty data on a total outage.
        assert r.should_write_data is False

    def test_near_total_failure_is_outage(self) -> None:
        # 1/300 = 0.3% < 10% floor → still an outage (feed is effectively down).
        r = classify_cycle(300, 1)
        assert r.classification == CLASS_OUTAGE
        assert r.should_write_data is False

    def test_at_outage_floor_is_partial_not_outage(self) -> None:
        # Exactly 10% is the boundary — treated as degraded-but-up.
        r = classify_cycle(300, 30)
        assert r.classification == CLASS_PARTIAL
        assert r.is_outage is False

    def test_empty_universe_is_not_an_outage(self) -> None:
        r = classify_cycle(0, 0)
        assert r.classification == "empty"
        assert r.is_outage is False
        assert r.should_write_data is False


# ---------------------------------------------------------------------------
# Hysteresis state machine + alerting
# ---------------------------------------------------------------------------


class TestMonitorStateMachine:
    def _monitor(self, tmp_path: Path, notifier: _FakeNotifier) -> FeedHealthMonitor:
        return FeedHealthMonitor(
            "alpaca_spot",
            warning_threshold=2,
            critical_threshold=4,
            state_path=tmp_path / "feed_health.json",
            notifier=notifier,
        )

    @pytest.mark.asyncio
    async def test_single_outage_stays_green_no_alert(self, tmp_path: Path) -> None:
        notifier = _FakeNotifier()
        mon = self._monitor(tmp_path, notifier)
        await mon.record_cycle(300, 0)
        # One transient outage must not page.
        assert mon.state == STATE_GREEN
        assert notifier.calls == []

    @pytest.mark.asyncio
    async def test_warning_then_critical_then_recovery(self, tmp_path: Path) -> None:
        notifier = _FakeNotifier()
        mon = self._monitor(tmp_path, notifier)

        await mon.record_cycle(300, 0)  # 1 outage → GREEN, no alert
        await mon.record_cycle(300, 0)  # 2 → YELLOW + warning
        assert mon.state == STATE_YELLOW
        await mon.record_cycle(300, 0)  # 3 → still YELLOW, no new alert
        await mon.record_cycle(300, 0)  # 4 → RED + critical
        assert mon.state == STATE_RED
        assert mon.in_outage is True

        severities = [c["severity"] for c in notifier.calls]
        assert severities == ["warning", "critical"]

        # Recovery fires an info alert and clears the streak.
        await mon.record_cycle(300, 300)
        assert mon.state == STATE_GREEN
        assert mon.status.consecutive_outages == 0
        assert [c["severity"] for c in notifier.calls][-1] == "info"

    @pytest.mark.asyncio
    async def test_partial_resets_outage_streak(self, tmp_path: Path) -> None:
        notifier = _FakeNotifier()
        mon = self._monitor(tmp_path, notifier)
        await mon.record_cycle(300, 0)  # outage streak = 1
        await mon.record_cycle(300, 250)  # partial → feed is up → reset
        assert mon.state == STATE_GREEN
        assert mon.status.consecutive_outages == 0

    @pytest.mark.asyncio
    async def test_writes_health_artifact(self, tmp_path: Path) -> None:
        notifier = _FakeNotifier()
        mon = self._monitor(tmp_path, notifier)
        await mon.record_cycle(300, 0)
        state_file = tmp_path / "feed_health.json"
        assert state_file.exists()
        blob = json.loads(state_file.read_text())
        assert blob["feed_name"] == "alpaca_spot"
        assert blob["last_classification"] == CLASS_OUTAGE
        assert blob["last_received"] == 0
        # read_state_file round-trips
        assert FeedHealthMonitor.read_state_file(state_file) == blob

    @pytest.mark.asyncio
    async def test_empty_universe_does_not_trip_state(self, tmp_path: Path) -> None:
        notifier = _FakeNotifier()
        mon = self._monitor(tmp_path, notifier)
        await mon.record_cycle(300, 0)  # outage streak = 1
        await mon.record_cycle(0, 0)  # empty universe — must not change streak
        assert mon.status.consecutive_outages == 1
        assert mon.state == STATE_GREEN
        assert notifier.calls == []


def test_down_alert_states_what_was_observed_not_a_guessed_cause(tmp_path: Path) -> None:
    """The RED text used to blame the Alpaca data-plan entitlement. The spot client
    sends no `feed` param and the observed failures were rate limits, so the
    alert must report counts and point at the journal, never guess."""
    from sibyl.monitoring.feed_health import STATE_RED, FeedHealthMonitor

    mon = FeedHealthMonitor("alpaca_spot", state_path=tmp_path / "h.json")
    mon._status.consecutive_outages = 4
    mon._status.last_received = 0
    mon._status.last_requested = 300
    msg, severity = mon._compose_alert("yellow", STATE_RED)
    assert severity == "critical"
    assert "4 consecutive outage cycles (0/300 symbols returned a price)" in msg
    lower = msg.lower()
    assert "entitlement" not in lower and "iex" not in lower
    assert "journal" in lower
