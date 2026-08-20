"""Contract tests for the ONE shared broker fake (P4, panel-sequenced arc).

The fake's job is to model the API, not to be convenient — "a fake that
doesn't model the API can't catch API bugs" is this campaign's founding
lesson (the producer's leg-conversion bug survived 19 green tests because
every ad-hoc fake accepted dicts; the FIRST live call found it). The panel
round on THIS fake proved it again: the first draft's own canonical test
order (BUY + net credit) is one the real client rejects, and its place
response collapsed the two order ids the 2026-08-17 live smoke trade
proved distinct. Every behavior here is pinned to the captured vendor
fixtures from P2 (tests/fixtures/alpaca/) or to the real client's source.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys

import pytest

from sibyl.exchanges.alpaca.client import OptionLeg
from sibyl.markets.base import (
    ContractNotFoundError,
    Order,
    OrderRejectedError,
    OrderStatus,
    Side,
)
from unit.trading.sleeves.broker_fake import FakeAlpacaBroker

_FIXTURES = pathlib.Path(__file__).resolve().parents[3] / "fixtures" / "alpaca"

SPREAD = [
    OptionLeg(symbol="SPY260918P00749000", side=Side.SELL, ratio_qty=1),
    OptionLeg(symbol="SPY260918P00744000", side=Side.BUY, ratio_qty=1),
]


async def _place(broker: FakeAlpacaBroker, *, order_id: str = "arm-2026-08-20", qty: int = 1):
    # A credit spread SELLS the package: the real client rejects BUY with a
    # negative net (the 2026-08-17 sign-inversion lesson, mirrored below).
    return await broker.place_multileg_options_order(
        legs=SPREAD, qty=qty, net_price_cents=-71, side=Side.SELL, order_id=order_id
    )


class TestPreflightMirrorsTheRealClient:
    async def test_dict_legs_are_REJECTED_like_the_real_client(self):
        """THE founding lesson: the real wire boundary takes OptionLeg; ad-hoc
        fakes that accepted dicts hid an unsubmittable producer for a month."""
        broker = FakeAlpacaBroker()
        with pytest.raises(TypeError, match="OptionLeg"):
            await broker.place_multileg_options_order(
                legs=[{"symbol": "SPY260918P00749000", "side": "sell", "ratio_qty": 1}],
                qty=1,
                net_price_cents=-71,
                side=Side.SELL,
                order_id="x",
            )

    async def test_BUY_with_a_credit_is_rejected(self):
        """The panel's sharpest catch: the fake's own first draft accepted
        exactly this order — which the real client refuses locally (a
        positive price on a sell / negative on a buy is the 86c-swing
        inversion from the 2026-08-17 live order)."""
        broker = FakeAlpacaBroker()
        with pytest.raises(ValueError, match="DEBIT"):
            await broker.place_multileg_options_order(
                legs=SPREAD, qty=1, net_price_cents=-71, side=Side.BUY, order_id="x"
            )

    async def test_SELL_with_a_debit_is_rejected(self):
        broker = FakeAlpacaBroker()
        with pytest.raises(ValueError, match="CREDIT"):
            await broker.place_multileg_options_order(
                legs=SPREAD, qty=1, net_price_cents=71, side=Side.SELL, order_id="x"
            )

    @pytest.mark.parametrize("n_legs", [1, 5])
    async def test_leg_count_outside_2_to_4_is_rejected(self, n_legs: int):
        broker = FakeAlpacaBroker()
        legs = [OptionLeg(symbol=f"SPY26091{i}P0074{i}000", side=Side.SELL) for i in range(n_legs)]
        with pytest.raises(ValueError, match="2 to 4"):
            await broker.place_multileg_options_order(
                legs=legs, qty=1, net_price_cents=-10, side=Side.SELL, order_id="x"
            )

    async def test_zero_qty_zero_net_duplicate_symbols_all_rejected(self):
        broker = FakeAlpacaBroker()
        with pytest.raises(ValueError, match="qty"):
            await broker.place_multileg_options_order(
                legs=SPREAD, qty=0, net_price_cents=-71, side=Side.SELL, order_id="a"
            )
        with pytest.raises(ValueError, match="non-zero"):
            await broker.place_multileg_options_order(
                legs=SPREAD, qty=1, net_price_cents=0, side=Side.SELL, order_id="b"
            )
        dupes = [SPREAD[0], OptionLeg(symbol=SPREAD[0].symbol, side=Side.BUY)]
        with pytest.raises(ValueError, match="duplicate"):
            await broker.place_multileg_options_order(
                legs=dupes, qty=1, net_price_cents=-71, side=Side.SELL, order_id="c"
            )

    async def test_client_order_id_reuse_is_rejected_across_the_fake_lifetime(self):
        """The real client maps the vendor 422 to OrderRejectedError. Lifetime
        scope is the STRICTEST defensible reading — and the assumption the
        reconciler's deterministic {arm}-{date} recovery id rests on (an
        ambiguous lookup would break P3's whole epistemics)."""
        broker = FakeAlpacaBroker()
        await _place(broker, order_id="arm-2026-08-20")
        with pytest.raises(OrderRejectedError, match="client_order_id"):
            await _place(broker, order_id="arm-2026-08-20")


