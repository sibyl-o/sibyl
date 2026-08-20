"""The ONE shared broker fake for the options-producer suite (P4).

Implements the pinned vendor contract from the P2 captures
(``tests/fixtures/alpaca/``) and the REAL client's preflight + error
mapping — because "a fake that doesn't model the API can't catch API
bugs": the producer's leg-conversion bug survived 19 green tests whose
ad-hoc fakes accepted dicts, and the FIRST live call found it. The panel
round on this fake then proved the point again: the fake's own first
draft accepted a BUY + net-credit order the real client rejects, and
collapsed the two order ids the 2026-08-17 live smoke trade proved
distinct. Behaviors modeled here, each pinned by ``test_broker_fake.py``:

- ``place_multileg_options_order`` mirrors the real client's LOCAL
  preflight (before any transport): ``OptionLeg`` only (dicts raise
  TypeError — the founding lesson), 2–4 legs, positive qty, non-zero net
  price, SELL⇒credit / BUY⇒debit sign agreement, positive ratios, unique
  symbols. Server-side: a re-used ``client_order_id`` raises
  ``OrderRejectedError`` (the 422 mapping) across the fake's lifetime —
  the strictest defensible reading, and the assumption the reconciler's
  deterministic ``{arm}-{date}`` recovery id rests on.
- The place response is a REAL ``markets.base.Order`` built exactly as
  the client builds it: ``order_id`` = the CLIENT id, ``exchange_order_id``
  = the SERVER id (the two-ID distinction), ``contract_id`` = the sorted
  symbol join, ``price_cents`` = abs(net).
- ``get_order_raw`` / ``get_order_by_client_id`` return DEEP COPIES of a
  nested payload derived from the captured field set: parent ``side``
  stays EMPTY (the capture's truth — direction lives per-leg),
  ``limit_price`` derives from the net, per-leg fill prices reconcile
  RATIO-WEIGHTED to the package in exact integer cents, timestamps are
  mode-consistent. Unknown ids raise ``ContractNotFoundError`` with the
  real client's message shape (``Not found: <path>`` — the client
  discards the 404 body).
- ``fill_mode``: ``fill`` / ``never`` (stays ``new``) / ``partial``
  (terminal ``canceled`` with ONE leg's contracts filled and parent
  ``filled_qty`` 0 — zero COMPLETE packages: the
  ``has_unresolved_partial`` residue state, deliberately the terminal
  cancel-after-partial-execution shape, not a live working partial).
- ``inject_failure(method, exc, times=N)`` — method name validated, so a
  typo cannot silently inject nothing. Injection fires AFTER local
  preflight (the real client validates before any network call).

Deliberately NOT a broker simulator. Migration policy (panel-adjudicated):
ad-hoc fakes migrate only where >=2 contract surfaces are duplicated, with
assertions preserved. Unverified-by-capture semantics carry comments.
"""

from __future__ import annotations

import copy
import json
import pathlib
import sys
from collections.abc import Sequence

if "pytest" not in sys.modules:  # pragma: no cover — a tripwire, not a boundary
    raise ImportError(
        "broker_fake is a test utility; production code must not import it "
        "(the real seam is sibyl.exchanges.alpaca.client)"
    )

from sibyl.exchanges.alpaca.client import OptionLeg
from sibyl.markets.base import (
    ContractNotFoundError,
    Order,
    OrderRejectedError,
    OrderStatus,
    Side,
)

_FIXTURE = (
    pathlib.Path(__file__).resolve().parents[3]
    / "fixtures"
    / "alpaca"
    / "order_mleg_filled_nested.json"
)

_INJECTABLE = frozenset({"place_multileg_options_order", "get_order_raw", "get_order_by_client_id"})

