"""`expectation(domain, day, providers=...)` — the one entry point a consumer calls.

Knows which clocks apply to which domain, asks each provider, composes. Two
properties matter more than the mapping:

* IT NEVER RAISES. The first consumer is the trading loop's empty-cycle
  warning path. A provider that throws becomes an UNKNOWN reading naming the
  exception, the healthy clocks' readings survive beside it, and the cycle
  continues. A monitoring annotation that can kill a book is worse than none.

* A REQUIRED CLOCK WITH NO PROVIDER IS AN UNKNOWN READING, NOT A SKIPPED ONE.
  Skipping would let two ACTIVE clocks make a day ACTIVE while the third was
  never measured — the fail-noisy rule violated quietly.

A provider that returns a reading for the wrong clock is a bug in that
provider; it is surfaced as UNKNOWN for the slot it was asked to fill rather
than trusted under the wrong name.

All three registry-manufactured UNKNOWNs — no provider, provider raised,
provider answered for the wrong clock — are ``broken=True``: the instrument
failed, and the harness must not read those days as validated.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from sibyl.temporal import Expectation, Provider, Reading, Verdict, compose

#: Which clocks a domain's verdict is composed from, in reading order.
#:
#: `print_schedule` is registered for weather only in phase 1: it is the one
#: domain whose "did the data arrive" question (hourly METAR, daily settle) is
#: distinct from both the venue and the event calendar. Every other domain's
#: data-arrival is already implied by its venue session or event schedule.
DOMAIN_CLOCKS: dict[str, tuple[str, ...]] = {
    "nhl": ("venue_session", "event_coverage"),
    "mlb": ("venue_session", "event_coverage"),
    "nfl": ("venue_session", "event_coverage"),
    "economics": ("venue_session", "event_coverage"),
    "equities": ("venue_session", "event_coverage"),
    "futures": ("venue_session", "event_coverage"),
    "crypto": ("venue_session", "event_coverage"),
    "weather": ("venue_session", "event_coverage", "print_schedule"),
}


def _unknown(clock: str, reason: str) -> Reading:
    """A registry-manufactured UNKNOWN. Always broken: the registry only speaks
    for a clock when the clock's own instrument could not."""
    return Reading(clock=clock, state=Expectation.UNKNOWN, reason=reason, broken=True)


def expectation(domain: str, as_of: date, *, providers: Sequence[Provider]) -> Verdict:
    """Compose ``domain``'s verdict for ``as_of`` from ``providers``. Never raises."""
    clocks = DOMAIN_CLOCKS.get(domain)
    if clocks is None:
        # compose() renders this as UNKNOWN with an instrument-gap reason.
        return compose([], as_of=as_of, domain=domain)

    by_clock: dict[str, Provider] = {}
    for p in providers:
        by_clock.setdefault(p.clock, p)

    readings: list[Reading] = []
    for clock in clocks:
        provider = by_clock.get(clock)
        if provider is None:
            readings.append(_unknown(clock, f"no provider registered for {clock}"))
            continue
        try:
            r = provider.read(domain, as_of)
        except Exception as exc:  # noqa: BLE001 — the whole point: never propagate into the loop
            readings.append(_unknown(clock, f"provider raised {type(exc).__name__}: {exc}"))
            continue
        if r.clock != clock:
            readings.append(
                _unknown(
                    clock, f"provider for {clock} returned a {r.clock!r} reading — provider bug"
                )
            )
            continue
        readings.append(r)

    return compose(readings, as_of=as_of, domain=domain)
