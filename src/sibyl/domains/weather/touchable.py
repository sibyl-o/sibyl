"""Side, executable price and Kelly fraction against the price you can trade.

Every weather strategy computed ``market_cents = (yes_bid + yes_ask) // 2`` and
derived edge, side, Kelly fraction and order price from that mid. You cannot
trade at the mid: a YES buy pays the ASK, a NO buy costs ``100 - BID``. So edge
was overstated by half the spread on every entry, and Kelly was sized off a price
no order would ever get.

That was harmless while the spread was SYNTHETIC. With no real quote installed,
``best_bid``/``best_ask`` were ``mid ± half_spread`` around a model-derived mid —
the mid was the only meaningful number and the spread was invented, so pricing
against it lost nothing. It stops being harmless the moment a real two-sided
quote arrives. On thin weather books, routinely 10-15c wide near resolution, half
the spread can be the entire "edge".

``trading/directional.py::compute_touchable_edge`` already carries the edge math
and is reused here rather than restated. It reaches only ``DirectionalStrategy``
via ``use_touchable_edge``; the weather strategies are not directional and each
carried its own copy of the mid version.

The Kelly formulas the strategies already used were structurally correct and fed
the wrong price — ``(p - c) / (1 - c)`` for YES and ``(c - p) / c`` for NO, with
``c`` the MID on both sides. The fix is the price, not the formula: ``c`` is
``ask/100`` for a YES entry and ``bid/100`` for a NO entry.
"""

from __future__ import annotations

from dataclasses import dataclass

from sibyl.trading.directional import compute_touchable_edge

__all__ = ["TouchableEntry", "quote_provenance", "touchable_entry"]


@dataclass(frozen=True)
class TouchableEntry:
    """An entry priced against the touch, or nothing at all."""

    side_yes: bool
    #: What the order actually pays: the ask for YES, ``100 - bid`` for NO.
    price_cents: int
    #: Gross edge against that executable price, always positive.
    edge_cents: int
    kelly_fraction: float
    #: The touch this entry was priced against, as read at PRICING time.
    #:
    #: The trader's `_stamp_quote_metadata` re-samples `quote_quality()` after
    #: `on_market_data` returns — a second sample of a time-varying value, where
    #: only the first one set the price. The two can disagree in the dangerous
    #: direction: priced against the synthetic fallback, then a sweep installs a
    #: fresh quote before the stamp, and the ledger claims a real basis for a
    #: synthetic trade. Carrying the touch lets the strategy record what it
    #: actually used; `setdefault` in the stamp then preserves it, which is the
    #: contract `directional.py` already follows.
    #:
    #: `None` on a side means that side was absent — never fabricated.
    bid_cents: int | None = None
    ask_cents: int | None = None


