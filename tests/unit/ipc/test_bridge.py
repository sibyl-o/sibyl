"""Tests for IPC bridge (Python ↔ OCaml DX file-based communication).

20 tests covering: dir creation, roundtrips, missing files, corrupt JSON,
atomic writes, concurrent safety, and OCaml JSON format compatibility.
"""

from __future__ import annotations

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from pathlib import Path
from unittest.mock import patch

import pytest

from sibyl.ipc.bridge import DXBridge, _now_iso, _parse_iso
from sibyl.ipc.message import (
    MLSignal,
    signal_queue_from_json,
)


@pytest.fixture
def ipc_dir(tmp_path: Path) -> Path:
    """Temporary IPC directory for tests."""
    return tmp_path / "sibyl-dx"


@pytest.fixture
def bridge(ipc_dir: Path) -> DXBridge:
    """DXBridge using temporary directory."""
    return DXBridge(base_dir=str(ipc_dir))


def _make_signal(instrument: str = "BTC-PERPETUAL", side: str = "BUY") -> MLSignal:
    return MLSignal(
        instrument=instrument,
        side=side,
        confidence=0.85,
        regime=0,
        source="crypto_v11",
        created_at=_now_iso(),
    )


# ── 1. Directory creation ────────────────────────────────────


def test_create_makes_dir(ipc_dir: Path) -> None:
    """Base dir created on init."""
    assert not ipc_dir.exists()
    DXBridge(base_dir=str(ipc_dir))
    assert ipc_dir.is_dir()


# ── 2. Signal roundtrip ──────────────────────────────────────


def test_write_read_signals(bridge: DXBridge, ipc_dir: Path) -> None:
    """Signal roundtrip: write → read from OCaml perspective."""
    signals = [_make_signal("BTC-PERPETUAL"), _make_signal("ETH-PERPETUAL", "SELL")]
    bridge.write_signals(signals)

    # Read raw JSON (as OCaml would)
    raw = json.loads((ipc_dir / "signals.json").read_text())
    assert len(raw["signals"]) == 2
    assert raw["signals"][0]["side"] == "BUY"
    assert raw["signals"][1]["side"] == "SELL"
    assert "updated_at" in raw

    # Parse via message helpers
    queue = signal_queue_from_json(raw)
    assert len(queue.signals) == 2
    assert queue.signals[0].instrument == "BTC-PERPETUAL"


# ── 3. Clear signals ─────────────────────────────────────────


def test_clear_signals(bridge: DXBridge, ipc_dir: Path) -> None:
    """Signals file removed after clear."""
    bridge.write_signals([_make_signal()])
    assert (ipc_dir / "signals.json").exists()
    bridge.clear_signals()
    assert not (ipc_dir / "signals.json").exists()
    # Clearing again is idempotent
    bridge.clear_signals()


# ── 4. Read positions ────────────────────────────────────────


def test_read_positions(bridge: DXBridge, ipc_dir: Path) -> None:
    """Parse OCaml-written positions.json."""
    ocaml_json = {
        "positions": [
            {
                "instrument": "BTC-PERPETUAL",
                "quantity": 5,
                "avg_price_cents": 4500,
                "delta": 0.45,
                "updated_at": "2026-02-27T12:00:00Z",
            }
        ],
        "total_equity_cents": 100000,
        "net_delta": 0.45,
        "updated_at": "2026-02-27T12:00:00Z",
        "source": "dx",
    }
    (ipc_dir / "positions.json").write_text(json.dumps(ocaml_json))

    ledger = bridge.read_positions()
    assert ledger is not None
    assert len(ledger.positions) == 1
    assert ledger.positions[0].instrument == "BTC-PERPETUAL"
    assert ledger.positions[0].quantity == 5
    assert ledger.total_equity_cents == 100000
    assert ledger.net_delta == 0.45
    assert ledger.source == "dx"


# ── 5. Read positions missing ────────────────────────────────


def test_read_positions_missing(bridge: DXBridge) -> None:
    """Returns None when positions.json doesn't exist."""
    assert bridge.read_positions() is None


# ── 6. Halt roundtrip ────────────────────────────────────────


def test_write_read_halt(bridge: DXBridge) -> None:
    """Halt roundtrip: write → read."""
    bridge.write_halt("drawdown limit exceeded")
    halt = bridge.read_halt()
    assert halt is not None
    assert halt.halted is True
    assert halt.reason == "drawdown limit exceeded"
    assert halt.source == "sibyl"
    assert halt.halted_at  # non-empty


# ── 7. Clear halt ────────────────────────────────────────────


