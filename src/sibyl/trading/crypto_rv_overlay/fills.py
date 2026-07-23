"""Phase-C conservative fill simulation: assume-fill-at-quote + anti-pickoff guard.

This is a POLL-CADENCE approximation of the spec's "500ms pickoff guard" — the
soak polls every few minutes (see scripts/run_crypto_rv_soak.py), not
continuously, so genuine sub-second requote detection isn't available. Instead:
a PendingFill is proposed at cycle N's quote; it is confirmed or marked
picked-off at cycle N+1 by comparing against the fresh quote for the same
contract. This is a deliberately conservative approximation, documented here,
not a silent shortcut — see docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md
Phase C "Fills" for the full spec.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Side = Literal["yes", "no"]

_PICKOFF_TOLERANCE_CENTS = 1


@dataclass(frozen=True)
class PendingFill:
    """A taker decision awaiting requote confirmation on the NEXT poll cycle."""

    contract_id: str
    side: Side
    quote_price_cents: int  # the price we'd have paid: ask (yes) or 100-bid (no)
    quote_bid_cents: int
    quote_ask_cents: int
    size_cents: int
    requested_contracts: int  # the propose-time contract count -- SSOT, see confirm-side callers
    proposed_at: float  # monotonic


@dataclass(frozen=True)
class FillResult:
    filled: bool
    fill_price_cents: int | None
    picked_off: bool
    reason: str


def propose_fill(
    *,
    contract_id: str,
    side: Side,
    bid_cents: int,
    ask_cents: int,
    size_cents: int,
    visible_depth_contracts: int,
    requested_contracts: int,
    now_monotonic: float,
) -> PendingFill | None:
    """Phase 1: propose a fill at the current quote, gated on displayed depth.

    Returns None (no fill proposed) if the requested size exceeds displayed
    depth — the spec allows size <= displayed depth OR fill_probability >=
    0.90; this harness takes the simpler, more conservative depth-only gate
    rather than assuming a fill probability without a depth model.
    """
    if requested_contracts > visible_depth_contracts:
        return None
    price = ask_cents if side == "yes" else (100 - bid_cents)
    return PendingFill(
        contract_id=contract_id,
        side=side,
        quote_price_cents=price,
        quote_bid_cents=bid_cents,
        quote_ask_cents=ask_cents,
        size_cents=size_cents,
        requested_contracts=requested_contracts,
        proposed_at=now_monotonic,
    )


def confirm_fill(
    pending: PendingFill, *, requote_bid_cents: int, requote_ask_cents: int
) -> FillResult:
    """Phase 2: confirm or mark picked-off against the next cycle's quote.

    Picked off if the quote crossed (a stale/bad snapshot) or moved AGAINST us
    by more than 1c since proposal — fill at the MOVED price (the anti-pickoff
    guard: never silently fill at the stale, favorable price). A quote that
    moved in our favor still fills at the ORIGINAL price (we don't chase).
    """
    if requote_ask_cents <= requote_bid_cents:
        return FillResult(
            filled=False, fill_price_cents=None, picked_off=True, reason="crossed_requote"
        )

    moved_price = requote_ask_cents if pending.side == "yes" else (100 - requote_bid_cents)
    moved_against = moved_price > pending.quote_price_cents + _PICKOFF_TOLERANCE_CENTS
    if moved_against:
        return FillResult(
            filled=True, fill_price_cents=moved_price, picked_off=True, reason="picked_off_requote"
        )
    return FillResult(
        filled=True,
        fill_price_cents=pending.quote_price_cents,
        picked_off=False,
        reason="filled_at_quote",
    )
