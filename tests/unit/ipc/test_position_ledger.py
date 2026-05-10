"""Round-trip tests for PositionEntry / PositionLedger IPC parsing.

Adds coverage for the asset_class field added in schema_versions
.positions=2 (2026-05-10). Required so legacy OCaml writers (predating
the bump) don't crash the Python reader, and so modern writers'
asset_class values flow through to consumers.

OCaml is the writer side (see ocaml/lib/ipc/message.ml::position_entry).
Python is the reader side (`position_ledger_from_json`). These tests
synthesize the OCaml-shaped JSON and verify the Python parser round-trips
correctly across both old and new payload shapes.
"""

from __future__ import annotations

from sibyl.ipc.message import position_ledger_from_json
from sibyl.ipc.schema_versions import EXPECTED_VERSIONS


def _modern_position_payload() -> dict:
    return {
        "instrument": "AAPL250620C00150000",
        "quantity": 1,
        "avg_price_cents": 525,
        "delta": 0.42,
        "updated_at": "2026-05-10T12:00:00Z",
        "asset_class": "us_option",
    }


def _legacy_position_payload() -> dict:
    """OCaml writers prior to schema_versions.positions=2 did not emit
    the asset_class field at all (yojson [@yojson.option] omits None)."""
    return {
        "instrument": "AAPL",
        "quantity": 100,
        "avg_price_cents": 18500,
        "delta": 1.0,
        "updated_at": "2026-05-09T12:00:00Z",
    }


def _ledger_payload(positions: list[dict]) -> dict:
    return {
        "positions": positions,
        "total_equity_cents": sum(p["quantity"] * p["avg_price_cents"] for p in positions),
        "net_delta": sum(p["delta"] for p in positions),
        "updated_at": "2026-05-10T12:00:00Z",
        "source": "dx",
    }


class TestPositionEntryRoundTrip:
    def test_modern_payload_preserves_asset_class(self):
        ledger = position_ledger_from_json(_ledger_payload([_modern_position_payload()]))
        assert ledger.positions[0].asset_class == "us_option"
        assert ledger.positions[0].instrument == "AAPL250620C00150000"

    def test_legacy_payload_defaults_asset_class_to_none(self):
        """Pre-bump OCaml writers omit asset_class entirely; reader must
        accept the missing field rather than KeyError."""
        ledger = position_ledger_from_json(_ledger_payload([_legacy_position_payload()]))
        assert ledger.positions[0].asset_class is None
        assert ledger.positions[0].instrument == "AAPL"

    def test_mixed_legacy_and_modern_in_same_payload(self):
        """Defends against the rolling-upgrade case: an OCaml writer
        partially upgraded mid-cycle could emit some entries with
        asset_class and some without. Both must parse."""
        ledger = position_ledger_from_json(
            _ledger_payload([_modern_position_payload(), _legacy_position_payload()])
        )
        assert len(ledger.positions) == 2
        assets = [p.asset_class for p in ledger.positions]
        assert assets == ["us_option", None]


class TestSchemaVersionBump:
    def test_positions_at_v2(self):
        """Schema bump was the whole point of the PositionEntry change.
        Locks in v2 so a future revert doesn't silently downgrade the
        IPC contract OCaml is asked to publish."""
        assert EXPECTED_VERSIONS["positions"] == 2
