"""The ONE shared broker fake for the options-producer suite (P4).

Implements the pinned vendor contract from the P2 captures
(``tests/fixtures/alpaca/``) and the real client's error mapping — because
"a fake that doesn't model the API can't catch API bugs": the producer's
leg-conversion bug survived 19 green tests whose ad-hoc fakes accepted
dicts, and the FIRST live call found it. Behaviors modeled here, each
pinned by ``test_broker_fake.py``:

- ``place_multileg_options_order`` takes ``OptionLeg`` objects ONLY (a dict
  raises TypeError — the founding lesson), rejects a re-used
  ``client_order_id`` across the fake's lifetime with ``OrderRejectedError``
  (the real client's 422 mapping), and mints deterministic server ids.
- ``get_order_raw`` / ``get_order_by_client_id`` return DEEP COPIES of a
  nested payload carrying the full captured field set
  (``order_mleg_filled_nested.json``), with per-leg fill prices that
  reconcile to the package price; unknown ids raise
  ``ContractNotFoundError`` (the real client's 404 mapping — the exception
  the reconciler's NOT_FOUND_EXCEPTIONS wiring names).
- ``fill_mode``: ``"fill"`` (default, all legs), ``"never"`` (stays
  ``new``), ``"partial"`` (terminal ``canceled`` with exactly one leg
  filled — the ``has_unresolved_partial`` residue shape).
- ``inject_failure(method, exc, times=N)`` for reconciler failure paths.

Deliberately NOT a broker simulator: no order book, no lifecycle
transitions over time, no margin. Scope grows only when a consumer test
needs a behavior the captures pin.

Migration policy (panel-adjudicated): existing ad-hoc fakes migrate only
where duplication actually drops (≥2 contract surfaces duplicated), with
assertions preserved — never as a drive-by refactor.
"""

from __future__ import annotations

import copy
import json
import pathlib
import sys

if "pytest" not in sys.modules:  # pragma: no cover — the guard IS the behavior
    raise ImportError(
        "broker_fake is a test utility; production code must not import it "
        "(the real seam is sibyl.exchanges.alpaca.client)"
    )

from sibyl.exchanges.alpaca.client import OptionLeg
from sibyl.markets.base import ContractNotFoundError, OrderRejectedError

_FIXTURE = (
    pathlib.Path(__file__).resolve().parents[3]
    / "fixtures"
    / "alpaca"
    / "order_mleg_filled_nested.json"
)


class _PlacedOrder:
    """The thin place() response shape the session runner reads."""

    def __init__(self, order_id: str) -> None:
        self.order_id = order_id
        self.exchange_order_id = order_id


