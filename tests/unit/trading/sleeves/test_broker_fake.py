"""Contract tests for the ONE shared broker fake (P4, panel-sequenced arc).

The fake's job is to model the API, not to be convenient — "a fake that
doesn't model the API can't catch API bugs" is this campaign's founding
lesson (the producer's leg-conversion bug survived 19 green tests because
every ad-hoc fake accepted dicts; the FIRST live call found it). Every
behavior here is pinned to the captured vendor fixtures from P2
(tests/fixtures/alpaca/) or to the real client's error mapping.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys

import pytest

from sibyl.exchanges.alpaca.client import OptionLeg
from sibyl.markets.base import ContractNotFoundError, OrderRejectedError, Side
from unit.trading.sleeves.broker_fake import FakeAlpacaBroker

_FIXTURES = pathlib.Path(__file__).resolve().parents[3] / "fixtures" / "alpaca"

SPREAD = [
    OptionLeg(symbol="SPY260918P00749000", side=Side.SELL, ratio_qty=1),
    OptionLeg(symbol="SPY260918P00744000", side=Side.BUY, ratio_qty=1),
]


async def _place(broker: FakeAlpacaBroker, *, order_id: str = "arm-2026-08-20", qty: int = 1):
    return await broker.place_multileg_options_order(
        legs=SPREAD, qty=qty, net_price_cents=-71, side=Side.BUY, order_id=order_id
    )


class TestPlacement:
    async def test_dict_legs_are_REJECTED_like_the_real_client(self):
        """THE founding lesson: the real wire boundary takes OptionLeg; ad-hoc
        fakes that accepted dicts hid an unsubmittable producer for a month."""
        broker = FakeAlpacaBroker()
        with pytest.raises(TypeError, match="OptionLeg"):
            await broker.place_multileg_options_order(
                legs=[{"symbol": "SPY260918P00749000", "side": "sell", "ratio_qty": 1}],
                qty=1,
                net_price_cents=-71,
                side=Side.BUY,
                order_id="x",
            )

    async def test_client_order_id_reuse_is_rejected_across_the_fake_lifetime(self):
        """Alpaca 422s a re-used client_order_id; the real client maps 422 to
        OrderRejectedError. Uniqueness is per ACCOUNT lifetime, not per call —
        this is what makes the deterministic {arm}-{date} recovery id safe."""
        broker = FakeAlpacaBroker()
        await _place(broker, order_id="arm-2026-08-20")
        with pytest.raises(OrderRejectedError, match="client_order_id"):
            await _place(broker, order_id="arm-2026-08-20")

    async def test_order_ids_are_deterministic(self):
        b1, b2 = FakeAlpacaBroker(), FakeAlpacaBroker()
        o1 = await _place(b1)
        o2 = await _place(b2)
        assert o1.order_id == o2.order_id, "two fresh fakes mint identical ids"

    async def test_variable_leg_counts_are_accepted(self):
        """The vendor contract permits 1-4 legs; the fake must not hardcode
        the two-leg fixture's shape."""
        broker = FakeAlpacaBroker()
        legs4 = [
            OptionLeg(symbol=f"SPY26091{i}P0074{i}000", side=Side.SELL if i % 2 else Side.BUY)
            for i in range(4)
        ]
        resp = await broker.place_multileg_options_order(
            legs=legs4, qty=1, net_price_cents=-10, side=Side.BUY, order_id="four-legs"
        )
        payload = await broker.get_order_raw(resp.order_id)
        assert len(payload["legs"]) == 4