def touchable_entry(
    *,
    model_prob: float,
    bid_cents: int | None,
    ask_cents: int | None,
) -> TouchableEntry | None:
    """The executable entry implied by ``model_prob`` against a two-sided quote.

    Returns ``None`` when there is no touchable edge — including the case the mid
    version invents, where the model sits INSIDE the spread and looks profitable
    against a price neither side can trade.
    """
    # A probability of exactly 0 or 1 is a degenerate model output, not a
    # certainty worth max-sizing on: Kelly at p=1 is 1.0 before any cap. The
    # mid-based code guarded `0 < prob < 1` and dropping that guard would have
    # let a model that dumps 0/1 take the largest position it is allowed.
    if not 0.0 < float(model_prob) < 1.0:
        return None

    bid = None if bid_cents is None else int(bid_cents)
    ask = None if ask_cents is None else int(ask_cents)
    if bid is not None and ask is not None and bid > ask:
        return None
    if bid is None and ask is None:
        return None

    model_cents = round(float(model_prob) * 100)

    # ONE-SIDED BOOKS ARE STILL TRADEABLE ON THE SIDE THAT EXISTS. Requiring both
    # sides refused a take that was actually available — bid 50, no ask, model
    # 0.30 can hit the bid — and weather books go one-sided routinely near
    # expiry and off-hours, so a both-or-nothing rule goes quiet exactly when the
    # forecast edge is largest.
    if bid is not None and ask is not None:
        signed = compute_touchable_edge(model_cents, bid, ask)
    elif ask is not None:
        signed = model_cents - ask if model_cents > ask else 0
    elif bid is not None:
        signed = -(bid - model_cents) if model_cents < bid else 0
    else:  # pragma: no cover - both-None is rejected above
        return None
    if signed == 0:
        return None

    if signed > 0:
        assert ask is not None
        # YES entry pays the ask. A 100c ask has no upside left and would make
        # the Kelly denominator zero.
        c = ask / 100.0
        if c >= 1.0:
            return None
        return TouchableEntry(
            side_yes=True,
            price_cents=ask,
            edge_cents=signed,
            kelly_fraction=max(0.0, (float(model_prob) - c) / (1.0 - c)),
            bid_cents=bid,
            ask_cents=ask,
        )

    # NO entry costs `100 - bid` and is worth `100 - model`. Its Kelly reduces to
    # the YES form with c = bid/100: ((1-p) - (100-bid)/100) / (1 - (100-bid)/100).
    assert bid is not None
    # The mirror of the YES `ask >= 100` rejection: a 0 bid leaves no downside to
    # win, and would divide by zero.
    c = bid / 100.0
    if c <= 0.0:
        return None
    return TouchableEntry(
        side_yes=False,
        price_cents=100 - bid,
        edge_cents=-signed,
        kelly_fraction=max(0.0, (c - float(model_prob)) / c),
        bid_cents=bid,
        ask_cents=ask,
    )


def quote_provenance(market_data: object, entry: TouchableEntry) -> dict[str, object]:
    """Metadata describing WHAT this decision priced against.

    Emits the touch ONLY when it is a real, fresh, two-sided venue quote. A paper
    book always returns a bid and an ask — substituting a synthetic
    `mid ± half_spread` when no fresh quote is installed — so stamping them
    unconditionally would record invented numbers in columns whose contract is
    "this decision priced against a real market".

    KEYS ARE OMITTED, not set to None. `setdefault` and `in` both treat a None
    value as present, so a placeholder would block the trader's fallback marker
    and leave the row silently unlabelled — which is how the marker became
    unreachable for the whole weather book once the strategies started stamping.

    The timestamp comes from the same snapshot as the prices, so a later re-read
    cannot splice a fresh `quote_observed_at` onto a stale touch.

    ``quote_basis`` is always present and states the verdict outright. Omitting
    keys is not enough on its own: the trader's fallback stamp runs afterwards
    and cannot distinguish "this strategy declined to stamp" from "this strategy
    does not stamp", so it filled the gap from a second read and recorded a
    synthetic-priced decision as real. A decision-time basis is FINAL, and saying
    so explicitly gives the trader something to respect instead of a hole.
    """
    fresh = getattr(market_data, "quote_fresh", None)
    if entry.bid_cents is None or entry.ask_cents is None:
        return {"quote_basis": "one_sided", "quote_source": "one_sided"}
    if fresh is None:
        # The producer asserted nothing. Nine of the ten `MarketData` construction
        # sites are exchange adapters with no notion of quote freshness to report,
        # so reading their silence as `synthetic_stale` would put a specific,
        # false claim in the mouth of a producer that handed over a genuine venue
        # quote. Non-recording either way — the touch is still not stamped — but
        # the row says "unknown" instead of asserting a staleness nobody measured.
        return {
            "quote_basis": "provenance_unknown",
            "quote_source": "provenance_unknown",
        }
    if not fresh:
        return {"quote_basis": "synthetic_stale", "quote_source": "synthetic_stale"}
    return {
        "quote_basis": "real_fresh",
        # Every branch names a source, so "has a source" uniformly means "a
        # decision was rendered" rather than the caller inferring it from which
        # keys happen to be absent.
        "quote_source": "real_fresh",
        "quote_bid_cents": entry.bid_cents,
        "quote_ask_cents": entry.ask_cents,
        "quote_observed_at": getattr(market_data, "quote_observed_at", None),
    }
