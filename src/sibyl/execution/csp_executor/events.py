"""Event-calendar loaders for the CSP event gate (Tier-1 data coupling).

The expert panel ranked this the highest-edge, lowest-overfit cross-layer coupling:
don't sell cheap premium into a known event. These impure loaders assemble the dates
the pure ``core.decide`` gate consumes — market-wide FOMC/CPI from the shared
economics calendar, and per-ticker earnings from the earnings IPC (ADR-018 P1).

Both fail soft: a missing calendar or IPC yields no dates, which DISABLES the gate
(degrades to base behaviour) rather than blocking every name — a dead feed must never
freeze the book.
"""

from __future__ import annotations

import logging
from datetime import date

logger = logging.getLogger(__name__)


def load_market_event_dates() -> frozenset[date]:
    """Scheduled FOMC + CPI dates (market-wide) from the shared economics calendar."""
    try:
        from sibyl.domains.shared.calendar import CPI_DATES, FOMC_DATES
    except Exception:
        logger.warning("event calendar import failed — event gate disabled", exc_info=True)
        return frozenset()
    out: set[date] = set()
    for dt in [*list(FOMC_DATES), *list(CPI_DATES)]:
        d = getattr(dt, "date", None)
        if callable(d):
            out.add(d())
        elif isinstance(dt, date):
            out.add(dt)
    return frozenset(out)


def load_earnings_dates(bridge: object) -> dict[str, tuple[date, ...]]:
    """Per-ticker earnings dates from the earnings_calendar IPC."""
    try:
        cal = bridge.read_earnings_calendar()  # type: ignore[attr-defined]
    except Exception:
        logger.warning("earnings IPC read failed — earnings gate disabled", exc_info=True)
        return {}
    if cal is None:
        return {}
    by_ticker: dict[str, list[date]] = {}
    for e in getattr(cal, "earnings", []):
        # Parse the date BEFORE touching the dict so a bad row doesn't leave an
        # empty-tuple ticker behind.
        try:
            d = date.fromisoformat(e.date)
        except (ValueError, TypeError, AttributeError):
            continue
        by_ticker.setdefault(e.ticker, []).append(d)
    return {k: tuple(v) for k, v in by_ticker.items()}
