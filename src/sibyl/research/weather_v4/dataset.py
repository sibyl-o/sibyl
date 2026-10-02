"""Reading the venue's record for one falsifier event (FALSIFIER_PREREG rev 3 §1-§3).

A leg is one market of an event: its strike geometry from the venue's market record, and its
hourly candles' close ``yes_bid``/``yes_ask`` in integer cents. The two candle routes name the
fields differently (historical ``close``; live and batch ``close_dollars``; both dollar strings,
#2445's F12 correction), and an empty side reads as 0 (bid) or 100 (ask).

LABEL-BLIND: a leg carries the venue's ``result`` string verbatim and nothing here reads it.
Labels are resolved only by the TRAIN′ fit and by the one scoring batch (§7 step 4).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

_HALF = 0.5


def cents(value: str | None) -> int | None:
    """A candle's dollar string ("0.7200") as integer cents, or None."""
    if value is None:
        return None
    return int((Decimal(value) * 100).to_integral_value())


def _close(side: dict | None) -> int | None:
    if not side:
        return None
    raw = side.get("close_dollars", side.get("close"))
    return cents(raw)


@dataclass(frozen=True)
class Leg:
    ticker: str
    strike_type: str
    floor_strike: float | None
    cap_strike: float | None
    result: str | None  # verbatim; never read by the build
    quotes: dict[int, tuple[int | None, int | None]]  # end_period_ts -> (bid, ask) cents

    @property
    def interval(self) -> tuple[float, float]:
        """§3's continuous cell: between [a, b] -> [a-0.5, b+0.5); less c -> (-inf, c-0.5);
        greater f -> [f+0.5, inf)."""
        if (
            self.strike_type == "between"
            and self.floor_strike is not None
            and self.cap_strike is not None
        ):
            return self.floor_strike - _HALF, self.cap_strike + _HALF
        if self.strike_type == "less" and self.cap_strike is not None:
            return -math.inf, self.cap_strike - _HALF
        if self.strike_type == "greater" and self.floor_strike is not None:
            return self.floor_strike + _HALF, math.inf
        raise ValueError(f"{self.ticker}: no cell for strike_type {self.strike_type!r}")


def leg_from_records(market: dict, candle_body: dict) -> Leg:
    quotes = {
        int(c["end_period_ts"]): (_close(c.get("yes_bid")), _close(c.get("yes_ask")))
        for c in candle_body.get("candlesticks") or []
    }
    return Leg(
        ticker=market["ticker"],
        strike_type=market["strike_type"],
        floor_strike=market.get("floor_strike"),
        cap_strike=market.get("cap_strike"),
        result=market.get("result"),
        quotes=quotes,
    )


def order_legs(legs: Sequence[Leg]) -> list[Leg]:
    return sorted(legs, key=lambda leg: leg.interval[0])


def partition_edges(legs: Sequence[Leg]) -> list[float] | None:
    """The five interior edges if the legs (in order) tile the line, else None."""
    if len(legs) != 6:
        return None
    cells = [leg.interval for leg in legs]
    if cells[0][0] != -math.inf or cells[-1][1] != math.inf:
        return None
    for (_, hi), (lo, _) in zip(cells, cells[1:]):
        if hi != lo:
            return None
    return [hi for _, hi in cells[:-1]]


def common_t_c(legs: Sequence[Leg], cutoff_ts: int) -> int | None:
    """§1: the latest end_period_ts ≤ the cutoff at which ALL legs have a candle."""
    common = set.intersection(*(set(leg.quotes) for leg in legs)) if legs else set()
    eligible = [t for t in common if t <= cutoff_ts]
    return max(eligible) if eligible else None


def leg_mid(bid: int | None, ask: int | None) -> float | None:
    """§2 (amendment (a)): a leg's mid in cents by case, or None if the leg is unquotable."""
    has_bid = bid is not None and bid >= 1
    has_ask = ask is not None and ask <= 99
    if has_bid and has_ask:
        return (bid + ask) / 2 if bid < ask else None  # type: ignore[operator]
    if not has_bid and has_ask and ask <= 3:  # type: ignore[operator]
        return ask / 2  # type: ignore[operator]
    if has_bid and not has_ask and bid >= 97:  # type: ignore[operator]
        return (bid + 100) / 2  # type: ignore[operator]
    return None


def devig(mids: Sequence[float]) -> list[float]:
    total = math.fsum(mids)
    return [m / total for m in mids]
