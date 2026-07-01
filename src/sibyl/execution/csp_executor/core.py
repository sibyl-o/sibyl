"""Pure decision core for the Festina CSP executor.

``decide`` is a pure function: given the eligible conviction set, the live
option chains, the current book, and the risk limits/params, it returns the
puts to sell AND a first-class rejection for every name it skips and why.

The rejections are the antidote to the failure mode that hid the old bug: the
OCaml engine silently produced 0 candidates for 74 cycles and "0 orders" read
as healthy-idle. Here, ``eligible names but 0 orders`` is always explainable
from ``Decision.rejections`` — the shell alerts when that set is non-empty but
no order results.

Scope (v1): CSP SELLER ONLY. No wheel / roll / assignment / covered-call leg.
Money is integer cents. No floats on the money path.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields
from datetime import date

from sibyl.execution.csp_executor.conviction import Conviction
from sibyl.execution.csp_executor.greeks import PositionGreeks, short_put_greeks

DEFAULT_RATE = 0.04


@dataclass(frozen=True)
class CSPParams:
    """Strategy gates — mirror the OCaml csp_strategy defaults.

    ``params_version`` is the operator-bumped integer config label (NOT part of
    the ``csp_config_id`` hash — the hash is the automatic identity; the version
    is the human one). Together they key the per-config measurement series
    (``config_id``, ``params_version``) stamped onto every ledger row.
    """

    conviction_min: float = 0.60
    iv_rank_min: float = 50.0
    delta_target: float = 0.25  # absolute target put delta
    delta_band: tuple[float, float] = (-0.40, -0.15)  # acceptable put delta range
    min_dte: int = 21
    max_dte: int = 60
    min_bid_cents: int = 30  # per-share bid floor to enter at all
    min_premium_cents: int = 75  # per-share premium floor (OCaml parity)
    # Paper-realism: reject a put whose bid/ask spread exceeds this fraction of the
    # mid — a wide-spread illiquid contract makes the "fill at the bid" assumption
    # fantasy. Skipped when the ask is unknown (ask_cents == 0). Loose default so
    # only egregiously illiquid contracts are dropped.
    max_spread_pct: float = 0.50
    # Event-calendar hard gate (Tier-1 data coupling): when a scheduled FOMC / CPI /
    # earnings print falls inside the put's tenor, demand a RICHER IV-rank than the
    # base floor — don't sell cheap premium into known event variance. A gate, not an
    # optimization surface, so it can't overfit. Set == iv_rank_min to disable.
    event_iv_rank_floor: float = 70.0
    rate: float = DEFAULT_RATE
    params_version: int = 1


def csp_config_id(params: CSPParams) -> str:
    """Stable short identity for a CSP parameter config: ``csp-<8 hex>``.

    Hashes every field EXCEPT ``params_version`` (the version labels a config
    lineage; the hash identifies the exact gate values), so bumping the version
    without changing a gate keeps the same config_id, and any gate change —
    including a future field addition — produces a new one. Groups the trade
    ledger / measurement series per (config_id, params_version).
    """
    parts = [
        f"{f.name}={getattr(params, f.name)!r}"
        for f in fields(params)
        if f.name != "params_version"
    ]
    digest = hashlib.sha256("|".join(parts).encode()).hexdigest()[:8]
    return f"csp-{digest}"


@dataclass(frozen=True)
class RiskLimits:
    max_positions: int = 5
    max_csp_per_sector: int = 2


@dataclass(frozen=True)
class OptionQuote:
    """One put contract from the live chain (Alpaca). ``delta`` is the
    long-put delta (negative); supplied by the broker feed or computed by the
    shell before calling ``decide``. ``ask_cents`` (optional, 0 = unknown) is
    used only for the liquidity/spread gate — the executor sells at ``bid_cents``
    regardless (conservative paper fill, never the mid)."""

    occ_symbol: str
    expiry: date
    strike_cents: int
    bid_cents: int  # per share, integer cents — the sell-to-open fill price
    iv: float
    delta: float
    ask_cents: int = 0  # per share; 0 = unknown → spread gate skipped


@dataclass(frozen=True)
class ChainData:
    underlying: str
    spot_cents: int
    puts: tuple[OptionQuote, ...]


@dataclass(frozen=True)
class BookState:
    """Current open CSP book — which names already have a put sold, and the
    sector each was opened in (for the sector cap)."""

    active_tickers: frozenset[str] = frozenset()
    active_sectors: tuple[str, ...] = ()  # sector per active position


@dataclass(frozen=True)
class OrderIntent:
    ticker: str
    occ_symbol: str
    strike_cents: int
    expiry: date
    quantity: int
    limit_price_cents: int  # per share
    est_premium_cents: int  # per contract = limit_price_cents * 100
    greeks: PositionGreeks
    iv_rank: float | None = None  # regime tag at open — flows to the settled trade
    dte: int | None = None
    # Config identity — stamped by ``decide`` from its params so every downstream
    # ledger row is groupable per (config_id, params_version). "" = unstamped/legacy.
    config_id: str = ""
    params_version: int = 1


@dataclass(frozen=True)
class Rejection:
    ticker: str
    reason: str


@dataclass(frozen=True)
class Decision:
    orders: list[OrderIntent] = field(default_factory=list)
    rejections: list[Rejection] = field(default_factory=list)

    @property
    def book_greeks(self) -> PositionGreeks:
        total = PositionGreeks(0.0, 0.0, 0.0, 0.0)
        for o in self.orders:
            total = total + o.greeks
        return total


def _event_in_tenor(
    ticker: str,
    today: date,
    expiry: date,
    market_event_dates: frozenset[date],
    earnings_dates: Mapping[str, tuple[date, ...]],
) -> bool:
    """True if a market-wide (FOMC/CPI) or per-ticker earnings event falls strictly
    after ``today`` and on/before ``expiry`` — i.e. inside the put's tenor."""
    if any(today < d <= expiry for d in market_event_dates):
        return True
    return any(today < d <= expiry for d in earnings_dates.get(ticker, ()))


