# ADR-029: A civil day must name its calendar

**Date:** 2026-09-07
**Status:** accepted
**Supersedes:** nothing. **Related:** ADR-028 (basis rebaselines), issues #2105-#2111, #2117, #2125, #2128; PRs #2129 (timer zones), #2147 (NFL schedule address).

## Context

A civil day is a function of two things: an instant, and a calendar. Python's
`date` carries the result and discards the calendar. So `datetime.now(UTC).date()`
and `datetime.now(ET).date()` both produce a `date`, they compare equal with `==`,
and nothing at the type level, the lint level, or the review level notices that
they answer different questions.

A twelve-agent cross-domain audit on 2026-09-05 filed ten issues and reported one
conclusion: **none of the confirmed seams is a precision failure — every one is a
basis mismatch.** A whole-tree inventory two days later found 507 places where a
civil day is derived without naming its calendar.

"Today" is measurably three different days on this deployment:

| ask | answer | mechanism |
|---|---|---|
| Python, `date.today()` | `America/New_York` | the host zone |
| Postgres, `::date` / `CURRENT_DATE` | `UTC` | `SHOW TimeZone` |
| CI, `date.today()` | `UTC` | no workflow sets `TZ` |

One process asking what day it is gets one answer from Python and a different one
from its own database, for four to five hours out of every twenty-four. The
`BETWEEN %s::date - 1 AND %s::date + 1` padding in `execution/live_trader.py` is
not defensive breadth: it is exactly the width of that gap, applied because the
code has no way to say which day it means.

The failures rank by **direction**. A silencing error — a live period reported
quiet, a real exposure reported absent — ranks far above a noise error, because
silencing is indistinguishable from a healthy system. Every confirmed instance
silences.

## Decision

**R1 — Instants are UTC.** Storage (`TIMESTAMPTZ`), transport (ISO-8601 with
offset), and in-memory `datetime` are UTC or offset-aware. A naive `datetime` is a
bug.

**R2 — Every civil day names its basis at the point of decision.** There is no
default and no ambient one. `sibyl.civil.civil_day(instant, basis)` is the
supported derivation. A naive instant raises rather than being guessed at.

**R3 — The basis is chosen by the subject of the decision** — not by the host, not
by the storage layer, not by convenience.

| the decision is about | basis |
|---|---|
| a Kalshi contract, a US sports game day, a US option expiry | `KALSHI_ET` |
| an NYSE trading session | `NYSE_SESSION` |
| a CME trade date | `CME_TRADE_DATE` |
| a venue publishing on UTC (Bybit funding, on-chain) | `VENUE_UTC` |
| an internal accounting window with no venue | `INTERNAL_UTC`, declared |
| a weather station's settlement day | that station's zone, via `weather/station_tz.py` |

This is deliberately **not** "Eastern everywhere". Three of the six rows are not
Eastern, and a single-zone rule would have been a regression for each of them.

**R4 — A basis is a rule, not a timezone.** CME trade dates roll at 17:00
`America/Chicago` on the *previous* calendar day, so a Sunday-evening instant is
civil Sunday in Chicago and belongs to Monday's trade date. Both values carry the
same zone. A design that modelled a basis as a `ZoneInfo` could not tell them
apart, and would report a live CME producer as quiet. `Basis` therefore carries a
zone **and** the offset at which its day begins.

**R5 — Business days name their calendar too.** `DayCount.WEEKDAY` models no
holidays; `DayCount.NYSE` uses the exchange calendar. The argument is required and
has no default, because the six existing copies of this arithmetic all silently
mean `WEEKDAY` — this ADR was written on Labor Day, which all six counted as a
business day.

## Enforcement

`scripts/check_civil_day_basis.py`, wired into `just pre-push` and CI, alongside
`scripts/check_timer_timezones.py` (the deploy-side twin, merged in #2129).

The gate is a **ratchet, not an allowlist**. The first run found 507 sites;
individually waiving 507 would be theatre. `scripts/civil_baseline.txt` records one
content fingerprint per line and a NEW fingerprint fails. Identity is a hash of the
rule plus the offending text, never `path:line`, so adding a docstring above a
recorded site does not disturb it while *changing* a site produces a new
fingerprint that fails as new. A site cannot be reworded out of the baseline.

Per-rule deadlines live in the baseline header: after the date, that rule's count
must be below what is recorded. A schedule for a class of 226 sites is one someone
can meet; a deadline on each of 226 is prose nobody reads.

The gate has a null corpus. Every shape it claims to catch is a fixture that must
produce a finding, because a gate that cannot be shown to fire reports clean for
free — the failure mode of the first timer lint, which went green over the state
its own PR created.

## What this does not do

Stated so a green run is not mistaken for a clean tree. Out of reach for a linter:
interprocedural provenance, dynamically concatenated SQL, ORM-generated
expressions, `resample("D")` / `floor("D")` / `normalize()` (correct if and only if
the index's zone is right, a runtime property), and arithmetic like
`d - timedelta(days=1)` that inherits an already-wrong basis. Those need a value
type that carries its basis, which is the escalation path if a cross-basis defect
recurs somewhere the gate cannot see.

The 507 recorded sites are not fixed by this ADR. They are made visible and
prevented from growing.

## Consequences

New code naming a basis is slightly more verbose, and that is the entire point:
the verbosity is the calendar, which used to be invisible. Existing code is
unchanged until each area is migrated, and each migration removes its own baseline
entries.
