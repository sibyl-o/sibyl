"""Audit R-P1-2: correlation_id roundtrip across the Python IPC layer.

The OCaml mirror lives in ``ocaml/lib/ipc/message.ml`` with
``correlation_id : string option [@yojson.option]`` on each of the same
six types. ``[@yojson.option]`` and Python's ``_strip_none`` agree on the
on-wire shape (field omitted when None), so a roundtrip via the JSON
envelope must preserve correlation_id when present and gracefully
default to None when absent.

Cross-runtime fidelity — that the OCaml ``Yojson.Safe.from_string``
parser accepts these same payloads — is exercised by the existing
``test_festina_conviction_cross_runtime.py`` pattern; this file pins the
Python side so a regression that breaks the field on either the writer
or the reader is caught locally without an OCaml build.
"""

from __future__ import annotations

import json

from sibyl.ipc.message import (
    HaltState,
    Heartbeat,
    MLSignal,
    PositionEntry,
    PositionLedger,
    RegimeIPC,
    SignalQueue,
    VolRegimeIPC,
    halt_state_from_json,
    heartbeat_from_json,
    position_ledger_from_json,
    regime_ipc_from_json,
    signal_queue_from_json,
    to_json,
    vol_regime_ipc_from_json,
)

# ---------------------------------------------------------------------------
# Roundtrip with correlation_id present
# ---------------------------------------------------------------------------


class TestRoundtripWithCorrelationId:
    """Each of the 6 message types preserves ``correlation_id`` through a
    write→read roundtrip via the JSON envelope ``to_json`` + per-type
    ``*_from_json`` reader."""

    def test_signal_queue(self) -> None:
        original = SignalQueue(
            signals=[
                MLSignal(
                    instrument="BTC-PERP",
                    side="BUY",
                    confidence=0.62,
                    regime=0,
                    source="crypto_v16b",
                    created_at="2026-05-15T12:00:00Z",
                )
            ],
            updated_at="2026-05-15T12:00:01Z",
            correlation_id="trace_sigq_abc123",
        )
        wire = to_json(original)
        parsed = signal_queue_from_json(json.loads(wire))
        assert parsed.correlation_id == "trace_sigq_abc123"
        assert parsed.updated_at == original.updated_at
        assert len(parsed.signals) == 1

    def test_position_ledger(self) -> None:
        original = PositionLedger(
            positions=[
                PositionEntry(
                    instrument="AAPL",
                    quantity=10,
                    avg_price_cents=20_000,
                    delta=0.0,
                    updated_at="2026-05-15T12:00:00Z",
                    asset_class="us_equity",
                )
            ],
            total_equity_cents=200_000,
            net_delta=0.0,
            updated_at="2026-05-15T12:00:01Z",
            source="sibyl",
            correlation_id="trace_posl_def456",
        )
        wire = to_json(original)
        parsed = position_ledger_from_json(json.loads(wire))
        assert parsed.correlation_id == "trace_posl_def456"
        assert parsed.positions[0].asset_class == "us_equity"

    def test_halt_state(self) -> None:
        original = HaltState(
            halted=True,
            reason="kill_switch_drawdown",
            source="sibyl",
            halted_at="2026-05-15T12:00:00Z",
            correlation_id="trace_halt_ghi789",
        )
        wire = to_json(original)
        parsed = halt_state_from_json(json.loads(wire))
        assert parsed.correlation_id == "trace_halt_ghi789"
        assert parsed.halted is True

    def test_heartbeat(self) -> None:
        original = Heartbeat(
            dx_last_seen="2026-05-15T12:00:00Z",
            sibyl_last_seen="2026-05-15T12:00:01Z",
            correlation_id="trace_hb_jkl012",
        )
        wire = to_json(original)
        parsed = heartbeat_from_json(json.loads(wire))
        assert parsed.correlation_id == "trace_hb_jkl012"

    def test_regime_ipc(self) -> None:
        original = RegimeIPC(
            direction=0,
            direction_probs=[0.7, 0.2, 0.1],
            realized_vol_24h=0.025,
            updated_at="2026-05-15T12:00:00Z",
            source="hmm_v1",
            correlation_id="trace_reg_mno345",
        )
        wire = to_json(original)
        parsed = regime_ipc_from_json(json.loads(wire))
        assert parsed.correlation_id == "trace_reg_mno345"
        assert parsed.direction == 0

    def test_vol_regime_ipc(self) -> None:
        original = VolRegimeIPC(
            vol_regime="medium",
            vol_percentile=0.55,
            updated_at="2026-05-15T12:00:00Z",
            correlation_id="trace_vr_pqr678",
        )
        wire = to_json(original)
        parsed = vol_regime_ipc_from_json(json.loads(wire))
        assert parsed.correlation_id == "trace_vr_pqr678"


# ---------------------------------------------------------------------------
# Roundtrip with correlation_id absent (backward-compat)
# ---------------------------------------------------------------------------


