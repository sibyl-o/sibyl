"""Synthetic position seeder for the D0 hedging dry-run (Phase 3 / WS-D).

A hedger is a no-op without a position to hedge (see the ADR-012 addendum). In
D0 — before any live broker is wired — we **seed a synthetic book**: the
*companion option-opener* writes its option leg into the canonical book
(:mod:`sibyl.ipc.book_state`), tagged with a ``leg_group_id``. A hedger then
reads that book, computes the underlying hedge for the option's delta, and (in
later phases) appends its hedge leg under the **same** ``leg_group_id`` — so the
opener + hedge are one net-Greeks exposure unit.

This module produces only the **opener** leg (the thing to hedge); the hedge is
the hedger's job. Three canonical scenarios mirror the three paper hedger
configs (BTC/ETH deep-hedger, SPY equity overlay) — **but with forward,
non-expired expiries**: the configs pin stale legs (``BTC-28MAR26``,
``SPY250620``) that the scoping flagged as deploy-time-refresh items, so a
synthetic *today* seed must never reuse an expired strike.

D0 dry-run, end to end::

    writer = BookWriter(writer_id="book-seed")
    seed_book(writer, CANONICAL_SCENARIOS["btc_call"]())
    state = BookReader().read()                       # hedger reads this
    net = net_greeks_by_leg_group(state, pricer)      # derives Greeks to hedge
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from sibyl.ipc.book_state import BookPosition, BookState, BookWriter

#: Default forward tenor for a synthetic opener leg, so a *today* seed is always
#: live (the stale config legs are a separate deploy-time concern).
DEFAULT_TENOR_DAYS = 90

#: US-listed equity options are 100 shares/contract; Deribit crypto options are
#: 1 unit/contract.
EQUITY_OPTION_MULTIPLIER = 100
CRYPTO_OPTION_MULTIPLIER = 1


def _today() -> date:
    return date.today()


def option_opener_leg(
    *,
    underlying: str,
    option_type: str,
    strike_cents: int,
    premium_cents: int,
    expiry: date,
    quantity: int = 1,
    multiplier: int = EQUITY_OPTION_MULTIPLIER,
    leg_group_id: str,
) -> BookPosition:
    """Build the opener's option leg as a :class:`BookPosition` (integer cents).

    ``instrument_id`` is a stable, informative canonical id
    (``option:<UND>-<ISO>-<strike$>-<C|P>``); no parser consumes it in D0, so the
    exact format is descriptive, not load-bearing. The ``leg_group_id`` is what
    binds this opener to the hedge a hedger will add.
    """
    if option_type not in ("call", "put"):
        raise ValueError(f"option_type must be 'call' or 'put', got {option_type!r}")
    cp = "C" if option_type == "call" else "P"
    strike_dollars = strike_cents // 100
    instrument_id = f"option:{underlying}-{expiry.isoformat()}-{strike_dollars}-{cp}"
    return BookPosition(
        instrument_id=instrument_id,
        quantity=quantity,
        avg_price_cents=premium_cents,
        multiplier=multiplier,
        kind="option",
        leg_group_id=leg_group_id,
        underlying=underlying,
        option_type=option_type,
        strike_cents=strike_cents,
        expiry=expiry.isoformat(),
    )


@dataclass(frozen=True)
class SeedScenario:
    """A named synthetic book: the opener positions + the spots they reference."""

    name: str
    positions: tuple[BookPosition, ...]
    spot_by_underlying: dict[str, int] = field(default_factory=dict)
    note: str = ""


def btc_call(*, as_of: date | None = None) -> SeedScenario:
    """Deep-hedger crypto scenario: long 1 BTC call (Deribit-style, 1 BTC/contract)."""
    expiry = (as_of or _today()) + timedelta(days=DEFAULT_TENOR_DAYS)
    leg = option_opener_leg(
        underlying="BTC",
        option_type="call",
        strike_cents=100_000_00,  # $100,000 strike
        premium_cents=5_000_00,  # ~$5,000 premium
        expiry=expiry,
        multiplier=CRYPTO_OPTION_MULTIPLIER,
        leg_group_id="btc-deep-hedger",
    )
    return SeedScenario(
        name="btc_call",
        positions=(leg,),
        spot_by_underlying={"BTC": 90_000_00},  # ~$90,000 spot
        note="Deep-hedger BTC call opener; hedger shorts BTC perp to neutralize delta.",
    )


def eth_call(*, as_of: date | None = None) -> SeedScenario:
    """Deep-hedger crypto scenario: long 1 ETH call (1 ETH/contract)."""
    expiry = (as_of or _today()) + timedelta(days=DEFAULT_TENOR_DAYS)
    leg = option_opener_leg(
        underlying="ETH",
        option_type="call",
        strike_cents=4_000_00,  # $4,000 strike
        premium_cents=300_00,  # ~$300 premium
        expiry=expiry,
        multiplier=CRYPTO_OPTION_MULTIPLIER,
        leg_group_id="eth-deep-hedger",
    )
    return SeedScenario(
        name="eth_call",
        positions=(leg,),
        spot_by_underlying={"ETH": 3_500_00},  # ~$3,500 spot
        note="Deep-hedger ETH call opener; hedger shorts ETH perp to neutralize delta.",
    )


def spy_put(*, as_of: date | None = None) -> SeedScenario:
    """Equity-overlay scenario: long 1 SPY protective put (100 shares/contract)."""
    expiry = (as_of or _today()) + timedelta(days=DEFAULT_TENOR_DAYS)
    leg = option_opener_leg(
        underlying="SPY",
        option_type="put",
        strike_cents=450_00,  # $450 strike
        premium_cents=8_00,  # ~$8 premium
        expiry=expiry,
        multiplier=EQUITY_OPTION_MULTIPLIER,
        leg_group_id="spy-equity-overlay",
    )
    return SeedScenario(
        name="spy_put",
        positions=(leg,),
        spot_by_underlying={"SPY": 455_00},  # ~$455 spot
        note="Equity-overlay SPY put opener; ES beta-hedge offsets residual delta.",
    )


#: Factories (not instances) so each call re-derives a forward, non-expired leg.
CANONICAL_SCENARIOS = {
    "btc_call": btc_call,
    "eth_call": eth_call,
    "spy_put": spy_put,
}


def seed_book(writer: BookWriter, scenario: SeedScenario, *, now: str | None = None) -> BookState:
    """Publish *scenario* to the canonical book via *writer*.

    Returns the written :class:`BookState`. Idempotent only in the sense that
    re-seeding advances ``sequence`` and replaces the book — the seeder is the
    single writer in D0 (``writer_id="book-seed"`` by convention).
    """
    return writer.write(list(scenario.positions), dict(scenario.spot_by_underlying), now=now)
