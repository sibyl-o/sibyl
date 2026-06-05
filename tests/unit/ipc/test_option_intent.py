"""Intent-Ack wire-contract parity (Phase 3 / WS-D).

The ``GOLDEN_*`` literals are byte-identical to the ones in
``ocaml/test/test_option_intent.ml``. If either language's record drifts, its
test fails against the shared golden — the OptionsSignal/MLSignal-style drift
can't recur silently.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from sibyl.ipc.message import (
    OptionAck,
    OptionIntent,
    OptionIntentLeg,
    option_ack_from_json,
    option_intent_from_json,
    to_json,
)

# MUST stay byte-identical to python_golden_intent in test_option_intent.ml
GOLDEN_INTENT = (
    '{"schema_version":1,"intent_id":"intent-abc","idempotency_key":"idem-1",'
    '"leg_group_id":"spy-overlay","legs":[{"symbol":"SPY250920P00450000",'
    '"underlying":"SPY","option_type":"put","strike_cents":45000,'
    '"expiry":"2026-09-20","side":"BUY","quantity":1,"limit_price_cents":800}],'
    '"book_sequence":7,"spot_at_calc_cents":45500,'
    '"valid_until_ts":"2026-06-05T00:05:00.000000Z",'
    '"created_at":"2026-06-05T00:00:00.000000Z","source":"equity_overlay_hedger"}'
)

# MUST stay byte-identical to python_golden_ack in test_option_intent.ml
GOLDEN_ACK = (
    '{"schema_version":1,"intent_id":"intent-abc","status":"filled",'
    '"broker_order_ids":["ord-1","ord-2"],"filled_quantity":1,"reason":"",'
    '"acked_at":"2026-06-05T00:01:00.000000Z"}'
)


def _sample_intent() -> OptionIntent:
    return OptionIntent(
        schema_version=1,
        intent_id="intent-abc",
        idempotency_key="idem-1",
        leg_group_id="spy-overlay",
        legs=[
            OptionIntentLeg(
                symbol="SPY250920P00450000",
                underlying="SPY",
                option_type="put",
                strike_cents=45000,
                expiry="2026-09-20",
                side="BUY",
                quantity=1,
                limit_price_cents=800,
            )
        ],
        book_sequence=7,
        spot_at_calc_cents=45500,
        valid_until_ts="2026-06-05T00:05:00.000000Z",
        created_at="2026-06-05T00:00:00.000000Z",
        source="equity_overlay_hedger",
        # correlation_id defaults None → omitted from the wire
    )


def _sample_ack() -> OptionAck:
    return OptionAck(
        schema_version=1,
        intent_id="intent-abc",
        status="filled",
        broker_order_ids=["ord-1", "ord-2"],
        filled_quantity=1,
        reason="",
        acked_at="2026-06-05T00:01:00.000000Z",
    )


class TestParity:
    def test_intent_serializes_to_golden(self) -> None:
        # OCaml READS this exact bytes (the .ml parity test parses GOLDEN_INTENT).
        assert to_json(_sample_intent()) == GOLDEN_INTENT

    def test_ack_serializes_to_golden(self) -> None:
        assert to_json(_sample_ack()) == GOLDEN_ACK

    def test_intent_parses_from_golden(self) -> None:
        got = option_intent_from_json(json.loads(GOLDEN_INTENT))
        assert got == _sample_intent()

    def test_ack_parses_from_golden(self) -> None:
        assert option_ack_from_json(json.loads(GOLDEN_ACK)) == _sample_ack()

    def test_none_correlation_id_omitted_from_wire(self) -> None:
        # [@yojson.option] parity: None must be absent, not null.
        assert "correlation_id" not in json.loads(to_json(_sample_intent()))


class TestRoundTrip:
    def test_intent_round_trip(self) -> None:
        x = _sample_intent()
        assert option_intent_from_json(json.loads(to_json(x))) == x

    def test_ack_round_trip(self) -> None:
        x = _sample_ack()
        assert option_ack_from_json(json.loads(to_json(x))) == x


class TestForwardCompat:
    def test_unknown_field_tolerated(self) -> None:
        # A future OCaml writer adding a field must not TypeError Python.
        raw = json.loads(GOLDEN_INTENT)
        raw["new_ocaml_field"] = "ignored"
        raw["legs"][0]["greeks_hint"] = {"delta": 0.4}
        got = option_intent_from_json(raw)
        assert got.intent_id == "intent-abc"

    def test_missing_optional_source_defaults(self) -> None:
        raw = json.loads(GOLDEN_INTENT)
        del raw["source"]
        assert option_intent_from_json(raw).source == ""

    def test_present_correlation_id_round_trips(self) -> None:
        x = replace(_sample_intent(), correlation_id="trace-9")
        wire = json.loads(to_json(x))
        assert wire["correlation_id"] == "trace-9"
        assert option_intent_from_json(wire).correlation_id == "trace-9"


class TestBookAnchoredInvariants:
    def test_book_anchor_and_ttl_fields_present(self) -> None:
        # The stale-spot abort + TTL fields the executor needs must be on the wire.
        wire = json.loads(to_json(_sample_intent()))
        for field in ("book_sequence", "spot_at_calc_cents", "valid_until_ts", "idempotency_key"):
            assert field in wire, f"{field} missing from OptionIntent wire shape"

    def test_money_is_integer_cents(self) -> None:
        leg = _sample_intent().legs[0]
        assert isinstance(leg.strike_cents, int)
        assert isinstance(leg.limit_price_cents, int)
        assert isinstance(_sample_intent().spot_at_calc_cents, int)

    @pytest.mark.parametrize("status", ["accepted", "rejected", "filled", "partial", "expired"])
    def test_ack_status_values_round_trip(self, status: str) -> None:
        a = replace(_sample_ack(), status=status)
        assert option_ack_from_json(json.loads(to_json(a))).status == status