def test_clear_halt(bridge: DXBridge, ipc_dir: Path) -> None:
    """Halt file removed after clear."""
    bridge.write_halt("test")
    assert (ipc_dir / "halt.json").exists()
    bridge.clear_halt()
    assert not (ipc_dir / "halt.json").exists()
    bridge.clear_halt()  # idempotent


# ── 8. Read halt missing ─────────────────────────────────────


def test_read_halt_missing(bridge: DXBridge) -> None:
    """Returns None when halt.json doesn't exist."""
    assert bridge.read_halt() is None


@pytest.mark.parametrize("source", ["sibyl", "dx"])
def test_restart_preserves_aged_halt(ipc_dir: Path, source: str) -> None:
    """A new bridge must not turn an active risk halt into permission to trade."""
    bridge = DXBridge(base_dir=str(ipc_dir))
    bridge.write_halt("operator risk review required")
    halt_path = ipc_dir / "halt.json"
    payload = json.loads(halt_path.read_text())
    payload["source"] = source
    halt_path.write_text(json.dumps(payload))
    os.utime(halt_path, (1, 1))

    # Expired ordinary messages still get collected during this same startup.
    stale_message = ipc_dir / "order_response.json"
    stale_message.write_text(json.dumps({"source": "sibyl", "request_id": "old"}))
    os.utime(stale_message, (1, 1))

    restarted = DXBridge(base_dir=str(ipc_dir))

    halt = restarted.read_halt()
    assert halt is not None
    assert halt.halted is True
    assert halt.reason == "operator risk review required"
    assert halt.source == source
    assert not stale_message.exists()
    restarted.clear_halt()
    assert restarted.read_halt() is None


# ── 9. Write heartbeat ───────────────────────────────────────


def test_write_heartbeat(bridge: DXBridge, ipc_dir: Path) -> None:
    """Sibyl heartbeat written with sibyl_last_seen."""
    bridge.write_heartbeat()
    raw = json.loads((ipc_dir / "heartbeat.json").read_text())
    assert "sibyl_last_seen" in raw
    assert raw.get("dx_last_seen") is None or "dx_last_seen" not in raw


# ── 10. DX alive true ────────────────────────────────────────


def test_dx_alive_true(bridge: DXBridge, ipc_dir: Path) -> None:
    """Recent DX heartbeat returns True."""
    hb = {"dx_last_seen": _now_iso(), "sibyl_last_seen": _now_iso()}
    (ipc_dir / "heartbeat.json").write_text(json.dumps(hb))
    assert bridge.check_dx_alive(max_age_s=30.0) is True


# ── 11. DX alive stale ───────────────────────────────────────


def test_dx_alive_stale(bridge: DXBridge, ipc_dir: Path) -> None:
    """Old DX heartbeat returns False."""
    hb = {"dx_last_seen": "2020-01-01T00:00:00Z"}
    (ipc_dir / "heartbeat.json").write_text(json.dumps(hb))
    assert bridge.check_dx_alive(max_age_s=30.0) is False


# ── 12. DX alive missing ─────────────────────────────────────


def test_dx_alive_missing(bridge: DXBridge) -> None:
    """No heartbeat file returns False."""
    assert bridge.check_dx_alive() is False


# ── 13. Write regime ─────────────────────────────────────────


def test_write_regime(bridge: DXBridge, ipc_dir: Path) -> None:
    """Regime state roundtrip."""
    bridge.write_regime(
        direction=2,
        probs=[0.1, 0.2, 0.7],
        realized_vol=0.65,
        source="hmm_v1",
    )
    raw = json.loads((ipc_dir / "regime.json").read_text())
    assert raw["direction"] == 2
    assert raw["direction_probs"] == [0.1, 0.2, 0.7]
    assert raw["realized_vol_24h"] == 0.65
    assert raw["source"] == "hmm_v1"

    regime = bridge.read_regime()
    assert regime is not None
    assert regime.direction == 2


# ── 14. Atomic write ─────────────────────────────────────────


def test_atomic_write(bridge: DXBridge, ipc_dir: Path) -> None:
    """.tmp file not left behind after successful write."""
    bridge.write_signals([_make_signal()])
    tmp_files = list(ipc_dir.glob("*.tmp"))
    assert len(tmp_files) == 0
    assert (ipc_dir / "signals.json").exists()


# ── 15. Corrupt JSON ─────────────────────────────────────────


def test_corrupt_json(bridge: DXBridge, ipc_dir: Path) -> None:
    """Corrupt file raises json.JSONDecodeError."""
    (ipc_dir / "positions.json").write_text("{invalid json!!!")
    with pytest.raises(json.JSONDecodeError):
        bridge.read_positions()