class TestPlaceResponseIsTheRealOrderShape:
    async def test_the_two_ids_are_DISTINCT_like_the_real_client(self):
        """order_id = the CLIENT id, exchange_order_id = the SERVER id — the
        exact distinction the 2026-08-17 live smoke trade proved (polling the
        client id 404s). The first draft collapsed them; a consumer polling
        .order_id would have passed every test and 404'd live."""
        broker = FakeAlpacaBroker()
        resp = await _place(broker, order_id="arm-2026-08-20")
        assert isinstance(resp, Order)
        assert resp.order_id == "arm-2026-08-20"
        assert resp.exchange_order_id.startswith("fake-srv-")
        assert resp.order_id != resp.exchange_order_id
        # And the SERVER id is the one get_order_raw accepts:
        payload = await broker.get_order_raw(resp.exchange_order_id)
        assert payload["id"] == resp.exchange_order_id

    async def test_the_rest_of_the_order_matches_the_client_construction(self):
        broker = FakeAlpacaBroker()
        resp = await _place(broker)
        assert resp.contract_id == "+".join(sorted(leg.symbol for leg in SPREAD))
        assert resp.price_cents == 71, "MAGNITUDE; direction lives in side"
        assert resp.side is Side.SELL
        assert resp.quantity == 1
        assert resp.status is OrderStatus.FILLED

    async def test_an_auto_generated_client_id_is_registered_for_lookup(self):
        broker = FakeAlpacaBroker()
        resp = await _place(broker, order_id="")
        payload = await broker.get_order_raw(resp.exchange_order_id)
        by_client = await broker.get_order_by_client_id(payload["client_order_id"])
        assert by_client["id"] == resp.exchange_order_id


class TestNestedReadback:
    async def test_payload_keys_EXACTLY_match_the_captured_fixture(self):
        """Exact equality both directions (panel: subset-only let the fake
        grow phantom fields consumers could depend on; the vendor's actual
        field set is the contract)."""
        fixture = json.loads((_FIXTURES / "order_mleg_filled_nested.json").read_text())["body"]
        broker = FakeAlpacaBroker()
        resp = await _place(broker)
        payload = await broker.get_order_raw(resp.exchange_order_id)
        assert set(payload.keys()) == set(fixture.keys())
        assert set(payload["legs"][0].keys()) == set(fixture["legs"][0].keys())

    async def test_parent_side_stays_the_captures_EMPTY_string(self):
        """The vendor does NOT echo package direction at parent level — the
        capture's parent side is empty; direction lives per-leg. Writing the
        caller's side there would invent a field the real API never sends
        (the panel asked for the opposite; the capture refutes it)."""
        broker = FakeAlpacaBroker()
        resp = await _place(broker)
        payload = await broker.get_order_raw(resp.exchange_order_id)
        assert payload["side"] == ""
        assert [leg["side"] for leg in payload["legs"]] == ["sell", "buy"]
        assert [leg["position_intent"] for leg in payload["legs"]] == [
            "sell_to_open",
            "buy_to_open",
        ]

    async def test_limit_price_and_timestamps_are_mode_consistent(self):
        broker = FakeAlpacaBroker()
        resp = await _place(broker)
        payload = await broker.get_order_raw(resp.exchange_order_id)
        assert payload["limit_price"] == "-0.71", "derived from net, not fixture residue"
        assert payload["filled_at"] is not None

        never = FakeAlpacaBroker(fill_mode="never")
        resp2 = await _place(never)
        p2 = await never.get_order_raw(resp2.exchange_order_id)
        assert p2["filled_at"] is None, "a 'new' order cannot carry the fixture's filled_at"
        assert p2["canceled_at"] is None

    @pytest.mark.parametrize(
        ("net", "sides"),
        [
            (-500, [Side.SELL, Side.BUY]),
            (-71, [Side.BUY, Side.SELL]),
            (500, [Side.BUY, Side.SELL]),
            (-1000, [Side.SELL, Side.BUY, Side.SELL, Side.BUY]),
        ],
    )
    async def test_per_leg_prices_reconcile_EXACTLY_ratio_weighted(self, net, sides):
        """sum(sign x price x ratio) == net in exact integer cents, every
        price positive — the panel showed the first draft's single-leg clamp
        silently broke this for |net| beyond ~$4."""
        broker = FakeAlpacaBroker()
        legs = [
            OptionLeg(symbol=f"SPY26091{i}P007{40 + i}000", side=s, ratio_qty=1 + (i == 1))
            for i, s in enumerate(sides)
        ]
        pkg_side = Side.SELL if net < 0 else Side.BUY
        resp = await broker.place_multileg_options_order(
            legs=legs, qty=1, net_price_cents=net, side=pkg_side, order_id=f"recon-{net}"
        )
        payload = await broker.get_order_raw(resp.exchange_order_id)
        total = 0
        for leg_row, leg in zip(payload["legs"], legs):
            price_cents = round(float(leg_row["filled_avg_price"]) * 100)
            assert price_cents >= 1
            sign = 1 if leg_row["side"] == "buy" else -1
            total += sign * price_cents * leg.ratio_qty
        assert total == net, "exact integer-cents, ratio-weighted reconciliation"

    async def test_returns_are_deep_copies(self):
        broker = FakeAlpacaBroker()
        resp = await _place(broker)
        first = await broker.get_order_raw(resp.exchange_order_id)
        first["status"] = "MUTATED"
        first["legs"][0]["filled_qty"] = "999"
        second = await broker.get_order_raw(resp.exchange_order_id)
        assert second["status"] == "filled"
        assert second["legs"][0]["filled_qty"] != "999"

    async def test_qty_and_ratio_arithmetic(self):
        """Leg qty mirrors the capture (package qty); filled contracts scale
        by ratio — what the runner's package math normalizes by."""
        broker = FakeAlpacaBroker()
        legs = [
            OptionLeg(symbol="SPY260918P00749000", side=Side.SELL, ratio_qty=1),
            OptionLeg(symbol="SPY260918P00744000", side=Side.BUY, ratio_qty=2),
        ]
        resp = await broker.place_multileg_options_order(
            legs=legs, qty=3, net_price_cents=-90, side=Side.SELL, order_id="ratios"
        )
        payload = await broker.get_order_raw(resp.exchange_order_id)
        assert [leg["qty"] for leg in payload["legs"]] == ["3", "3"]
        assert [leg["filled_qty"] for leg in payload["legs"]] == ["3", "6"]
        assert payload["qty"] == "3"