class FakeAlpacaBroker:
    def __init__(self, *, fill_mode: str = "fill") -> None:
        if fill_mode not in ("fill", "never", "partial"):
            raise ValueError(f"unknown fill_mode {fill_mode!r}")
        self._fill_mode = fill_mode
        self._orders: dict[str, dict] = {}  # server id -> payload
        self._by_client: dict[str, str] = {}  # client id -> server id
        self._seq = 0
        self._template = json.loads(_FIXTURE.read_text())["body"]
        self._injected: dict[str, list[BaseException]] = {}

    # -- failure injection -------------------------------------------------

    def inject_failure(self, method: str, exc: BaseException, *, times: int = 1) -> None:
        self._injected.setdefault(method, []).extend([exc] * times)

    def _maybe_fail(self, method: str) -> None:
        queue = self._injected.get(method)
        if queue:
            raise queue.pop(0)

    # -- the pinned contract ----------------------------------------------

    async def place_multileg_options_order(
        self,
        *,
        legs,
        qty: int,
        net_price_cents: int,
        side,
        order_id: str = "",
    ) -> _PlacedOrder:
        self._maybe_fail("place_multileg_options_order")
        for leg in legs:
            if not isinstance(leg, OptionLeg):
                raise TypeError(
                    f"legs must be OptionLeg, got {type(leg).__name__} — the real "
                    "wire boundary converts plan dicts BEFORE this call; a fake "
                    "that accepts dicts cannot catch the bug that shipped"
                )
        if order_id and order_id in self._by_client:
            raise OrderRejectedError(f"client_order_id must be unique: {order_id!r}")
        self._seq += 1
        server_id = f"fake-srv-{self._seq:04d}"
        payload = self._build_payload(
            server_id, order_id, list(legs), qty=qty, net_price_cents=net_price_cents
        )
        self._orders[server_id] = payload
        if order_id:
            self._by_client[order_id] = server_id
        return _PlacedOrder(server_id)

    async def get_order_raw(self, order_id: str) -> dict:
        self._maybe_fail("get_order_raw")
        if order_id not in self._orders:
            raise ContractNotFoundError(f"Not found: /v2/orders/{order_id}")
        return copy.deepcopy(self._orders[order_id])

    async def get_order_by_client_id(self, client_order_id: str) -> dict:
        self._maybe_fail("get_order_by_client_id")
        server_id = self._by_client.get(client_order_id)
        if server_id is None:
            raise ContractNotFoundError(
                f"Not found: /v2/orders:by_client_order_id {client_order_id!r}"
            )
        return copy.deepcopy(self._orders[server_id])

    # -- payload construction (the captured shape, order-specific values) ---

    def _build_payload(
        self,
        server_id: str,
        client_order_id: str,
        legs: list[OptionLeg],
        *,
        qty: int,
        net_price_cents: int,
    ) -> dict:
        top = copy.deepcopy(self._template)
        leg_template = copy.deepcopy(self._template["legs"][0])

        filled = self._fill_mode == "fill"
        partial = self._fill_mode == "partial"
        status = "filled" if filled else ("canceled" if partial else "new")

        leg_prices = self._per_leg_prices(legs, net_price_cents)
        out_legs = []
        for i, leg in enumerate(legs):
            row = copy.deepcopy(leg_template)
            leg_filled = filled or (partial and i == 0)
            row.update(
                {
                    "id": f"{server_id}-leg{i}",
                    "symbol": leg.symbol,
                    "side": leg.side.value if hasattr(leg.side, "value") else str(leg.side),
                    "ratio_qty": str(leg.ratio_qty),
                    "qty": str(qty * leg.ratio_qty),
                    "filled_qty": str(qty * leg.ratio_qty) if leg_filled else "0",
                    "filled_avg_price": f"{leg_prices[i]:.2f}" if leg_filled else None,
                    "status": "filled" if leg_filled else status,
                }
            )
            out_legs.append(row)

        top.update(
            {
                "id": server_id,
                "client_order_id": client_order_id or f"{server_id}-auto",
                "status": status,
                "qty": str(qty),
                "filled_qty": str(qty) if filled else "0",
                "filled_avg_price": f"{net_price_cents / 100:.2f}" if filled else None,
                "legs": out_legs,
            }
        )
        return dict(top)

    @staticmethod
    def _per_leg_prices(legs: list[OptionLeg], net_price_cents: int) -> list[float]:
        """Deterministic positive per-leg fills reconciling to the package:
        sum(buys) - sum(sells) == net_price_cents/100 (negative = credit)."""
        base = 4.00
        prices = [base + 0.25 * i for i in range(len(legs))]
        sides = [str(getattr(leg.side, "value", leg.side)).lower() for leg in legs]
        buys = sum(p for p, s in zip(prices, sides) if s == "buy")
        sells = sum(p for p, s in zip(prices, sides) if s != "buy")
        residual = net_price_cents / 100.0 - (buys - sells)
        # Absorb the residual on the first leg, keeping every price positive.
        adjust = residual if sides[0] == "buy" else -residual
        prices[0] = max(0.01, prices[0] + adjust)
        return prices