_STATUS_MAP = {
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED,
    "new": OrderStatus.OPEN,
}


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
        if method not in _INJECTABLE:
            raise ValueError(
                f"unknown method {method!r} — a typo here would silently inject "
                f"nothing; injectable: {sorted(_INJECTABLE)}"
            )
        self._injected.setdefault(method, []).extend([exc] * times)

    def _maybe_fail(self, method: str) -> None:
        queue = self._injected.get(method)
        if queue:
            raise queue.pop(0)

    # -- the pinned contract ----------------------------------------------

    async def place_multileg_options_order(
        self,
        *,
        legs: Sequence[OptionLeg],
        qty: int,
        net_price_cents: int,
        side: Side,
        order_id: str = "",
    ) -> Order:
        legs = list(legs)
        # LOCAL preflight, mirroring the real client's own checks VERBATIM in
        # substance — these fire before any transport, so they precede
        # injected failures too (the real client validates before the
        # network call).
        for leg in legs:
            if not isinstance(leg, OptionLeg):
                raise TypeError(
                    f"legs must be OptionLeg, got {type(leg).__name__} — the real "
                    "wire boundary converts plan dicts BEFORE this call; a fake "
                    "that accepts dicts cannot catch the bug that shipped"
                )
        if not 2 <= len(legs) <= 4:
            raise ValueError(f"a multi-leg package needs 2 to 4 legs, got {len(legs)}")
        if qty <= 0:
            raise ValueError(f"qty must be positive, got {qty}")
        if net_price_cents == 0:
            raise ValueError("net_price_cents must be non-zero")
        if side == Side.SELL and net_price_cents > 0:
            raise ValueError(
                f"selling a package collects a CREDIT, so net_price_cents must be "
                f"negative, got +{net_price_cents}c"
            )
        if side == Side.BUY and net_price_cents < 0:
            raise ValueError(
                f"buying a package pays a DEBIT, so net_price_cents must be "
                f"positive, got {net_price_cents}c (a credit)"
            )
        for leg in legs:
            if leg.ratio_qty <= 0:
                raise ValueError(f"leg {leg.symbol} has ratio_qty={leg.ratio_qty}")
        symbols = [leg.symbol for leg in legs]
        if len(set(symbols)) != len(symbols):
            raise ValueError(f"duplicate leg symbols: {symbols}")

        self._maybe_fail("place_multileg_options_order")

        if order_id and order_id in self._by_client:
            raise OrderRejectedError(f"client_order_id must be unique: {order_id!r}")
        self._seq += 1
        server_id = f"fake-srv-{self._seq:04d}"
        client_id = order_id or f"{server_id}-auto"
        payload = self._build_payload(
            server_id, client_id, legs, qty=qty, net_price_cents=net_price_cents
        )
        self._orders[server_id] = payload
        self._by_client[client_id] = server_id

        # The REAL response shape, built exactly as the client builds it —
        # order_id is the CLIENT id, exchange_order_id the SERVER id: the
        # two-ID distinction the 2026-08-17 live smoke trade proved (polling
        # the client id 404s).
        return Order(
            contract_id="+".join(sorted(symbols)),
            order_id=client_id,
            side=side,
            price_cents=abs(net_price_cents),
            quantity=qty,
            status=_STATUS_MAP[payload["status"]],
            exchange_order_id=server_id,
        )

    async def get_order_raw(self, order_id: str) -> dict:
        self._maybe_fail("get_order_raw")
        if order_id not in self._orders:
            # The real client's 404 mapping raises "Not found: <path>" and
            # DISCARDS the response body — this message shape is the contract.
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

        leg_price_cents = self._per_leg_price_cents(legs, net_price_cents)
        out_legs = []
        for i, leg in enumerate(legs):
            row = copy.deepcopy(leg_template)
            leg_filled = filled or (partial and i == 0)
            side_str = str(getattr(leg.side, "value", leg.side)).lower()
            row.update(
                {
                    "id": f"{server_id}-leg{i}",
                    "symbol": leg.symbol,
                    "side": side_str,
                    "position_intent": f"{side_str}_to_open",
                    "ratio_qty": str(leg.ratio_qty),
                    # Leg qty mirrors the capture (package qty; ratio rides
                    # separately). filled_qty is CONTRACTS = qty * ratio —
                    # what the runner's package arithmetic normalizes by.
                    # Only ratio-1 captures exist; ratio>1 leg qty semantics
                    # are unverified and flagged here rather than invented.
                    "qty": str(qty),
                    "filled_qty": str(qty * leg.ratio_qty) if leg_filled else "0",
                    "filled_avg_price": (f"{leg_price_cents[i] / 100:.2f}" if leg_filled else None),
                    "filled_at": row.get("filled_at") if leg_filled else None,
                    "status": "filled" if leg_filled else status,
                }
            )
            out_legs.append(row)

        top.update(
            {
                "id": server_id,
                "client_order_id": client_order_id,
                "status": status,
                # Parent `side` stays the CAPTURE's value — empty string. The
                # vendor does not echo package direction at parent level;
                # direction lives per-leg. Writing the caller's side here
                # would invent a field the real API never sends.
                "qty": str(qty),
                "limit_price": f"{net_price_cents / 100:.2f}",
                # Parent filled_qty counts COMPLETE packages: 0 for a
                # cancel-after-partial residue, qty for a full fill.
                "filled_qty": str(qty) if filled else "0",
                "filled_avg_price": f"{net_price_cents / 100:.2f}" if filled else None,
                "filled_at": top.get("filled_at") if filled else None,
                "canceled_at": top.get("created_at") if partial else None,
                "legs": out_legs,
            }
        )
        return dict(top)

    @staticmethod
    def _per_leg_price_cents(legs: list[OptionLeg], net_price_cents: int) -> list[int]:
        """Deterministic positive per-leg fills reconciling RATIO-WEIGHTED and
        in EXACT integer cents to the package:

            sum(sign_i * price_i * ratio_i) == net_price_cents
            (sign +1 for buy legs, -1 for sell; negative net = credit)

        The residual cascades across legs (each kept >= 1 cent); if no
        positive assignment exists the fake RAISES rather than returning
        contradictory data a reconciler would silently mis-book.
        """
        prices = [400 + 25 * i for i in range(len(legs))]
        sides = [str(getattr(leg.side, "value", leg.side)).lower() for leg in legs]
        signs = [1 if s == "buy" else -1 for s in sides]
        ratios = [leg.ratio_qty for leg in legs]

        def total() -> int:
            return sum(s * p * r for s, p, r in zip(signs, prices, ratios))

        for i in range(len(legs)):
            residual = net_price_cents - total()
            if residual == 0:
                break
            # Move leg i's price toward absorbing the residual, floored at 1c.
            step = residual // (signs[i] * ratios[i])
            new_price = max(1, prices[i] + step)
            prices[i] = new_price
        if total() != net_price_cents:
            raise ValueError(
                f"fake cannot reconcile per-leg prices to net={net_price_cents}c "
                f"for sides={sides} ratios={ratios} — refusing to fabricate fills "
                "that do not sum (a reconciler would silently mis-book them)"
            )
        return prices