class TestNotFound:
    async def test_unknown_ids_raise_the_real_clients_message_shape(self):
        """'Not found: <path>' — the real client's 404 handler DISCARDS the
        response body, so this message shape (not the body text) is the
        contract. The reconciler's NOT_FOUND_EXCEPTIONS keys on the TYPE."""
        broker = FakeAlpacaBroker()
        with pytest.raises(ContractNotFoundError, match="Not found"):
            await broker.get_order_raw("no-such-order")
        with pytest.raises(ContractNotFoundError):
            await broker.get_order_by_client_id("arm-1999-01-01")


class TestFillModes:
    async def test_never_fill_stays_new(self):
        broker = FakeAlpacaBroker(fill_mode="never")
        resp = await _place(broker)
        payload = await broker.get_order_raw(resp.exchange_order_id)
        assert payload["status"] == "new"
        assert all(int(float(leg["filled_qty"] or 0)) == 0 for leg in payload["legs"])

    async def test_partial_is_the_terminal_cancel_after_partial_residue_shape(self):
        """Deliberately the TERMINAL canceled-with-residue state the
        has_unresolved_partial gate handles (cancel after partial execution)
        — not a live 'partially_filled' working order. Parent filled_qty is 0
        because zero COMPLETE packages filled; the residue lives on the leg."""
        broker = FakeAlpacaBroker(fill_mode="partial")
        resp = await _place(broker)
        payload = await broker.get_order_raw(resp.exchange_order_id)
        assert payload["status"] == "canceled"
        assert payload["filled_qty"] == "0"
        assert payload["canceled_at"] is not None
        filled = [int(float(leg["filled_qty"] or 0)) for leg in payload["legs"]]
        assert filled.count(1) == 1 and filled.count(0) == len(filled) - 1
        unfilled = [leg for leg in payload["legs"] if int(float(leg["filled_qty"] or 0)) == 0]
        assert all(leg["filled_at"] is None for leg in unfilled)


class TestFailureInjection:
    async def test_injected_failures_fire_then_clear(self):
        broker = FakeAlpacaBroker()
        resp = await _place(broker)
        broker.inject_failure("get_order_raw", ConnectionError("mid-poll drop"), times=2)
        with pytest.raises(ConnectionError):
            await broker.get_order_raw(resp.exchange_order_id)
        with pytest.raises(ConnectionError):
            await broker.get_order_raw(resp.exchange_order_id)
        payload = await broker.get_order_raw(resp.exchange_order_id)
        assert payload["status"] == "filled"

    async def test_a_typo_in_the_method_name_refuses_loudly(self):
        """A misspelled injection would silently inject nothing and the
        resilience test would go green having tested nothing."""
        broker = FakeAlpacaBroker()
        with pytest.raises(ValueError, match="unknown method"):
            broker.inject_failure("get_order", ConnectionError("x"))

    async def test_place_injection_fires_AFTER_local_preflight(self):
        """The real client validates before any network call — a TypeError
        must precede an injected transport failure."""
        broker = FakeAlpacaBroker()
        broker.inject_failure("place_multileg_options_order", ConnectionError("net"))
        with pytest.raises(TypeError, match="OptionLeg"):
            await broker.place_multileg_options_order(
                legs=[{"symbol": "X"}], qty=1, net_price_cents=-71, side=Side.SELL
            )
        with pytest.raises(ConnectionError):
            await _place(broker)


class TestImportGuard:
    def test_production_cannot_import_the_fake(self):
        """A tripwire (not a security boundary — the panel is right that a
        pytest-loaded process bypasses it): importing outside a pytest
        process raises. P5's Protocol conformance is the structural guard."""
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
