"""Phase-C taker rules (panel-designed).

See docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md.

Pure, stateless gates 1/2/3/5/6/7 from the MVP taker rule set. Rules 4 (AS-state
halt) and 8 (realized-AS cooldown) are STATEFUL and live in as_state.py — they
need rolling history a pure function can't hold.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Side = Literal["yes", "no"]
Cadence = Literal["hourly", "daily"]


@dataclass(frozen=True)
class TakerDecision:
    """The result of running the full rule chain on one bracket + density variant."""

    should_trade: bool
    side: Side | None
    reason: str
    #: Fee-netted model-vs-market edge. Present on any row where the density
    #: math ran — INCLUDING spread_out_of_band skip rows (diagnostic, 2026-08-14)
    #: — so its presence does NOT mean the row reached Rule 5 or traded. Key on
    #: ``should_trade`` / ``reason`` / ``side``, never on this field's presence.
    net_edge_cents: int | None = None
    size_cents: int | None = None
    #: bid-ask spread at decision time — populated once the book is read, so
    #: the soak ledger can distinguish too-tight (<2c, deliberate pickoff
    #: avoidance) from too-wide (>8c, illiquid) spread_out_of_band skips.
    #: Instrumentation only; no gate reads it.
    spread_cents: int | None = None


def cadence_of(ticker: str) -> Cadence:
    """Daily iff the Kalshi series prefix ends in ``D`` (KXBTCD, and a future
    KXETHD/etc.); KXBTC-*/KXETH-* are hourly. Panel-review fix: the prior
    ``startswith("KXBTCD")`` hard-coded BTC as the only daily series, so a daily
    ETH bracket would be mis-classified hourly and then fail the 1.5s staleness
    gate (Rule 3), silently excluding it from the soak. Series are a fixed
    whitelist (CRYPTO_SERIES), so the trailing-``D`` daily convention is safe."""
    return "daily" if ticker.split("-")[0].endswith("D") else "hourly"


def confidence_asymmetry_side(model_prob_cents: int, market_prob_cents: int) -> Side | None:
    """Rule 1 (the critical gate): trade only where the model is MORE extreme
    than the market in the trade direction. Returns the side to trade, or None
    if the model is less extreme than the market (toxic direction — skip)."""
    if model_prob_cents > market_prob_cents and model_prob_cents > 50:
        return "yes"
    if model_prob_cents < market_prob_cents and model_prob_cents < 50:
        return "no"
    return None


def spread_band_ok(bid_cents: int, ask_cents: int) -> bool:
    """Rule 2: trade only spread in [2,8]c. Tighter -> informed LP (pickoff);
    wider -> LP defending against something."""
    spread = ask_cents - bid_cents
    return 2 <= spread <= 8


def staleness_ok(quote_age_seconds: float, cadence: Cadence) -> bool:
    """Rule 3: quote age < 1.5s (hourly) / < 60s (daily)."""
    limit = 1.5 if cadence == "hourly" else 60.0
    return quote_age_seconds < limit


def bracket_type_ok(strike_type: str) -> bool:
    """Rule 6: interior `between` brackets ONLY for the MVP — tails are where
    information events live; v18's calibration edge is in the interior where
    vol-scaling dominates."""
    return strike_type == "between"


def net_edge_cents_after_fees(
    model_prob_cents: int, *, entry_price_cents: int, side: Side, fee_cents: int
) -> int:
    """Gross edge (model vs the price you'd actually pay) minus round-trip fees.

    ``entry_price_cents`` is the price you'd pay to take the trade: the ask for
    a YES buy, or (100 - bid) for a NO buy (Kalshi NO contracts settle at
    100 minus the YES price).
    """
    gross = (
        model_prob_cents - entry_price_cents
        if side == "yes"
        else (100 - model_prob_cents) - entry_price_cents
    )
    return gross - fee_cents


def edge_threshold_ok(net_edge_cents: int, spread_cents: int) -> bool:
    """Rule 5: net_edge >= max(6c, 1.5x spread) — the rent cushion."""
    return net_edge_cents >= max(6, round(1.5 * spread_cents))


def kelly_size_cents(
    *, edge_prob: float, price_cents: int, bankroll_cents: int, kelly_fraction_cap: float = 0.25
) -> int:
    """Bounded-Kelly stake in cents, before the depth/per-leg/per-event caps.

    ``edge_prob``: model probability minus market price as a 0-1 probability
    delta. Standard binary Kelly for a bet priced at p in (0,1): f* =
    edge/(1-p), capped at ``kelly_fraction_cap`` of bankroll (matches the
    conservative sizing convention other Sibyl strategies use).
    """
    p = price_cents / 100.0
    if p <= 0.0 or p >= 1.0 or edge_prob <= 0:
        return 0
    f = min(edge_prob / (1.0 - p), kelly_fraction_cap)
    return max(0, round(f * bankroll_cents))


def bounded_size_cents(
    *,
    kelly_cents: int,
    visible_depth_contracts: int,
    price_cents: int,
    max_leg_cents: int = 2_500,  # $25/leg
) -> int:
    """Rule 7: min(bounded-Kelly, 0.25 x visible depth, $25/leg)."""
    depth_cap_cents = round(0.25 * visible_depth_contracts * price_cents)
    return max(0, min(kelly_cents, depth_cap_cents, max_leg_cents))
