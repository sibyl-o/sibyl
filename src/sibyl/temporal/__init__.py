"""Temporal expectation: should this domain have produced work on this day?

Every "quiet" signal in Sibyl is ambiguous. `sibyl-paper-nhl` is active and
enabled with zero ledger rows ever — which reads as process-up/function-dead
until you notice the ledger's entire span is NHL off-season. Crypto ran
function-dead for six weeks the same way, in the other direction. With the
instruments that existed before this package, "correctly idle" and "running but
dead" were the same observation.

This package answers ONE question per (domain, day) with a tri-state:

    ACTIVE   — work was expected; zero rows is a defect
    QUIET    — nothing was expected, and the provider can show WHY
    UNKNOWN  — the instrument cannot answer; say so loudly

Three CLOCKS are read separately because they fail differently:

    venue_session   is the market open?          NYSE/CME hours, holidays, half-days
    event_coverage  are there scheduled events?  NHL season, MLB doubleheaders, FRED releases
    print_schedule  when does the DATA arrive?   METAR cadence, BRR prints, settlement lag

The NHL case needs all three — venue open, coverage empty, no print due — and
collapsing them into one boolean loses exactly the distinction a liveness check
needs.

TWO RULES, decided in panel review, that the compose function enforces
STRUCTURALLY rather than by convention:

1. UNKNOWN never collapses. One clock that cannot answer makes the verdict
   UNKNOWN. A provider that guesses is the failure this package exists to catch.

2. QUIET requires POSITIVE, UNEXPIRED coverage. A QUIET reading must carry
   `coverage_until >= as_of` — the provider showing how far forward it KNOWS
   nothing is scheduled. A QUIET with no such evidence is re-read as UNKNOWN.
   Absence of data is not evidence of quiet: a dead provider says "nothing
   found" forever, and that is precisely the silence being detected.

   ACTIVE carries no such burden. The asymmetry is deliberate — ACTIVE is a
   positive claim the provider made; only QUIET is the claim absence could fake.

FAIL-NOISY MEANS LOUD IN THE REPORT, NOT IN THE PAGE. UNKNOWN is never silently
folded into ACTIVE or QUIET, and every reading's reason survives into the
verdict. It does not mean UNKNOWN pages: every July NHL has no forward
coverage because next season is unpublished, and "cannot tell" is the TRUE
answer then. Only ACTIVE-plus-silence warrants a page, and that decision belongs
to the consumer, not here.

Day granularity, deliberately. The consumer question is "should this domain have
produced ANY rows in the last N days", and at that grain a postponed game or a
late-published slate does not change the answer. Game-level precision would buy
nothing the consumer uses and would make every rainout a false alarm.

Phase 1 is annotate-only. No gate consumes a verdict.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Protocol

__all__ = [
    "CLOCKS",
    "Expectation",
    "Provider",
    "Reading",
    "Verdict",
    "compose",
]

#: The three clocks. A fourth is a design change, not a string to tolerate.
CLOCKS: frozenset[str] = frozenset({"venue_session", "event_coverage", "print_schedule"})


class Expectation(Enum):
    ACTIVE = "active"
    QUIET = "quiet"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Reading:
    """One clock's answer for one (domain, day).

    ``coverage_until`` is the evidence a QUIET reading must carry: the last day
    through which the provider positively KNOWS nothing is scheduled. It is what
    separates "I looked at next season's schedule and there are no games until
    October" from "the table was empty".
    """

    clock: str
    state: Expectation
    reason: str
    coverage_until: date | None = None

    def __post_init__(self) -> None:
        if self.clock not in CLOCKS:
            raise ValueError(f"unknown clock {self.clock!r}; the clocks are {sorted(CLOCKS)}")
        if not self.reason or not self.reason.strip():
            raise ValueError(f"a {self.state.value} reading on {self.clock} must say why")


@dataclass(frozen=True)
class Verdict:
    domain: str
    as_of: date
    state: Expectation
    readings: tuple[Reading, ...]
    #: Every clock's reason, joined. Loud by construction.
    reason: str


class Provider(Protocol):
    """A clock. Reads one (domain, day) and answers, or says it cannot."""

    clock: str

    def read(self, domain: str, as_of: date) -> Reading: ...


def _effective(reading: Reading, as_of: date) -> tuple[Expectation, str]:
    """Apply rule 2. Returns the state this reading is ALLOWED to assert."""
    if reading.state is not Expectation.QUIET:
        return reading.state, reading.reason
    if reading.coverage_until is None:
        return (
            Expectation.UNKNOWN,
            f"{reading.reason} — but no coverage evidence, so absence of data, not quiet",
        )
    if reading.coverage_until < as_of:
        return (
            Expectation.UNKNOWN,
            f"{reading.reason} — but coverage expired {reading.coverage_until.isoformat()}, "
            f"before {as_of.isoformat()}; the forward window is exhausted",
        )
    return Expectation.QUIET, reading.reason


def compose(readings: Sequence[Reading], *, as_of: date, domain: str) -> Verdict:
    """Fold clock readings into one verdict for ``domain`` on ``as_of``.

    Ordering is fail-noisy: UNKNOWN > QUIET > ACTIVE. ACTIVE only when EVERY
    clock says so — venue open AND events covered AND data due. Any single
    QUIET (with evidence) makes the day QUIET. Any single UNKNOWN, or any QUIET
    without evidence, makes it UNKNOWN.
    """
    if not domain or not domain.strip():
        return Verdict(
            domain=domain,
            as_of=as_of,
            state=Expectation.UNKNOWN,
            readings=tuple(readings),
            reason=(
                "no domain given — a trader that does not know its own domain cannot "
                "be told what to expect (TraderConfig.domain defaults to '')"
            ),
        )
    rs = tuple(readings)
    if not rs:
        return Verdict(
            domain=domain,
            as_of=as_of,
            state=Expectation.UNKNOWN,
            readings=rs,
            reason=f"no clocks registered for {domain!r} — an instrument gap, not a quiet day",
        )

    states: list[Expectation] = []
    parts: list[str] = []
    for r in rs:
        eff, why = _effective(r, as_of)
        states.append(eff)
        parts.append(f"{r.clock}={eff.value}: {why}")

    if Expectation.UNKNOWN in states:
        state = Expectation.UNKNOWN
    elif Expectation.QUIET in states:
        state = Expectation.QUIET
    else:
        state = Expectation.ACTIVE

    return Verdict(domain=domain, as_of=as_of, state=state, readings=rs, reason="; ".join(parts))
