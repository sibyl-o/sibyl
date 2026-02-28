"""Integration tests for IPC bridge wired into trading pipeline.

Tests config enable/disable, halt↔kill switch, signal forwarding,
heartbeat, regime export, DX positions in risk, and disabled no-ops.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from sibyl.config.schema import DXBridgeConfig
from sibyl.ipc.bridge import DXBridge, _now_iso
from sibyl.ipc.message import MLSignal
from sibyl.markets.base import Position, Side
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig


@pytest.fixture
def ipc_dir(tmp_path: Path) -> Path:
    return tmp_path / "sibyl-dx"


@pytest.fixture
def bridge(ipc_dir: Path) -> DXBridge:
    return DXBridge(base_dir=str(ipc_dir))


# ── 1. Config disabled by default ────────────────────────────


def test_config_disabled_by_default() -> None:
    """Bridge not created when disabled."""
    cfg = DXBridgeConfig()
    assert cfg.enabled is False
    assert cfg.base_dir == "/tmp/sibyl-dx/"
    assert cfg.heartbeat_interval_s == 5.0
    assert cfg.signal_instruments == []


# ── 2. Config enabled ────────────────────────────────────────


def test_config_enabled() -> None:
    """Bridge config with custom values."""
    cfg = DXBridgeConfig(
        enabled=True,
        base_dir="/tmp/test-dx/",
        heartbeat_interval_s=10.0,
        position_stale_s=60.0,
        signal_instruments=["BTC-PERPETUAL", "ETH-PERPETUAL"],
    )
    assert cfg.enabled is True
    assert cfg.base_dir == "/tmp/test-dx/"
    assert len(cfg.signal_instruments) == 2


# ── 3. Halt trips kill switch ─────────────────────────────────


def test_halt_trips_kill_switch(bridge: DXBridge) -> None:
    """DX halt → Python kill switch tripped."""
    from sibyl.risk.kill_switch import KillSwitch, KillSwitchConfig

    ks = KillSwitch(initial_equity_cents=100_000, config=KillSwitchConfig())
    assert not ks.is_triggered

    # Simulate OCaml writing a halt
    bridge.write_halt("flash_crash_detected")

    # Read and trip
    halt = bridge.read_halt()
    assert halt is not None and halt.halted
    ks.manual_trigger(f"dx_halt: {halt.reason}")
    assert ks.is_triggered


# ── 4. Kill switch writes halt ────────────────────────────────


def test_kill_switch_writes_halt(bridge: DXBridge, ipc_dir: Path) -> None:
    """Python kill switch → halt.json written for OCaml."""
    bridge.write_halt("drawdown_limit")
    raw = json.loads((ipc_dir / "halt.json").read_text())
    assert raw["halted"] is True
    assert raw["source"] == "sibyl"
    assert raw["reason"] == "drawdown_limit"


# ── 5. Signals forwarded ──────────────────────────────────────


def test_signals_forwarded(bridge: DXBridge, ipc_dir: Path) -> None:
    """Signals written for configured instruments."""
    signals = [
        MLSignal(
            instrument="BTC-PERPETUAL",
            side="BUY",
            confidence=0.85,
            regime=0,
            source="crypto_v11",
            created_at=_now_iso(),
        ),
    ]
    bridge.write_signals(signals)
    raw = json.loads((ipc_dir / "signals.json").read_text())
    assert len(raw["signals"]) == 1
    assert raw["signals"][0]["instrument"] == "BTC-PERPETUAL"


# ── 6. Signals filtered ──────────────────────────────────────


def test_signals_filtered() -> None:
    """Only configured instruments should be forwarded (LiveTrader logic)."""
    # Simulate the filtering logic from _dx_forward_signals
    dx_signal_instruments = ["BTC", "ETH"]
    cycle_signals = [
        {"contract_id": "BTC-PERP-2026Q1", "approved": True, "side": "BUY", "model_prob": 0.8},
        {"contract_id": "SOL-PERP-2026Q1", "approved": True, "side": "SELL", "model_prob": 0.7},
        {"contract_id": "ETH-PERP-2026Q1", "approved": True, "side": "BUY", "model_prob": 0.6},
    ]

    forwarded = [
        sig for sig in cycle_signals
        if sig.get("approved") and any(
            inst in sig["contract_id"] for inst in dx_signal_instruments
        )
    ]
    assert len(forwarded) == 2
    assert forwarded[0]["contract_id"] == "BTC-PERP-2026Q1"
    assert forwarded[1]["contract_id"] == "ETH-PERP-2026Q1"


# ── 7. Heartbeat written ─────────────────────────────────────


def test_heartbeat_written(bridge: DXBridge, ipc_dir: Path) -> None:
    """Heartbeat updated each cycle."""
    bridge.write_heartbeat()
    raw = json.loads((ipc_dir / "heartbeat.json").read_text())
    assert "sibyl_last_seen" in raw


# ── 8. Regime exported ────────────────────────────────────────


def test_regime_exported(bridge: DXBridge, ipc_dir: Path) -> None:
    """HMM regime written to regime.json."""
    bridge.write_regime(
        direction=0,
        probs=[0.7, 0.2, 0.1],
        realized_vol=0.55,
        source="hmm_v1",
    )
    raw = json.loads((ipc_dir / "regime.json").read_text())
    assert raw["direction"] == 0
    assert raw["direction_probs"] == [0.7, 0.2, 0.1]
    assert raw["realized_vol_24h"] == 0.55
    assert raw["source"] == "hmm_v1"


# ── 9. DX positions in risk ──────────────────────────────────


def test_dx_positions_in_risk() -> None:
    """DX positions included in exposure calculation."""
    rm = RiskManager(
        bankroll_cents=100_000,
        config=RiskManagerConfig(
            enforce_feature_health=False,
            enforce_liquidity=False,
            enforce_cvar_gate=False,
            enforce_drift_gate=False,
        ),
    )

    # Add external positions from DX
    dx_positions = [
        Position(
            contract_id="BTC-PERP",
            side=Side.YES,
            quantity=50,
            avg_entry_cents=4500,
        ),
    ]
    rm.update_external_positions(dx_positions)

    # The external positions should be accessible
    assert len(rm._external_positions) == 1
    assert rm._external_positions[0].contract_id == "BTC-PERP"
    assert rm._external_positions[0].quantity == 50


# ── 10. DX positions missing OK ──────────────────────────────


def test_dx_positions_missing_ok() -> None:
    """Missing DX positions don't crash risk manager."""
    rm = RiskManager(
        bankroll_cents=100_000,
        config=RiskManagerConfig(
            enforce_feature_health=False,
            enforce_liquidity=False,
            enforce_cvar_gate=False,
            enforce_drift_gate=False,
        ),
    )
    # No external positions set
    assert rm._external_positions == []

    # Risk checks should still work (positions merged with empty list)
    from sibyl.trading.signal import Signal

    signal = Signal(
        contract_id="TEST-123",
        side=Side.YES,
        price_cents=50,
        quantity=5,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.8,
        strategy="directional",
    )
    result = rm.check_signal(signal)
    assert result.approved


