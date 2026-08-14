"""Phase-C sampler: evaluate one live bracket under one density variant through
the full 8-rule taker chain. Pure w.r.t. network I/O — callers (Task 9's
daemon) fetch live market dicts/spot/vol and hand them in here; nothing in
this module makes a network call.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from sibyl.domains.crypto.density_v18 import V18Density, density_source_for
from sibyl.domains.crypto.event_ladder import band_probability_single
from sibyl.learning.alpha_event_ledger import kalshi_fee_cents as _canonical_kalshi_fee_cents
from sibyl.trading.crypto_rv_overlay.as_state import AsStateTracker, CooldownTracker
from sibyl.trading.crypto_rv_overlay.fills import PendingFill
from sibyl.trading.crypto_rv_overlay.open_leg_store import load_from, save_to
from sibyl.trading.crypto_rv_overlay.rules import (
    Side,
    TakerDecision,
    bounded_size_cents,
    bracket_type_ok,
    cadence_of,
    confidence_asymmetry_side,
    edge_threshold_ok,
    kelly_size_cents,
    net_edge_cents_after_fees,
    spread_band_ok,
    staleness_ok,
)

# The depth-producer in scripts/run_crypto_rv_soak.py triggers on EXACTLY this
# reason (panel backfill 2026-08-06): a rename here would silently disable the
# lazy orderbook fetch and return the soak to n=0. Shared constant + a pin test
# make a rename redden tests instead of starving the soak.
ZERO_SIZE_REASON = "zero_size_after_bounds"

DensityVariant = Literal["v18", "lognormal"]


def _kalshi_fee_cents(price_cents: int, n_contracts: int) -> int:
    """Kalshi's taker fee, ``ceil(0.07·C·P·(1−P))`` on the order aggregate.

    Thin alias for :func:`sibyl.learning.alpha_event_ledger.kalshi_fee_cents` —
    the single home for the formula. This module previously carried its own
    ``round()``-per-contract copy (to avoid importing the live order-cost
    stack), and that copy modelled a fee of EXACTLY ZERO for
    ``price_cents <= 7`` or ``>= 93``: ``round(0.4557) == 0``. Rule 5's edge
    threshold subtracts this fee, so a marginal cheap-tail bracket cleared the
    gate on a fee the venue does charge — and the cheap tails are exactly where
    ADR-027's satellite mandate points (there the fee is 10-20% of premium).
    ``alpha_event_ledger`` imports no sibyl module at import time, so this
    couples nothing.
    """
    return _canonical_kalshi_fee_cents(price_cents, n_contracts)


@dataclass
class SamplerState:
    """Daemon-lifetime state: per-symbol AS/cooldown trackers + the ACTUAL open
    positions (not just a membership flag) keyed by (event_ticker,
    density_variant) — rule 7's no-pyramiding guard AND the settlement sweep
    (Task 9) both need the real OpenLeg (entry price, size, fees, expiry) to
    do their job, not a boolean. One ledger row is written per position, once,
    at SETTLEMENT time — see Task 9's settle_expired_positions for why
    decision-time rows are never written for traded positions (JSONL is
    append-only; there is no "update this row later" operation).

    ``open_legs_path``, when set, makes ``_open_legs`` durable across a
    daemon restart: ``mark_open``/``mark_closed`` persist to that sidecar
    synchronously (before returning), so a caller can never mark a position
    open/closed and forget to save -- the persist-on-change invariant lives
    HERE, not in the daemon loop. ``rehydrate()`` loads the sidecar back into
    ``_open_legs`` (call once, before the daemon's poll loop starts). Persist
    itself is a pure sidecar write (``open_leg_store.save_to``, fail-soft,
    never raises); the daemon's per-cycle try/except is the second line of
    defense, not the only one.

    ``_pending_fills`` is a SEPARATE, deliberately TRANSIENT store (mirroring
    ``_open_legs``'s key shape, ``(event_ticker, density_variant)``) for a
    ``fills.PendingFill`` proposed in cycle N and awaiting confirmation
    against cycle N+1's fresh quote (the cross-cycle anti-pickoff guard --
    see ``scripts/run_crypto_rv_soak.py::evaluate_and_open_positions``). It is
    NOT persisted to the sidecar and its accessors never call ``_persist()``:
    a restart simply drops any in-flight proposal, and the bracket (having no
    open position and no pending fill) is re-evaluated and re-proposed next
    cycle. Losing a pending fill writes NO ledger row (neither a trade nor a
    skip), so -- unlike a lost OPEN leg -- it introduces no asymmetric bias in
    the soak's paired PnL."""

    bankroll_cents: int
    open_legs_path: Path | None = None
    _as_trackers: dict[str, AsStateTracker] = field(default_factory=dict)
    _cooldown_trackers: dict[str, CooldownTracker] = field(default_factory=dict)
    _open_legs: dict[tuple[str, str], Any] = field(default_factory=dict)  # -> settlement.OpenLeg
    _pending_fills: dict[tuple[str, str], PendingFill] = field(default_factory=dict)

    def as_tracker(self, asset: str) -> AsStateTracker:
        return self._as_trackers.setdefault(asset, AsStateTracker())

    def cooldown_tracker(self, asset: str) -> CooldownTracker:
        return self._cooldown_trackers.setdefault(asset, CooldownTracker())

    def has_open_position(self, event_ticker: str, density_variant: DensityVariant) -> bool:
        return (event_ticker, density_variant) in self._open_legs

    def open_leg(self, event_ticker: str, density_variant: DensityVariant) -> Any | None:
        return self._open_legs.get((event_ticker, density_variant))

    def mark_open(self, event_ticker: str, density_variant: DensityVariant, leg: Any) -> None:
        """``leg`` is a ``settlement.OpenLeg`` — stored by the caller (Task 9)
        once a fill is confirmed, so the settlement sweep can later find it."""
        self._open_legs[(event_ticker, density_variant)] = leg
        self._persist()

    def mark_closed(self, event_ticker: str, density_variant: DensityVariant) -> None:
        self._open_legs.pop((event_ticker, density_variant), None)
        self._persist()

    def _persist(self) -> None:
        if self.open_legs_path is not None:
            save_to(self.open_legs_path, self._open_legs)

    def rehydrate(self) -> None:
        """Load the sidecar into ``_open_legs``. No-op with no path
        configured; a missing/corrupt sidecar loads as ``{}`` (fail-soft --
        see ``open_leg_store.load_from``), never raises."""
        if self.open_legs_path is not None:
            self._open_legs = load_from(self.open_legs_path)

    def open_legs_past_expiry(self, now: datetime) -> list[tuple[tuple[str, str], Any]]:
        """(key, leg) pairs whose leg.expiry has passed -- what the settlement
        sweep (Task 9) iterates each cycle."""
        return [(k, leg) for k, leg in self._open_legs.items() if leg.expiry <= now]

    def has_pending_fill(self, event_ticker: str, density_variant: DensityVariant) -> bool:
        return (event_ticker, density_variant) in self._pending_fills

    def pending_fill(
        self, event_ticker: str, density_variant: DensityVariant
    ) -> PendingFill | None:
        return self._pending_fills.get((event_ticker, density_variant))

    def mark_pending(
        self, event_ticker: str, density_variant: DensityVariant, pending: PendingFill
    ) -> None:
        """Deliberately does NOT persist -- see the class docstring: pending
        fills are transient, re-derived next cycle on a restart."""
        self._pending_fills[(event_ticker, density_variant)] = pending

    def clear_pending(self, event_ticker: str, density_variant: DensityVariant) -> None:
        self._pending_fills.pop((event_ticker, density_variant), None)

    def pending_items(self) -> list[tuple[tuple[str, str], PendingFill]]:
        """(key, pending) pairs for the confirm phase -- a snapshot list, not a
        live view, so the caller can safely ``clear_pending`` while iterating."""
        return list(self._pending_fills.items())


def _side_and_net_edge(
    market: dict[str, Any],
    *,
    bid_cents: int,
    ask_cents: int,
    spot: float,
    vol: float,
    tte: float,
    v18: dict[str, V18Density] | None,
    asset: str,
) -> tuple[Side | None, int | None, int | None]:
    """(side, net_edge_cents, entry_price_cents) for one bracket + variant.

    The ONE place the would-be direction and fee-netted edge are computed —
    shared by the live Rule-1/5 path and the Rule-2 skip instrumentation, so a
    recorded skip edge can never drift from the edge a trade would have used.
    ``side is None`` (model not more extreme than the market) ⇒ both other
    values are None.

    Fee note: Rule 5 works in CENTS PER CONTRACT (its 6c floor is a
    per-contract rent cushion) and the order quantity does not exist yet —
    Kelly sizes off this net edge. So the fee is deliberately the ONE-contract
    ceiling, not the order aggregate. That is the conservative direction: a
    per-contract ceiling over-, never under-, counts vs ceiling the aggregate
    (100 contracts at 7c is 46c, not 100c), and an over-counted fee can only
    make the gate refuse a trade, never wave one through. The ACTUAL fee
    booked on a fill is the aggregate — see run_crypto_rv_soak.py's Phase A.
    """
    p_above = density_source_for(asset, spot=spot, vol=vol, tte=tte, v18=v18)
    model_prob = band_probability_single(
        strike_type=market["strike_type"],
        floor=market.get("floor_strike"),
        cap=market.get("cap_strike"),
        p_above=p_above,
    )
    model_prob_cents = round(model_prob * 100)
    market_prob_cents = round((bid_cents + ask_cents) / 2)
    side = confidence_asymmetry_side(model_prob_cents, market_prob_cents)
    if side is None:
        return None, None, None
    entry_price_cents = ask_cents if side == "yes" else (100 - bid_cents)
    est_fee = _kalshi_fee_cents(entry_price_cents, n_contracts=1)
    net_edge = net_edge_cents_after_fees(
        model_prob_cents, entry_price_cents=entry_price_cents, side=side, fee_cents=est_fee
    )
    return side, net_edge, entry_price_cents


def evaluate_bracket(
    market: dict[str, Any],
    *,
    spot: float,
    vol: float,
    tte: float,
    v18: dict[str, V18Density] | None,
    density_variant: DensityVariant,
    state: SamplerState,
    now: datetime,
    now_monotonic: float,
    asset: str = "BTC",
) -> TakerDecision:
    """Run the full 8-rule chain (in spec order) for one bracket under one
    density variant. Rules are checked cheapest/most-decisive first so a skip
    short-circuits before the (slightly) more expensive edge/sizing math."""
    ticker = market["ticker"]
    event_ticker = market["event_ticker"]
    strike_type = market["strike_type"]

    # Rule 6: interior brackets only (MVP).
    if not bracket_type_ok(strike_type):
        return TakerDecision(should_trade=False, side=None, reason="bracket_type_not_between")

    # Rule 7 (no-pyramiding half): already holding this event under this variant.
    if state.has_open_position(event_ticker, density_variant):
        return TakerDecision(should_trade=False, side=None, reason="already_open_this_event")

    # Rule 4: AS-state halt.
    if state.as_tracker(asset).halted:
        return TakerDecision(should_trade=False, side=None, reason="as_halted")

    # Rule 8: cooldown.
    if state.cooldown_tracker(asset).in_cooldown(now_monotonic):
        return TakerDecision(should_trade=False, side=None, reason="cooldown_active")

    bid_cents = int(market["yes_bid"])
    ask_cents = int(market["yes_ask"])
    spread_cents = ask_cents - bid_cents

    # Rule 2: spread band. spread_cents rides every decision from here down —
    # 48% of soak skips were spread_out_of_band and the ledger couldn't say
    # whether the book was too TIGHT (<2c) or too WIDE (>8c), which is the
    # decisive fact for any future band recalibration (a pre-reg amendment).
    if not spread_band_ok(bid_cents, ask_cents):
        # Instrumentation only: 94% of soak skips land here, almost all on
        # 1c-spread books, and without the would-be edge the ledger cannot say
        # whether ANY divergence exists in the population the 2c floor
        # excludes — the missing fact for the band decision. Same helper as
        # the live path, so the recorded edge cannot drift from the traded
        # one. No gate reads it. Two guards (panel of #1803):
        # - conditioned on the SAME staleness predicate Rule 3 applies — a
        #   live trade never computes an edge on a stale quote, and
        #   model(fresh spot) vs a stale mid manufactures spurious divergence;
        # - fail-soft — this population never reached the density math before,
        #   so a degenerate bracket degrades to None, never breaks the row.
        skip_net_edge: int | None = None
        if staleness_ok(float(market.get("quote_age_seconds", 0.0)), cadence_of(ticker)):
            try:
                _, skip_net_edge, _ = _side_and_net_edge(
                    market,
                    bid_cents=bid_cents,
                    ask_cents=ask_cents,
                    spot=spot,
                    vol=vol,
                    tte=tte,
                    v18=v18,
                    asset=asset,
                )
            except Exception:  # noqa: BLE001 — diagnostic only, never gates
                skip_net_edge = None
        return TakerDecision(
            should_trade=False,
            side=None,
            reason="spread_out_of_band",
            net_edge_cents=skip_net_edge,
            spread_cents=spread_cents,
        )

    # Rule 3: staleness.
    cadence = cadence_of(ticker)
    quote_age = float(market.get("quote_age_seconds", 0.0))
    if not staleness_ok(quote_age, cadence):
        return TakerDecision(
            should_trade=False, side=None, reason="stale_quote", spread_cents=spread_cents
        )

    # Rule 1: confidence-asymmetry (the critical gate) + the fee-netted edge.
    side, net_edge, entry_price_cents = _side_and_net_edge(
        market,
        bid_cents=bid_cents,
        ask_cents=ask_cents,
        spot=spot,
        vol=vol,
        tte=tte,
        v18=v18,
        asset=asset,
    )
    if side is None:
        return TakerDecision(
            should_trade=False,
            side=None,
            reason="not_more_confident_than_market",
            spread_cents=spread_cents,
        )
    assert net_edge is not None and entry_price_cents is not None  # side ⇒ both

    # Rule 5: edge threshold with rent cushion.
    if not edge_threshold_ok(net_edge, spread_cents):
        return TakerDecision(
            should_trade=False,
            side=side,
            reason="edge_below_threshold",
            net_edge_cents=net_edge,
            spread_cents=spread_cents,
        )

    # Rule 7 (size half).
    edge_prob = net_edge / 100.0
    kelly = kelly_size_cents(
        edge_prob=edge_prob, price_cents=entry_price_cents, bankroll_cents=state.bankroll_cents
    )
    visible_depth = int(market.get("visible_depth_contracts", 0))
    size_cents = bounded_size_cents(
        kelly_cents=kelly, visible_depth_contracts=visible_depth, price_cents=entry_price_cents
    )
    if size_cents <= 0:
        return TakerDecision(
            should_trade=False,
            side=side,
            reason=ZERO_SIZE_REASON,
            net_edge_cents=net_edge,
            spread_cents=spread_cents,
        )

    return TakerDecision(
        should_trade=True,
        side=side,
        reason="all_rules_passed",
        net_edge_cents=net_edge,
        size_cents=size_cents,
        spread_cents=spread_cents,
    )