class TestNestedReadback:
    async def test_payload_carries_the_captured_fixture_field_set(self):
        """The fake replays the CAPTURE's shape: every top-level and per-leg
        field the real nested lookup returned must be present, so a consumer
        written against the fake cannot depend on a field the vendor omits or
        miss one it sends."""
        fixture = json.loads((_FIXTURES / "order_mleg_filled_nested.json").read_text())["body"]
        broker = FakeAlpacaBroker()
        resp = await _place(broker)
        payload = await broker.get_order_raw(resp.order_id)
        assert set(fixture.keys()) <= set(payload.keys())
        assert set(fixture["legs"][0].keys()) <= set(payload["legs"][0].keys())

    async def test_filled_legs_carry_per_leg_prices_summing_to_the_package(self):
        broker = FakeAlpacaBroker()
        resp = await _place(broker)
        payload = await broker.get_order_raw(resp.order_id)
        assert payload["status"] == "filled"
        prices = [float(leg["filled_avg_price"]) for leg in payload["legs"]]
        assert all(p > 0 for p in prices)
        sells = sum(p for leg, p in zip(payload["legs"], prices) if leg["side"] == "sell")
        buys = sum(p for leg, p in zip(payload["legs"], prices) if leg["side"] == "buy")
        assert round((buys - sells) * 100) == -71, "per-leg fills reconcile to the package price"

    async def test_returns_are_deep_copies(self):
        broker = FakeAlpacaBroker()
        resp = await _place(broker)
        first = await broker.get_order_raw(resp.order_id)
        first["status"] = "MUTATED"
        first["legs"][0]["filled_qty"] = "999"
        second = await broker.get_order_raw(resp.order_id)
        assert second["status"] == "filled"
        assert second["legs"][0]["filled_qty"] != "999"

    async def test_get_by_client_id_returns_the_same_order(self):
        broker = FakeAlpacaBroker()
        resp = await _place(broker, order_id="arm-2026-08-20")
        by_client = await broker.get_order_by_client_id("arm-2026-08-20")
        by_server = await broker.get_order_raw(resp.order_id)
        assert by_client["id"] == by_server["id"]
        assert by_client["client_order_id"] == "arm-2026-08-20"


class TestNotFound:
    async def test_unknown_server_id_raises_ContractNotFoundError(self):
        broker = FakeAlpacaBroker()
        with pytest.raises(ContractNotFoundError, match="Not found"):
            await broker.get_order_raw("no-such-order")

    async def test_unknown_client_id_raises_ContractNotFoundError(self):
        """The reconciler's whole 404-vs-unreachable epistemics ride on this
        exception type (NOT_FOUND_EXCEPTIONS wiring)."""
        broker = FakeAlpacaBroker()
        with pytest.raises(ContractNotFoundError):
            await broker.get_order_by_client_id("arm-1999-01-01")


class TestFillModes:
    async def test_never_fill_stays_new(self):
        broker = FakeAlpacaBroker(fill_mode="never")
        resp = await _place(broker)
        payload = await broker.get_order_raw(resp.order_id)
        assert payload["status"] == "new"
        assert all(int(float(leg["filled_qty"] or 0)) == 0 for leg in payload["legs"])

    async def test_partial_fills_exactly_one_leg_terminally(self):
        """The residue shape the has_unresolved_partial gate exists for."""
        broker = FakeAlpacaBroker(fill_mode="partial")
        resp = await _place(broker)
        payload = await broker.get_order_raw(resp.order_id)
        assert payload["status"] == "canceled"
        filled = [int(float(leg["filled_qty"] or 0)) for leg in payload["legs"]]
        assert filled.count(1) == 1 and filled.count(0) == len(filled) - 1


class TestFailureInjection:
    async def test_injected_failures_fire_then_clear(self):
        broker = FakeAlpacaBroker()
        resp = await _place(broker)
        broker.inject_failure("get_order_raw", ConnectionError("mid-poll drop"), times=2)
        with pytest.raises(ConnectionError):
            await broker.get_order_raw(resp.order_id)
        with pytest.raises(ConnectionError):
            await broker.get_order_raw(resp.order_id)
        payload = await broker.get_order_raw(resp.order_id)
        assert payload["status"] == "filled"


class TestImportGuard:
    def test_production_cannot_import_the_fake(self):
        """tests/-only by construction: importing outside a pytest process
        raises, so the fake can never become the de-facto production seam."""
        repo = pathlib.Path(__file__).resolve().parents[4]
        r = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.path.insert(0, 'tests'); import unit.trading.sleeves.broker_fake",
            ],
            cwd=repo,
            capture_output=True,
            text=True,
        )
        assert r.returncode != 0
        assert "test utility" in (r.stderr + r.stdout)