# ── 16. Concurrent write safety ──────────────────────────────


def test_concurrent_write_safety(bridge: DXBridge, ipc_dir: Path) -> None:
    """Two concurrent writes don't corrupt the file."""

    def write_n(n: int) -> None:
        signals = [_make_signal(f"INSTR-{n}")]
        bridge.write_signals(signals)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(write_n, i) for i in range(20)]
        for f in futures:
            f.result()

    # File should be valid JSON (one of the writes won)
    raw = json.loads((ipc_dir / "signals.json").read_text())
    assert "signals" in raw
    assert len(raw["signals"]) == 1


# ── 17. Signal JSON matches OCaml ─────────────────────────────


def test_signal_json_matches_ocaml(bridge: DXBridge, ipc_dir: Path) -> None:
    """JSON keys match OCaml message.ml field names exactly."""
    bridge.write_signals([_make_signal()])
    raw = json.loads((ipc_dir / "signals.json").read_text())
    signal = raw["signals"][0]

    # These are the exact field names from OCaml's [@@deriving yojson]
    expected_keys = {"instrument", "side", "confidence", "regime", "source", "created_at"}
    assert set(signal.keys()) == expected_keys

    # Wrapper keys
    assert set(raw.keys()) == {"signals", "updated_at"}


# ── 18. Position ledger parsing ───────────────────────────────


def test_position_ledger_parsing(bridge: DXBridge, ipc_dir: Path) -> None:
    """Parse real OCaml-format JSON with multiple positions."""
    ocaml_json = {
        "positions": [
            {
                "instrument": "BTC-PERPETUAL",
                "quantity": 10,
                "avg_price_cents": 5000,
                "delta": 0.50,
                "updated_at": "2026-02-27T14:00:00Z",
            },
            {
                "instrument": "ETH-PERPETUAL",
                "quantity": -5,
                "avg_price_cents": 2700,
                "delta": -0.30,
                "updated_at": "2026-02-27T14:00:00Z",
            },
        ],
        "total_equity_cents": 200000,
        "net_delta": 0.20,
        "updated_at": "2026-02-27T14:00:00Z",
        "source": "dx",
    }
    (ipc_dir / "positions.json").write_text(json.dumps(ocaml_json))

    ledger = bridge.read_positions()
    assert ledger is not None
    assert len(ledger.positions) == 2
    assert ledger.positions[1].quantity == -5
    assert ledger.net_delta == 0.20
    # v1 payload (no asset_class) parses cleanly via the dataclass default.
    assert ledger.positions[0].asset_class is None
    assert ledger.positions[1].asset_class is None


def test_position_ledger_parsing_v2_with_asset_class(bridge: DXBridge, ipc_dir: Path) -> None:
    """Parse v2-format positions.json that includes the optional asset_class field.

    Mixed equity/option/crypto exposures from broker reconcilers tagged
    with their broker-native asset_class string so OCaml-DX consumers
    (Greeks, deep hedger) can route by exposure type.
    """
    ocaml_json = {
        "positions": [
            {
                "instrument": "AAPL",
                "quantity": 100,
                "avg_price_cents": 14825,
                "delta": 1.0,
                "updated_at": "2026-05-10T14:00:00Z",
                "asset_class": "us_equity",
            },
            {
                "instrument": "AAPL250620C00150000",
                "quantity": 5,
                "avg_price_cents": 320,
                "delta": 0.55,
                "updated_at": "2026-05-10T14:00:00Z",
                "asset_class": "us_option",
            },
            {
                "instrument": "BTCUSD",
                "quantity": 1,
                "avg_price_cents": 6_500_000,
                "delta": 1.0,
                "updated_at": "2026-05-10T14:00:00Z",
                "asset_class": "crypto",
            },
        ],
        "total_equity_cents": 8_000_000,
        "net_delta": 102.75,
        "updated_at": "2026-05-10T14:00:00Z",
        "source": "sibyl",
    }
    (ipc_dir / "positions.json").write_text(json.dumps(ocaml_json))

    ledger = bridge.read_positions()
    assert ledger is not None
    assert len(ledger.positions) == 3
    assert ledger.positions[0].asset_class == "us_equity"
    assert ledger.positions[1].asset_class == "us_option"
    assert ledger.positions[2].asset_class == "crypto"