def _select_put(chain: ChainData, params: CSPParams, today: date) -> OptionQuote | None:
    lo, hi = params.delta_band
    eligible = [
        q
        for q in chain.puts
        if lo < q.delta < hi
        and q.bid_cents >= params.min_bid_cents
        and params.min_dte <= (q.expiry - today).days <= params.max_dte
    ]
    if not eligible:
        return None
    # Closest to the absolute delta target (put delta is negative).
    return min(eligible, key=lambda q: abs(q.delta + params.delta_target))


def decide(
    conviction: Sequence[Conviction],
    chains: Mapping[str, ChainData],
    book: BookState,
    limits: RiskLimits,
    params: CSPParams,
    *,
    today: date,
    iv_rank: Mapping[str, float] | None = None,
    sector_of: Mapping[str, str] | None = None,
    market_event_dates: frozenset[date] | None = None,
    earnings_dates: Mapping[str, tuple[date, ...]] | None = None,
) -> Decision:
    """Decide which cash-secured puts to sell. Pure; no IO.

    ``iv_rank`` (per underlying) gates on premium richness when available; if a
    ticker is absent the IV-rank gate is skipped (the shell decides whether to
    supply it — we do NOT silently treat missing IV-rank as 0, which would
    reject everything). ``sector_of`` maps each candidate to its GICS sector
    for the per-sector cap; absent ⇒ "_unmapped" and the sector cap collapses
    to the global ``max_positions`` limit.
    """
    iv_rank = iv_rank or {}
    sector_of = sector_of or {}
    market_event_dates = market_event_dates or frozenset()
    earnings_dates = earnings_dates or {}
    orders: list[OrderIntent] = []
    rejections: list[Rejection] = []
    cfg_id = csp_config_id(params)  # one config per decide pass — hash once

    # Seed sector counts from the existing book so the cap spans cycles.
    sector_counts: dict[str, int] = {}
    for sec in book.active_sectors:
        sector_counts[sec] = sector_counts.get(sec, 0) + 1

    slot_budget = limits.max_positions - len(book.active_tickers)

    # Highest conviction first.
    for c in sorted(conviction, key=lambda x: x.composite, reverse=True):
        t = c.ticker
        if t in book.active_tickers:
            rejections.append(Rejection(t, "already has an open CSP"))
            continue
        if c.composite < params.conviction_min:
            rejections.append(
                Rejection(t, f"composite {c.composite:.2f} < {params.conviction_min}")
            )
            continue
        if t in iv_rank and iv_rank[t] < params.iv_rank_min:
            rejections.append(Rejection(t, f"iv_rank {iv_rank[t]:.0f} < {params.iv_rank_min:.0f}"))
            continue
        chain = chains.get(t)
        if chain is None or not chain.puts:
            rejections.append(Rejection(t, "no option chain / no puts"))
            continue
        put = _select_put(chain, params, today)
        if put is None:
            rejections.append(Rejection(t, "no put in delta band / DTE / bid floor"))
            continue
        if put.bid_cents < params.min_premium_cents:
            rejections.append(
                Rejection(t, f"premium {put.bid_cents}c/sh < {params.min_premium_cents}c")
            )
            continue
        if params.max_spread_pct > 0 and put.ask_cents > 0:
            mid = (put.bid_cents + put.ask_cents) / 2.0
            spread_pct = (put.ask_cents - put.bid_cents) / mid if mid > 0 else 1.0
            if spread_pct > params.max_spread_pct:
                rejections.append(
                    Rejection(
                        t, f"spread {spread_pct:.0%} > {params.max_spread_pct:.0%} (illiquid)"
                    )
                )
                continue
        if params.event_iv_rank_floor > params.iv_rank_min and _event_in_tenor(
            t, today, put.expiry, market_event_dates, earnings_dates
        ):
            ivr = iv_rank.get(t)
            if ivr is None or ivr < params.event_iv_rank_floor:
                have = f"{ivr:.0f}" if ivr is not None else "n/a"
                rejections.append(
                    Rejection(
                        t,
                        f"event (FOMC/CPI/earnings) in tenor — need iv_rank ≥ "
                        f"{params.event_iv_rank_floor:.0f} (have {have})",
                    )
                )
                continue
        if len(orders) >= slot_budget:
            rejections.append(Rejection(t, f"max_positions reached (budget {slot_budget})"))
            continue
        sector = sector_of.get(t, "_unmapped")
        if sector != "_unmapped" and sector_counts.get(sector, 0) >= limits.max_csp_per_sector:
            rejections.append(Rejection(t, f"sector cap: {sector} has {limits.max_csp_per_sector}"))
            continue

        tte = max((put.expiry - today).days, 1) / 365.25
        greeks = short_put_greeks(
            spot=chain.spot_cents / 100.0,
            strike=put.strike_cents / 100.0,
            tte_years=tte,
            iv=put.iv,
            rate=params.rate,
            contracts=1,
        )
        orders.append(
            OrderIntent(
                ticker=t,
                occ_symbol=put.occ_symbol,
                strike_cents=put.strike_cents,
                expiry=put.expiry,
                quantity=1,
                limit_price_cents=put.bid_cents,
                est_premium_cents=put.bid_cents * 100,
                greeks=greeks,
                iv_rank=iv_rank.get(t),
                dte=(put.expiry - today).days,
                config_id=cfg_id,
                params_version=params.params_version,
            )
        )
        sector_counts[sector] = sector_counts.get(sector, 0) + 1

    return Decision(orders=orders, rejections=rejections)
