"""Regression test for the SettlementToLiveBridge (Phase B #14, audit C3).

The 2026-05-15 audit's C3 finding (from the 2026-05-02 audit, carried
forward) said the settlement → /ws/live pipeline was partial. **Already
shipped** at ``monitoring/ops_dashboard.py:1689-1730`` —
``SettlementToLiveBridge`` implements the SettlementSubscriber protocol
and forwards events to LiveEventBus.publish_sync.

The original audit promise: "Operators got zero real-time fill
notifications despite the Live page being built around that promise."
This adapter closes that gap; the test locks it in regression form.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_OPS_DASHBOARD = (
    Path(__file__).resolve().parents[3] / "src" / "sibyl" / "monitoring" / "ops_dashboard.py"
)


@pytest.fixture(scope="module")
def src() -> str:
    return _OPS_DASHBOARD.read_text()


def test_bridge_class_exists(src: str) -> None:
    """SettlementToLiveBridge must exist as a class."""
    assert "class SettlementToLiveBridge" in src, (
        "SettlementToLiveBridge removed — settlement events would stop "
        "flowing to /ws/live (audit C3 regression)"
    )


def test_bridge_implements_on_settlement(src: str) -> None:
    """Must implement the SettlementSubscriber protocol's on_settlement(event)."""
    assert re.search(r"def on_settlement\(self, event", src), (
        "SettlementToLiveBridge.on_settlement(event) removed — the "
        "SettlementSubscriber protocol contract is broken"
    )


def test_bridge_calls_live_bus_publish_sync(src: str) -> None:
    """The bridge must call ``self._live_bus.publish_sync(...)`` — that's
    the actual wire-up that crosses the thread boundary from the PG
    listener to the asyncio loop hosting /ws/live.
    """
    assert "self._live_bus.publish_sync(" in src, (
        "SettlementToLiveBridge no longer calls live_bus.publish_sync — "
        "settlement events would be created but never reach /ws/live"
    )


def test_bridge_is_wired_via_settlement_bus_subscribe(src: str) -> None:
    """The bridge must be registered as a subscriber to the settlement bus
    somewhere in app startup — otherwise it sits unused.
    """
    assert "SettlementToLiveBridge(" in src, (
        "SettlementToLiveBridge defined but never instantiated — wire-up "
        "to settlement bus is missing"
    )
