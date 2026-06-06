"""Production wiring for the daily MTM settler (WS-FLY FLY-2).

Bridges the broker-agnostic :class:`MarkToMarketSettler` (which takes a *sync*
``(contract_id, date) -> int | None`` fetcher) to a real futures client (whose
``get_settlement_price`` is *async* and takes a ``FutureInstrument``).

The async/sync gap is closed by **pre-fetching**: :func:`gather_settlement_prices`
awaits every held futures contract's official EOD settle once, returns a plain
``{contract_id: cents}`` dict, and :func:`build_mtm_settler` runs the settler with
a sync dict-backed fetcher — no event-loop-in-a-sync-callback gymnastics.

Pieces:
- :func:`make_instrument_id_resolver` — ``Position`` → ``"future:<exchange>:<cid>"``
  for futures, ``None`` otherwise (so the settler skips non-futures silently).
- :func:`gather_settlement_prices` — async pre-fetch of settle prices.
- :func:`build_mtm_settler` — assemble a settler from a bus + pre-gathered prices.

The daily job (``scripts/run_mtm_settle.py``) calls these after the CME settle
window (~21:30 UTC), then ``settler.settle(positions, today)``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date
from typing import Any

from sibyl.learning.mtm_settler import MarkToMarketSettler
from sibyl.learning.settlement_bus import SettlementBus
from sibyl.markets.base import Position
from sibyl.markets.futures_registry import FuturesContractRegistry

logger = logging.getLogger(__name__)


def _parse_futures(contract_id: str) -> tuple[str, str, int] | None:
    """``{ROOT}{MONTH}{YY}`` → ``(root, month_code, full_year)`` or None."""
    from sibyl.domains.futures.parser import FuturesContractParser

    meta = FuturesContractParser().parse(contract_id)
    if meta is None:
        return None
    return (meta.extra["root"], meta.extra["month_code"], 2000 + int(meta.extra["year_digits"]))


def _exchange_str(registry: FuturesContractRegistry, root: str) -> str:
    ex = registry.family(root).exchange
    return ex.value if hasattr(ex, "value") else str(ex)


def make_instrument_id_resolver(
    registry: FuturesContractRegistry | None = None,
) -> Callable[[Position], str | None]:
    """Return a resolver: ``Position`` → ``"future:<exchange>:<contract_id>"``.

    Returns ``None`` for any non-futures position (unknown root or non-futures
    contract shape) so :meth:`MarkToMarketSettler.settle` skips it — the held
    positions list mixes futures with equities/options/prediction-market legs.
    """
    reg = registry or FuturesContractRegistry()

    def _resolve(pos: Position) -> str | None:
        parsed = _parse_futures(pos.contract_id)
        if parsed is None:
            return None
        root = parsed[0]
        if not reg.has_family(root):
            return None
        return f"future:{_exchange_str(reg, root)}:{pos.contract_id}"

    return _resolve


async def gather_settlement_prices(
    client: Any,
    positions: list[Position],
    settlement_date: date,
    *,
    registry: FuturesContractRegistry | None = None,
) -> dict[str, int]:
    """Pre-fetch each held futures contract's official EOD settle (cents).

    Returns ``{contract_id: settle_cents}``, omitting contracts whose settle
    isn't published yet (the settler skips those) and non-futures positions.
    Resolves each contract_id to a ``FutureInstrument`` and awaits the client's
    ``get_settlement_price``. A per-contract fetch failure is logged and skipped
    — one stale contract never blocks the rest of the settle pass.
    """
    reg = registry or FuturesContractRegistry()
    out: dict[str, int] = {}
    for cid in {p.contract_id for p in positions if p.quantity != 0}:
        parsed = _parse_futures(cid)
        if parsed is None or not reg.has_family(parsed[0]):
            continue
        root, month_code, year = parsed
        try:
            instrument = reg.resolve(root, year, month_code)
            price = await client.get_settlement_price(instrument, settlement_date)
        except Exception:  # noqa: BLE001 — one bad contract must not abort the pass
            logger.warning("MtM: settle-price fetch failed for %s", cid, exc_info=True)
            continue
        if price is not None:
            out[cid] = int(price)
    return out


def build_mtm_settler(
    bus: SettlementBus,
    *,
    price_by_contract: dict[str, int],
    registry: FuturesContractRegistry | None = None,
    venue: str = "ibkr",
) -> MarkToMarketSettler:
    """Assemble a settler whose sync fetcher reads pre-gathered prices."""
    resolver = make_instrument_id_resolver(registry)

    def _fetch(contract_id: str, _settlement_date: date) -> int | None:
        return price_by_contract.get(contract_id)

    return MarkToMarketSettler(
        bus=bus,
        fetch_settlement_price=_fetch,
        resolve_instrument_id=resolver,
        venue=venue,
    )