class TestRoundtripWithoutCorrelationId:
    """When ``correlation_id`` is None, ``_strip_none`` drops the field
    from the wire — matching OCaml's ``[@yojson.option]`` behaviour.
    Readers must default to None when the field is absent, so older
    writers that don't know about correlation_id stay compatible."""

    def test_signal_queue_omits_field_when_none(self) -> None:
        sq = SignalQueue(signals=[], updated_at="2026-05-15T12:00:00Z")
        wire = to_json(sq)
        # Field must not appear on the wire when None.
        assert "correlation_id" not in wire
        # Reader still parses cleanly — no field, default None.
        parsed = signal_queue_from_json(json.loads(wire))
        assert parsed.correlation_id is None

    def test_halt_state_omits_field_when_none(self) -> None:
        hs = HaltState(halted=False, reason="manual_clear", source="sibyl", halted_at="t")
        wire = to_json(hs)
        assert "correlation_id" not in wire
        parsed = halt_state_from_json(json.loads(wire))
        assert parsed.correlation_id is None

    def test_heartbeat_omits_field_when_none(self) -> None:
        hb = Heartbeat(dx_last_seen="t1", sibyl_last_seen="t2")
        wire = to_json(hb)
        assert "correlation_id" not in wire
        parsed = heartbeat_from_json(json.loads(wire))
        assert parsed.correlation_id is None


# ---------------------------------------------------------------------------
# v1/v2 → v3 backward compat — readers accept legacy payloads cleanly
# ---------------------------------------------------------------------------


class TestLegacyPayloadsParse:
    """Audit OPS #47 — verify older writers (no correlation_id, no
    asset_class on positions) still parse cleanly into the current readers.
    This is the regression test that closes #47 with no real bug found:
    the existing field-whitelist + ``.get()`` pattern in each reader
    already handles missing fields, but locking the contract via tests
    ensures a future refactor that drops the ``.get()`` defaults is
    caught immediately."""

    def test_position_ledger_v1_no_asset_class_no_correlation_id(self) -> None:
        # Wire shape from a v1 writer: PositionEntry without asset_class,
        # PositionLedger without correlation_id.
        v1_payload = {
            "positions": [
                {
                    "instrument": "AAPL",
                    "quantity": 10,
                    "avg_price_cents": 20_000,
                    "delta": 0.0,
                    "updated_at": "2026-05-15T12:00:00Z",
                    # no asset_class
                }
            ],
            "total_equity_cents": 200_000,
            "net_delta": 0.0,
            "updated_at": "2026-05-15T12:00:01Z",
            "source": "dx",
            # no correlation_id
        }
        parsed = position_ledger_from_json(v1_payload)
        assert parsed.positions[0].asset_class is None
        assert parsed.correlation_id is None
        assert parsed.total_equity_cents == 200_000

    def test_position_ledger_v2_with_asset_class_no_correlation_id(self) -> None:
        # Wire shape from a v2 writer: asset_class present, correlation_id absent.
        v2_payload = {
            "positions": [
                {
                    "instrument": "BTC-PERP",
                    "quantity": 5,
                    "avg_price_cents": 65_000_000,
                    "delta": 1.0,
                    "updated_at": "2026-05-15T12:00:00Z",
                    "asset_class": "crypto",
                }
            ],
            "total_equity_cents": 325_000_000,
            "net_delta": 5.0,
            "updated_at": "2026-05-15T12:00:01Z",
            "source": "sibyl",
            # no correlation_id (v2 didn't have it)
        }
        parsed = position_ledger_from_json(v2_payload)
        assert parsed.positions[0].asset_class == "crypto"
        assert parsed.correlation_id is None

    def test_halt_state_v1_no_correlation_id(self) -> None:
        v1_payload = {
            "halted": True,
            "reason": "kill_switch_drawdown",
            "source": "sibyl",
            "halted_at": "2026-05-15T12:00:00Z",
        }
        parsed = halt_state_from_json(v1_payload)
        assert parsed.halted is True
        assert parsed.correlation_id is None

    def test_heartbeat_v1_no_correlation_id(self) -> None:
        v1_payload = {
            "dx_last_seen": "2026-05-15T12:00:00Z",
            "sibyl_last_seen": "2026-05-15T12:00:01Z",
        }
        parsed = heartbeat_from_json(v1_payload)
        assert parsed.dx_last_seen == "2026-05-15T12:00:00Z"
        assert parsed.correlation_id is None

    def test_regime_ipc_v1_no_correlation_id(self) -> None:
        v1_payload = {
            "direction": 1,
            "direction_probs": [0.2, 0.6, 0.2],
            "realized_vol_24h": 0.018,
            "updated_at": "2026-05-15T12:00:00Z",
            "source": "hmm_v1",
        }
        parsed = regime_ipc_from_json(v1_payload)
        assert parsed.direction == 1
        assert parsed.correlation_id is None

    def test_vol_regime_ipc_v1_no_correlation_id(self) -> None:
        v1_payload = {
            "vol_regime": "low",
            "vol_percentile": 0.15,
            "updated_at": "2026-05-15T12:00:00Z",
        }
        parsed = vol_regime_ipc_from_json(v1_payload)
        assert parsed.vol_regime == "low"
        assert parsed.correlation_id is None
