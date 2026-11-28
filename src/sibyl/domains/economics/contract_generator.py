"""
Economics paper contracts: the venue's open markets, filtered to what this book prices.

Strike-less event-level forms (KXCPI-{YY}{MON} / KXPAYROLLS-{YY}{MON} /
KXGDP-{YY}Q{N} / KXRATECUTCOUNT-{YY}DEC31) are deliberately NOT emitted
(ADR-021): they are event tickers, not real Kalshi market tickers (real ones
carry strikes, e.g. KXPAYROLLS-26NOV-T20000, KXRATECUTCOUNT-26DEC31-T3). The
parser gives them threshold=None, so the settler
(cli/factory._make_economics_settler) skips them forever — every recorded
prediction became an unsettleable ledger orphan.

So nothing here is synthesized. :func:`select_paper_contracts` takes the venue's own
market listings (``KalshiClient.get_markets``) and keeps the ones the hand-curated
``configs/paper_economics.toml`` list was built from, by the same rules, so the list
stops rotting: it had to be re-typed after every release, and on 2026-11-28 the
book's startup universe filter dropped 18 of its 25 tickers as past-dated
("25 -> 7", gmk journal).

The rules, each one the curated list already followed:

* only the series in :data:`DISCOVERY_SERIES`. KXRATECUTCOUNT is out because the
  venue lists every ``-T{N}`` as "Exactly N" while the model prices N-or-more;
  KXFEDCOMBO and KXLCPIMAXYOY because their settlement is a settler TODO; the rest
  because nobody has read their terms (``venue_terms.py``);
* the ticker must parse as that series' own contract type. That drops the venue's
  negative strikes (``KXCPI-26NOV-T-0.1``): the parser's strike pattern has no sign,
  so they fall through to its generic type;
* a ``-T`` strike must be what the venue says it is: ``strike_type`` ``greater`` with
  ``floor_strike`` equal to the parsed threshold (payroll strikes are raw jobs on the
  venue, thousands in the parser);
* a sane two-sided quote (``two_sided_quote_ok``): a strike pinned at 0 or 100 has
  none, and carries no price information;
* the nearest :data:`EVENTS_PER_SERIES` open events per series, by close time. The
  curated list's discipline was "when the nearest event settles, replace it with the
  next listed one".
"""

from __future__ import annotations

import math
from typing import Any

from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.domains.economics.venue_terms import series_ticker
from sibyl.markets.paper_client import two_sided_quote_ok

#: Series this book trades, mapped to the parser contract type each must parse as.
DISCOVERY_SERIES: dict[str, str] = {
    "KXFEDDECISION": "fed_decision",
    "KXCPI": "cpi",
    "KXGDP": "gdp",
    "KXPAYROLLS": "payrolls",
}

#: How many open events per series the book holds at once.
EVENTS_PER_SERIES = 1

#: The venue strike divided by this is the parser's threshold (payrolls: raw jobs on
#: the venue, thousands in the parser and the model).
_STRIKE_SCALE: dict[str, float] = {"payrolls": 1000.0}


def _strike_is_the_venues(contract_type: str, extra: dict[str, Any], market: dict) -> bool:
    """A ``-T`` strike reads as "more than X" on the venue's own record."""
    threshold = extra.get("threshold")
    if threshold is None or extra.get("direction") != "above":
        return False
    if market.get("strike_type") != "greater":
        return False
    floor = market.get("floor_strike")
    if not isinstance(floor, int | float) or isinstance(floor, bool):
        return False
    scaled = float(floor) / _STRIKE_SCALE.get(contract_type, 1.0)
    return math.isclose(scaled, float(threshold), rel_tol=0.0, abs_tol=1e-9)


def select_paper_contracts(
    markets: list[dict], *, events_per_series: int = EVENTS_PER_SERIES
) -> list[str]:
    """The tickers among ``markets`` (venue listings) this book trades, by the rules in
    the module docstring. Ordered by series as in :data:`DISCOVERY_SERIES`, then event
    by close time, then the venue's listing order."""
    parser = EconomicsContractParser()
    # series -> event_ticker -> [(close_time, ticker)]
    events: dict[str, dict[str, list[tuple[str, str]]]] = {}
    for market in markets:
        ticker = str(market.get("ticker") or "")
        series = series_ticker(ticker)
        want = DISCOVERY_SERIES.get(series)
        if want is None or market.get("status") not in ("active", "open"):
            continue
        meta = parser.parse(ticker)
        if meta is None or meta.contract_type != want:
            continue
        if want != "fed_decision" and not _strike_is_the_venues(want, meta.extra, market):
            continue
        if not two_sided_quote_ok(market.get("yes_bid"), market.get("yes_ask")):
            continue
        event = str(market.get("event_ticker") or ticker.rsplit("-", 1)[0])
        # A listing with no close time sorts last, never as the nearest event.
        close = str(market.get("close_time") or "~")
        events.setdefault(series, {}).setdefault(event, []).append((close, ticker))

    out: list[str] = []
    for series in DISCOVERY_SERIES:
        ordered = sorted(
            events.get(series, {}).items(), key=lambda kv: (min(c for c, _ in kv[1]), kv[0])
        )
        for _event, rows in ordered[:events_per_series]:
            out.extend(t for _close, t in rows if t not in out)
    return out