def test_position_ledger_parsing_ignores_unknown_keys(bridge: DXBridge, ipc_dir: Path) -> None:
    """A future OCaml v3 with an unknown key parses cleanly via the whitelist.

    Without the explicit field whitelist in position_ledger_from_json,
    PositionEntry(**p) would raise TypeError on unknown keys, breaking
    forward compatibility.
    """
    ocaml_json = {
        "positions": [
            {
                "instrument": "AAPL",
                "quantity": 10,
                "avg_price_cents": 14825,
                "delta": 1.0,
                "updated_at": "2026-05-10T14:00:00Z",
                "asset_class": "us_equity",
                # Hypothetical v3 field — Python should ignore it.
                "exposure_band": "long_equity",
            }
        ],
        "total_equity_cents": 148250,
        "net_delta": 10.0,
        "updated_at": "2026-05-10T14:00:00Z",
        "source": "sibyl",
    }
    (ipc_dir / "positions.json").write_text(json.dumps(ocaml_json))

    ledger = bridge.read_positions()
    assert ledger is not None
    assert ledger.positions[0].asset_class == "us_equity"


# ── 19. Custom base dir ──────────────────────────────────────


def test_custom_base_dir(tmp_path: Path) -> None:
    """Non-default directory works."""
    custom = tmp_path / "custom" / "ipc"
    b = DXBridge(base_dir=str(custom))
    assert custom.is_dir()
    b.write_heartbeat()
    assert (custom / "heartbeat.json").exists()


# ── 20. Halt cross-system ────────────────────────────────────


def test_halt_cross_system(bridge: DXBridge, ipc_dir: Path) -> None:
    """Write halt as sibyl, verify source field."""
    bridge.write_halt("risk breach")
    halt = bridge.read_halt()
    assert halt is not None
    assert halt.source == "sibyl"

    # Simulate OCaml writing a halt
    dx_halt = {
        "halted": True,
        "reason": "flash crash detected",
        "source": "dx",
        "halted_at": _now_iso(),
    }
    (ipc_dir / "halt.json").write_text(json.dumps(dx_halt))
    halt = bridge.read_halt()
    assert halt.source == "dx"
    assert halt.reason == "flash crash detected"


# ── Vol Regime IPC ─────────────────────────────────


def test_read_vol_regime(bridge: DXBridge, ipc_dir: Path) -> None:
    """Read vol_regime.json written by OCaml DX."""
    from sibyl.ipc.message import VolRegimeIPC

    data = {
        "vol_regime": "high",
        "vol_percentile": 0.85,
        "updated_at": "2024-01-15T12:00:00.000000Z",
    }
    (ipc_dir / "vol_regime.json").write_text(json.dumps(data))
    result = bridge.read_vol_regime()
    assert isinstance(result, VolRegimeIPC)
    assert result.vol_regime == "high"
    assert result.vol_percentile == pytest.approx(0.85)


def test_read_vol_regime_missing(bridge: DXBridge) -> None:
    """Missing vol_regime.json → None."""
    assert bridge.read_vol_regime() is None


# ── Vol Arb IPC ────────────────────────────────────


def test_read_vol_arb(bridge: DXBridge, ipc_dir: Path) -> None:
    """Read vol_arb_status.json written by OCaml DX."""
    from sibyl.ipc.message import VolArbIPC

    data = {
        "mean_zscore": 1.42,
        "net_skew": -0.35,
        "n_expiries": 5,
        "updated_at": "2024-01-15T12:00:00.000000Z",
    }
    (ipc_dir / "vol_arb_status.json").write_text(json.dumps(data))
    result = bridge.read_vol_arb()
    assert isinstance(result, VolArbIPC)
    assert result.mean_zscore == pytest.approx(1.42)
    assert result.net_skew == pytest.approx(-0.35)
    assert result.n_expiries == 5


def test_read_vol_arb_missing(bridge: DXBridge) -> None:
    """Missing vol_arb_status.json → None."""
    assert bridge.read_vol_arb() is None


# ── _parse_iso regression tests ──────────────────────


def test_parse_iso_standard_format() -> None:
    """Standard ISO 8601 with microseconds."""
    result = _parse_iso("2026-02-28T12:30:45.123456Z")
    assert result.year == 2026
    assert result.month == 2
    assert result.day == 28
    assert result.hour == 12
    assert result.minute == 30
    assert result.second == 45
    assert result.tzinfo == UTC


def test_parse_iso_ocaml_basic_format() -> None:
    """OCaml Time_float.to_string_iso8601_basic (no separators)."""
    result = _parse_iso("20260228T123045.000000Z")
    assert result.year == 2026
    assert result.month == 2
    assert result.day == 28
    assert result.hour == 12


