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
  venue, thousands in the parser). A KXFEDDECISION outcome must be one of the five codes
  whose terms were read (:data:`FED_DECISION_TERMS`), with the venue's own
  ``strike_type`` ``custom`` and ``custom_strike`` for it, so a new outcome code the
  venue lists is not admitted on its ticker's shape;
* a sane two-sided quote (``two_sided_quote_ok``): a strike pinned at 0 or 100 has
  none, and carries no price information;
* the nearest :data:`EVENTS_PER_SERIES` open events per series, by close time. The
  curated list's discipline was "when the nearest event settles, replace it with the
  next listed one";
* at most :data:`STRIKES_PER_EVENT` contracts per event, nearest to the money (mid
  closest to 50c). One event's nested strikes (or its outcome partition) are one bet
  priced several ways, not several bets (``.claude/rules/kalshi-betting.md``); the
  venue lists 15 payroll strikes on one report, and the curated list's note was that
  "central strikes carry the price information".
"""

from __future__ import annotations

import logging
import math
from collections import Counter
from typing import Any

from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.domains.economics.venue_terms import series_ticker
from sibyl.markets.paper_client import two_sided_quote_ok

logger = logging.getLogger(__name__)

#: Series this book trades, mapped to the parser contract type each must parse as.
DISCOVERY_SERIES: dict[str, str] = {
    "KXFEDDECISION": "fed_decision",
    "KXCPI": "cpi",
    "KXGDP": "gdp",
    "KXPAYROLLS": "payrolls",
}

#: How many open events per series the book holds at once.
EVENTS_PER_SERIES = 1

#: How many contracts per event, nearest to the money. Overridden per book by
#: ``[domains.economics] strikes_per_event``.
STRIKES_PER_EVENT = 3

#: KXFEDDECISION outcome code -> the venue's ``custom_strike`` for it, read from all 50
#: open markets of the series on 2026-11-28 (public trade-api/v2) and from its settled
#: events (``tests/fixtures/kalshi/venue_20261128_kxfeddecision/``). These are the
#: venue's terms. The settler takes the venue's verdict, and the parser was corrected to
#: these terms on 2026-11-28 (it had read every H as a hold, #2594). The model still
#: refuses every code (``model._VERIFIED_FED_DECISION_CODES`` is empty). Any other code
#: is excluded until someone reads its terms.
FED_DECISION_TERMS: dict[str, dict[str, str]] = {
    "H0": {"Hike": "0"},
    "H25": {"Hike": "25"},
    "H26": {"Hike": ">25"},
    "C25": {"Cut": "25"},
    "C26": {"Cut": ">25"},
}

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


def _fed_terms_are_the_venues(ticker: str, market: dict) -> bool:
    """A KXFEDDECISION outcome reads, on the venue's own record, as its code says."""
    want = FED_DECISION_TERMS.get(ticker.rsplit("-", 1)[-1].upper())
    return (
        want is not None
        and market.get("strike_type") == "custom"
        and market.get("custom_strike") == want
    )


def select_paper_contracts(
    markets: list[dict],
    *,
    events_per_series: int = EVENTS_PER_SERIES,
    strikes_per_event: int = STRIKES_PER_EVENT,
) -> list[str]:
    """The tickers among ``markets`` (venue listings, with ``custom_strike``) this book
    trades, by the rules in the module docstring. Ordered by series as in
    :data:`DISCOVERY_SERIES`, then event by close time, then the venue's listing order.

    Logs the selection per series at INFO, and at WARNING when the whole selection, or a
    series the venue listed, comes back empty, with how many listings each rule dropped:
    a venue re-encoding a field this reads would otherwise empty the book in silence.

    Raises:
        ValueError: if ``strikes_per_event`` is not a positive integer.
    """
    if isinstance(strikes_per_event, bool) or not isinstance(strikes_per_event, int):
        raise ValueError(f"strikes_per_event must be an int, got {strikes_per_event!r}")
    if strikes_per_event < 1:
        raise ValueError(f"strikes_per_event must be >= 1, got {strikes_per_event}")
    parser = EconomicsContractParser()
    # series -> event_ticker -> [(close_time, distance from 50c, ticker)]
    events: dict[str, dict[str, list[tuple[str, int, str]]]] = {}
    dropped: Counter[str] = Counter()  # rule -> listings it dropped
    listed: Counter[str] = Counter()  # series -> listings of it
    for market in markets:
        ticker = str(market.get("ticker") or "")
        series = series_ticker(ticker)
        want = DISCOVERY_SERIES.get(series)
        if want is None:
            dropped["series"] += 1
            continue
        listed[series] += 1
        if market.get("status") not in ("active", "open"):
            dropped["status"] += 1
            continue
        meta = parser.parse(ticker)
        if meta is None or meta.contract_type != want:
            dropped["parse"] += 1
            continue
        if want == "fed_decision":
            if not _fed_terms_are_the_venues(ticker, market):
                dropped["venue_terms"] += 1
                continue
        elif not _strike_is_the_venues(want, meta.extra, market):
            dropped["venue_terms"] += 1
            continue
        bid, ask = market.get("yes_bid"), market.get("yes_ask")
        # two_sided_quote_ok checks the ints too; the isinstance narrows them for mypy.
        if not (two_sided_quote_ok(bid, ask) and isinstance(bid, int) and isinstance(ask, int)):
            dropped["quote"] += 1
            continue
        event = str(market.get("event_ticker") or ticker.rsplit("-", 1)[0])
        # A listing with no close time sorts last, never as the nearest event.
        close = str(market.get("close_time") or "~")
        # |mid - 50| in half-cents, so it stays an integer: |bid + ask - 100|.
        distance = abs(bid + ask - 100)
        events.setdefault(series, {}).setdefault(event, []).append((close, distance, ticker))

    out: list[str] = []
    selected: Counter[str] = Counter()
    for series in DISCOVERY_SERIES:
        ordered = sorted(
            events.get(series, {}).items(), key=lambda kv: (min(r[0] for r in kv[1]), kv[0])
        )
        for _event, rows in ordered[events_per_series:]:
            dropped["later_event"] += len(rows)
        for _event, rows in ordered[:events_per_series]:
            # sorted() is stable, so equally distant strikes keep the listing order.
            kept = {t for _c, _d, t in sorted(rows, key=lambda r: r[1])[:strikes_per_event]}
            dropped["strike_cap"] += len(rows) - len(kept)
            fresh = [t for _c, _d, t in rows if t in kept and t not in out]
            selected[series] += len(fresh)
            out.extend(fresh)

    per_series = ", ".join(f"{s}={selected[s]}/{listed[s]}" for s in DISCOVERY_SERIES)
    reasons = ", ".join(f"{r}={n}" for r, n in sorted(dropped.items())) or "none"
    if not out:
        logger.warning(
            "economics discovery selected 0 of %d listings (selected/listed per series: %s; "
            "dropped per rule: %s): the refresh keeps the previous universe",
            len(markets),
            per_series,
            reasons,
        )
        return out
    empty = [s for s in DISCOVERY_SERIES if listed[s] and not selected[s]]
    if empty:
        logger.warning(
            "economics discovery selected nothing from %s though the venue listed them "
            "(selected/listed per series: %s; dropped per rule: %s)",
            ", ".join(empty),
            per_series,
            reasons,
        )
    logger.info(
        "economics discovery selected %d of %d listings (selected/listed per series: %s; "
        "dropped per rule: %s)",
        len(out),
        len(markets),
        per_series,
        reasons,
    )
    return out
