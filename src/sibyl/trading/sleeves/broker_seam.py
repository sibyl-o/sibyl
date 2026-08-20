"""The TYPED broker seam for the options producer (P5, panel-sequenced arc).

One place where the broker surface the sleeve machinery depends on is
DECLARED, instead of three call sites each holding an untyped `broker`
parameter (session_runner carried its own inline `_Broker` protocol with
``legs: Any`` — the exact parameter that carried the production
leg-conversion bug, unchecked).

Two protocols, deliberately split by capability (a reconciler that only
reads orders must not be forced to implement placement — and handing the
recovery path a placement-capable object would be a live-order surface it
has no business holding):

- :class:`OrderReader` — the RECOVERY surface: look an order up by the
  deterministic client id. All the reconciler needs.
- :class:`SleeveBroker` — the full producer surface: place a multi-leg
  package and poll its nested state, plus everything OrderReader has.

Exception contract (mirrors ``sibyl.exchanges.alpaca.client``): lookups
raise ``ContractNotFoundError`` when the venue answers ABSENT (the
reconciler's ``not_found_exceptions`` wiring names this type); placement
raises ``ValueError`` on packages the venue would reject anyway (local
preflight), ``OrderRejectedError`` on server-side rejection (422 — incl. a
re-used client_order_id), ``InsufficientBalanceError`` on buying-power
rejections; any transport failure surfaces as the client's own error
family. Conformance is enforced two ways: mypy checks every annotated call
site, and the shared test fake asserts structural conformance in
``tests/unit/trading/sleeves/test_broker_seam.py`` — the one deliberate
bridge between P4's fake and this seam.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from sibyl.exchanges.alpaca.client import OptionLeg
from sibyl.markets.base import Order, Side


@runtime_checkable
class OrderReader(Protocol):
    """The recovery surface: resolve an order by its deterministic client id.

    Raises ``ContractNotFoundError`` when the venue answers that no such
    order exists — the type the reconciler's 404-vs-unreachable epistemics
    key on.
    """

    async def get_order_by_client_id(self, client_order_id: str) -> dict: ...


@runtime_checkable
class SleeveBroker(OrderReader, Protocol):
    """The full producer surface.

    ``legs`` is ``Sequence[OptionLeg]`` and ``side`` is ``Side`` ON PURPOSE
    (never ``Any``): these are the two parameters that carried the
    leg-conversion bug — every ad-hoc fake accepted dicts, so 19 green
    tests hid an unsubmittable producer. The type now refuses at check
    time what the wire refuses at run time.
    """

    async def place_multileg_options_order(
        self,
        *,
        legs: Sequence[OptionLeg],
        qty: int,
        net_price_cents: int,
        side: Side,
        order_id: str = "",
    ) -> Order: ...

    async def get_order_raw(self, order_id: str) -> dict: ...
