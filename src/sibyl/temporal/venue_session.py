"""The `venue_session` clock: is the market this domain trades on open today?

Three venue classes, kept distinct because they fail differently:

* NYSE-session domains (equities, futures/ES cash) follow
  `trading/festina/nyse_calendar.py` — weekends, holidays, half-days. A closed
  day is QUIET **with evidence**: the calendar knows the next open, and that
  date is the `coverage_until` the compose rule requires. A calendar that
  cannot name a next open within `_MAX_LOOKAHEAD_DAYS` is UNKNOWN, not an
  endless weekend — a broken holiday table must not manufacture quiet.
* Kalshi-routed domains (nhl, mlb, nfl, economics, weather) are venue-ACTIVE
  every day. Kalshi lists binaries seven days a week; whether there is anything
  to TRADE is `event_coverage`'s question, and keeping that separate is what
  lets NHL on a summer Saturday read QUIET-with-reason instead of just "closed".
* crypto is 24/7.

Only the NYSE path can throw (the calendar is code that reads a table); it is
fail-soft to UNKNOWN naming the exception, because this runs on the trading
loop's warning path and must never kill a cycle. Both failure shapes — the
calendar raised, or it reports closed for the whole search window — are
flagged ``broken=True``: they are instrument failures, and the replay harness
gates on that flag. Round 1 of panel review found the first draft's
``"NYSE calendar raised …"`` reason evaded the harness's substring markers, so
a dead calendar exited 0 (six legs).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta

from sibyl.temporal import Expectation, Reading

_NYSE_SESSION: frozenset[str] = frozenset({"equities", "futures"})
_KALSHI_DAILY: frozenset[str] = frozenset({"nhl", "mlb", "nfl", "economics", "weather"})
_CONTINUOUS: frozenset[str] = frozenset({"crypto"})

#: How far ahead to search for the next NYSE session before giving up. The
#: longest real closure is a 4-day holiday weekend; 14 gives every real closure
#: room and still turns a calendar stuck on "closed" into UNKNOWN quickly.
_MAX_LOOKAHEAD_DAYS = 14


def _default_is_trading_day(d: date) -> bool:
    # Lazy: this provider is imported by the trading loop, and the calendar
    # module pulls in more than a monitoring annotation should load eagerly.
    from sibyl.trading.festina.nyse_calendar import is_trading_day

    return is_trading_day(d)


class VenueSessionProvider:
    clock = "venue_session"

    def __init__(self, is_trading_day: Callable[[date], bool] | None = None) -> None:
        self._is_trading_day = is_trading_day or _default_is_trading_day

    def read(self, domain: str, as_of: date) -> Reading:
        if domain in _CONTINUOUS:
            return Reading(
                clock=self.clock, state=Expectation.ACTIVE, reason=f"{domain} trades 24/7"
            )
        if domain in _KALSHI_DAILY:
            return Reading(
                clock=self.clock,
                state=Expectation.ACTIVE,
                reason=f"Kalshi lists {domain} contracts every day",
            )
        if domain not in _NYSE_SESSION:
            return Reading(
                clock=self.clock,
                state=Expectation.UNKNOWN,
                reason=f"no venue mapped for domain {domain!r}",
            )

        try:
            if self._is_trading_day(as_of):
                return Reading(
                    clock=self.clock,
                    state=Expectation.ACTIVE,
                    reason=f"NYSE session {as_of.isoformat()}",
                )
            next_open = self._next_open(as_of)
        except Exception as exc:  # noqa: BLE001 — fail-soft on the trading loop's warning path
            return Reading(
                clock=self.clock,
                state=Expectation.UNKNOWN,
                reason=f"NYSE calendar raised {type(exc).__name__}: {exc}",
                broken=True,
            )

        if next_open is None:
            return Reading(
                clock=self.clock,
                state=Expectation.UNKNOWN,
                reason=(
                    f"NYSE calendar reports closed for {_MAX_LOOKAHEAD_DAYS} days from "
                    f"{as_of.isoformat()} — cannot supply next-open evidence, so this is a "
                    "broken calendar, not a long weekend"
                ),
                broken=True,
            )
        return Reading(
            clock=self.clock,
            state=Expectation.QUIET,
            reason=(
                f"NYSE closed {as_of.isoformat()} (weekend/holiday); "
                f"next session {next_open.isoformat()}"
            ),
            coverage_until=next_open,
        )

    def _next_open(self, as_of: date) -> date | None:
        for i in range(1, _MAX_LOOKAHEAD_DAYS + 1):
            d = as_of + timedelta(days=i)
            if self._is_trading_day(d):
                return d
        return None