def test_parse_iso_no_fractional_seconds() -> None:
    """ISO 8601 without fractional seconds."""
    result = _parse_iso("2026-02-28T12:30:45Z")
    assert result.year == 2026
    assert result.second == 45
    assert result.tzinfo == UTC


def test_parse_iso_fromisoformat_fallback() -> None:
    """Offset-style timestamp handled by fromisoformat fallback."""
    result = _parse_iso("2026-02-28T12:30:45+00:00")
    assert result.year == 2026
    assert result.tzinfo is not None


def test_parse_iso_roundtrip_with_now_iso() -> None:
    """_now_iso() output parses back correctly."""
    ts = _now_iso()
    result = _parse_iso(ts)
    assert result.year >= 2026
    assert result.tzinfo == UTC


# ── IPC directory security ──────────────────────────────────


def test_symlink_rejected(tmp_path: Path) -> None:
    """Symlinked base_dir raises RuntimeError."""
    target = tmp_path / "evil"
    target.mkdir()
    link = tmp_path / "sibyl-dx-link"
    link.symlink_to(target)
    with pytest.raises(RuntimeError, match="symlink"):
        DXBridge(base_dir=str(link))


def test_new_dir_gets_0700(tmp_path: Path) -> None:
    """Freshly created base_dir has owner-only permissions."""
    ipc = tmp_path / "fresh-ipc"
    DXBridge(base_dir=str(ipc))
    mode = stat.S_IMODE(os.lstat(str(ipc)).st_mode)
    assert mode == 0o700


def test_existing_dir_tightened(tmp_path: Path) -> None:
    """Existing dir with 0755 is tightened to 0700 with warning."""
    ipc = tmp_path / "loose-ipc"
    ipc.mkdir(mode=0o755)
    DXBridge(base_dir=str(ipc))
    mode = stat.S_IMODE(os.lstat(str(ipc)).st_mode)
    assert mode == 0o700


def test_existing_dir_0700_no_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Existing dir already at 0700 triggers no warning."""
    ipc = tmp_path / "secure-ipc"
    ipc.mkdir(mode=0o700)
    import logging

    with caplog.at_level(logging.WARNING, logger="sibyl.ipc.bridge"):
        DXBridge(base_dir=str(ipc))
    assert "overly permissive" not in caplog.text


def test_foreign_owner_rejected(tmp_path: Path) -> None:
    """Directory owned by another user raises RuntimeError."""
    ipc = tmp_path / "foreign-ipc"
    ipc.mkdir(mode=0o700)
    # Mock os.getuid to return a different UID than the actual owner
    real_stat = os.lstat(str(ipc))
    fake_uid = real_stat.st_uid + 1
    with patch("sibyl.ipc.bridge.os.getuid", return_value=fake_uid):
        with pytest.raises(RuntimeError, match="owned by"):
            DXBridge(base_dir=str(ipc))


class TestHmmRegimeToOcamlDirection:
    """Python ``HMMRegimeDetector`` emits 0=bear, 1=neutral, 2=bull; OCaml
    ``Regime.direction_of_int`` uses 0=Bull, 1=Neutral, 2=Bear (regime.ml:25).
    The IPC boundary must mirror the ordinal: direction = 2 - regime, with
    NaN/None/out-of-range coerced to Neutral (1)."""

    def test_python_bear_maps_to_ocaml_bear(self):
        from sibyl.ipc.bridge import hmm_regime_to_ocaml_direction

        assert hmm_regime_to_ocaml_direction(0) == 2  # bear → OCaml Bear

    def test_python_bull_maps_to_ocaml_bull(self):
        from sibyl.ipc.bridge import hmm_regime_to_ocaml_direction

        assert hmm_regime_to_ocaml_direction(2) == 0  # bull → OCaml Bull

    def test_neutral_maps_to_neutral(self):
        from sibyl.ipc.bridge import hmm_regime_to_ocaml_direction

        assert hmm_regime_to_ocaml_direction(1) == 1

    def test_float_input_coerced(self):
        from sibyl.ipc.bridge import hmm_regime_to_ocaml_direction

        assert hmm_regime_to_ocaml_direction(0.0) == 2

    def test_none_is_neutral(self):
        from sibyl.ipc.bridge import hmm_regime_to_ocaml_direction

        assert hmm_regime_to_ocaml_direction(None) == 1

    def test_nan_is_neutral(self):
        from sibyl.ipc.bridge import hmm_regime_to_ocaml_direction

        assert hmm_regime_to_ocaml_direction(float("nan")) == 1

    def test_out_of_range_is_neutral(self):
        from sibyl.ipc.bridge import hmm_regime_to_ocaml_direction

        assert hmm_regime_to_ocaml_direction(7) == 1