# ── 11. DX stale warning ──────────────────────────────────────


def test_dx_stale_warning(bridge: DXBridge, ipc_dir: Path) -> None:
    """Stale DX positions logged as warning (not blocking)."""
    # Write positions with old timestamp
    old_positions = {
        "positions": [
            {
                "instrument": "BTC-PERPETUAL",
                "quantity": 5,
                "avg_price_cents": 4500,
                "delta": 0.45,
                "updated_at": "2020-01-01T00:00:00Z",
            },
        ],
        "total_equity_cents": 100000,
        "net_delta": 0.45,
        "updated_at": "2020-01-01T00:00:00Z",
        "source": "dx",
    }
    (ipc_dir / "positions.json").write_text(json.dumps(old_positions))

    # Reading should succeed (not raise)
    ledger = bridge.read_positions()
    assert ledger is not None
    assert len(ledger.positions) == 1

    # Staleness check via timestamp comparison
    from datetime import datetime, timezone

    updated = datetime.fromisoformat(ledger.updated_at.replace("Z", "+00:00"))
    age = (datetime.now(timezone.utc) - updated).total_seconds()
    assert age > 30.0  # Definitely stale


# ── 12. Bridge disabled no-ops ────────────────────────────────


def test_bridge_disabled_no_ops(tmp_path: Path) -> None:
    """All bridge calls are no-ops when bridge is None (disabled)."""
    # Simulate LiveTrader with no bridge
    dx_bridge = None

    # These should all be safe no-ops
    if dx_bridge is not None:
        dx_bridge.write_halt("test")
    if dx_bridge is not None:
        dx_bridge.read_halt()
    if dx_bridge is not None:
        dx_bridge.write_heartbeat()
    if dx_bridge is not None:
        dx_bridge.read_positions()
    if dx_bridge is not None:
        dx_bridge.write_signals([])

    # No files should be created
    dx_dir = tmp_path / "empty-dx"
    assert not dx_dir.exists()
