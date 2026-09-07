"""The `print_schedule` clock: when does this domain's DATA arrive?

Distinct from "is the venue open" and "is an event scheduled". A weather
contract can be listed (venue) for a day with a station (coverage) and still
have nothing to settle until the METAR series for that local day has closed —
`weather/station_tz.local_day_has_closed` is the settlement-side expression of
exactly this clock.

PHASE 1 IS DELIBERATELY MINIMAL. Weather is the one domain whose data-arrival
question is independent of both other clocks: METAR is hourly, every station,
every day, so the clock is ACTIVE daily. For every other domain, data arrival
is implied by the venue session or the event schedule, and modelling it
separately here would be a second copy of the same fact. Those domains do not
register this clock (see `registry.DOMAIN_CLOCKS`); asking anyway is UNKNOWN,
not a guess.

CME BRR prints (16:00 UTC, the basis-harvest anchor) and settlement lags are
the phase-2 residents of this module, once a consumer needs them.
"""

from __future__ import annotations

from datetime import date

from sibyl.temporal import Expectation, Reading

_DAILY_PRINTS: frozenset[str] = frozenset({"weather"})


class PrintScheduleProvider:
    clock = "print_schedule"

    def read(self, domain: str, as_of: date) -> Reading:
        if domain in _DAILY_PRINTS:
            return Reading(
                clock=self.clock,
                state=Expectation.ACTIVE,
                reason=f"{domain}: METAR hourly at every station, settles every local day",
            )
        return Reading(
            clock=self.clock,
            state=Expectation.UNKNOWN,
            reason=f"print schedule not modelled for {domain!r} in phase 1",
        )
