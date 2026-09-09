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

The NHL case needs the first two read APART — venue open (Kalshi lists every
day), coverage empty with next season as the evidence — and collapsing them
into one boolean loses exactly the distinction a liveness check needs. Weather
is the one phase-1 domain that reads all three (see `registry.DOMAIN_CLOCKS`).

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

3. A reading is either DECLARED or BROKEN, and says which. `Reading.broken`
   marks an UNKNOWN that exists because the INSTRUMENT failed — a provider
   raised, a required provider is missing, a provider answered for the wrong
   clock, a calendar cannot name a next open, a QUIET arrived with no
   evidence — as opposed to a declared inability (no source yet, forward
   window exhausted, not modelled). A broken reading is UNKNOWN by
   construction, and `Verdict.broken` carries it up. The replay harness gates
   on that flag; it never parses `reason` (panel review round 1, six legs: a
   substring contract over free text let `"NYSE calendar raised …"` exit 0).

FAIL-NOISY MEANS LOUD IN THE REPORT, NOT IN THE PAGE. UNKNOWN is never silently
folded into ACTIVE or QUIET, and every reading's reason survives into the
verdict. It does not mean UNKNOWN pages: a July NHL day BEFORE next season is
published has no forward coverage, and "cannot tell" is the TRUE answer then
(once the schedule is ingested the same day reads QUIET with the season as its
evidence). Only ACTIVE-plus-silence warrants a page, and that decision belongs
to the consumer, not here.

Day granularity, deliberately. The consumer question is "should this domain have
produced ANY rows in the last N days", and at that grain a postponed game or a
late-published slate does not change the answer. Game-level precision would buy
nothing the consumer uses and would make every rainout a false alarm.

Phase 1 is annotate-only IN PRODUCTION: the one live consumer is a suffix on
the empty-cycle warning in `execution/live_trader.py`, and nothing on the
order path branches on a verdict. The replay harness
(`scripts/backtest_temporal_expectation.py`) does act — it exits 2 on a new
FALSE_QUIET, a stale residual or a broken instrument — but it is an offline
gate over the ledger's history, run by hand where Postgres is.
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

    ``broken`` says the INSTRUMENT failed (rule 3). It is the structured
    complement of ``reason``: the reason is for the operator, the flag is for
    the gate. Every provider's exception path sets it; a declared inability
    does not. A broken reading must be UNKNOWN — refused at construction
    otherwise, so a provider cannot report ACTIVE-but-broken.

    ``state`` is validated as a real ``Expectation``. Before this check a
    ``state=None`` reading fell through ``compose()``'s ordering into ACTIVE —
    absence coerced to fine inside the module that exists to end that (panel
    review round 1, Kimi).
    """

    clock: str
    state: Expectation
    reason: str
    coverage_until: date | None = None
    broken: bool = False

    def __post_init__(self) -> None:
        if self.clock not in CLOCKS:
            raise ValueError(f"unknown clock {self.clock!r}; the clocks are {sorted(CLOCKS)}")
        if not isinstance(self.state, Expectation):
            raise ValueError(
                f"a reading on {self.clock} must carry an Expectation, got {self.state!r} — "
                "an unvalidated state composes to ACTIVE, which is the coercion this "
                "package exists to end"
            )
        if not self.reason or not self.reason.strip():
            raise ValueError(f"a {self.state.value} reading on {self.clock} must say why")
        if self.broken and self.state is not Expectation.UNKNOWN:
            raise ValueError(
                f"a broken reading on {self.clock} must be UNKNOWN, not {self.state.value}: "
                "an instrument that failed cannot also have answered"
            )


@dataclass(frozen=True)
class Verdict:
    domain: str
    as_of: date
    state: Expectation
    readings: tuple[Reading, ...]
    #: Every clock's reason, joined. Loud by construction.
    reason: str
    #: True when ANY reading was broken (rule 3) — the instrument failed, so
    #: this UNKNOWN validated nothing. The harness gates on this, not on text.
    broken: bool = False


class Provider(Protocol):
    """A clock. Reads one (domain, day) and answers, or says it cannot."""

    clock: str

    def read(self, domain: str, as_of: date) -> Reading: ...


def _effective(reading: Reading, as_of: date) -> tuple[Expectation, str, bool]:
    """Apply rule 2. Returns ``(state, reason, broken)`` this reading is ALLOWED
    to assert.

    A QUIET with NO evidence is re-read as a BROKEN UNKNOWN: the provider
    claimed quiet without being able to show why, which is the dead-provider
    shape rule 2 exists to catch — an instrument defect, not a declared gap.
    A QUIET whose evidence has EXPIRED is a declared UNKNOWN: the provider once
    knew the schedule and no longer does (the forward window ran out), the
    same true state `event_coverage` reports as exhausted.
    """
    if reading.state is not Expectation.QUIET:
        return reading.state, reading.reason, reading.broken
    if reading.coverage_until is None:
        return (
            Expectation.UNKNOWN,
            f"{reading.reason} — but no coverage evidence, so absence of data, not quiet",
            True,
        )
    if reading.coverage_until < as_of:
        return (
            Expectation.UNKNOWN,
            f"{reading.reason} — but coverage expired {reading.coverage_until.isoformat()}, "
            f"before {as_of.isoformat()}; the forward window is exhausted",
            reading.broken,
        )
    return Expectation.QUIET, reading.reason, reading.broken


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
    broken = False
    for r in rs:
        eff, why, bad = _effective(r, as_of)
        states.append(eff)
        broken = broken or bad
        parts.append(f"{r.clock}={eff.value}: {why}")

    if Expectation.UNKNOWN in states:
        state = Expectation.UNKNOWN
    elif Expectation.QUIET in states:
        state = Expectation.QUIET
    else:
        state = Expectation.ACTIVE

    return Verdict(
        domain=domain,
        as_of=as_of,
        state=state,
        readings=rs,
        reason="; ".join(parts),
        broken=broken,
    )
