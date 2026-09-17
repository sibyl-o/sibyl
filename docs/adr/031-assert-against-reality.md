# ADR-031: Assert against reality, not only against ourselves

**Status:** Accepted
**Date:** 2026-09-17
**Supersedes:** nothing. **Related:** ADR-029 (civil-day basis), ADR-030 (CLAUDE.md as pointer file), ADR-013 (canonical paper ledger)

## Context

On 2026-09-17 a whole-pipeline audit found, across **seven** subsystems, that this system
predicts and scores a different event than the venue actually settles:

| subsystem | what we compute | what the venue settles |
|---|---|---|
| weather | `B75.5` = "below 75.5°F" at a city centroid | the **interval 75–76°F** at **Chicago Midway** (`CLIMDW`), via The Weather Company |
| weather | `T` = "at or above" | a **strict** inequality whose direction is not in the letter — `T81` is "82 or above", `T74` is "73 or below" |
| MLB | away contracts scored with the **home**-win probability | the away team's outcome |
| NFL | calibrated the primary classifier | served a **different seed ensemble** |
| options | closing 100 shares 100¢ → 200¢ books **100¢** | **10,000¢** — the contract multiplier |
| economics | monthly CPI priced from **annual/revised** CPI | the original one-month release |
| economics | NO-side outcomes **inverted** the Bayesian update | the stated outcome |

`T74` and `T71` are scored as the **exact complement** of what settles, across 6,257 settled
weather rows — so the CRPS ledger has been rewarding inverted forecasters.

None of this was reachable from inside. The repository at that date carried ~500 systemd units,
dozens of CI ratchets and 34,000 tests, and **essentially no assertion that a prediction
corresponds to the settlement it will be scored against**. Every gate compared code to code:
`check_civil_day_basis.py` (do we name our calendars), `check_risk_pct_units.py` (are fractions
fractions), `audit_docs_coverage.py` (is this module mentioned), `check_migration_safety.py`
(one head). All valuable; none of them can see a wrong event.

The preceding time-basis programme (ADR-029) is the same shape one layer up. It correctly
established that "today" resolves three ways here and made every civil day name its calendar.
It asked *which day*. It never asked *which event* — and the answer to the second question was
wrong in seven places while the first was being fixed.

The defects are also silent by construction. A parser that reads `B75.5` as a bound returns a
confident `ContractMetadata`, joins cleanly, settles, and writes a scoreboard row. Nothing
errors. The only surface on which the mistake is visible is the venue's own record, which
nothing consulted.

## Decision

**Every domain that trades against an external venue carries at least one assertion whose
truth depends on the venue, not on our code.** These are first-class gates, run on a schedule
against live data, and they fail loudly.

They are distinguished from existing gates by what makes them fail:

> A ratchet fails when **our code** moves. A reality-contact assertion fails when **the world**
> moves — or when our reading of it was always wrong.

Three forms, in descending order of strength:

1. **Structural identities the venue's own market design guarantees.** Strongest, because they
   need no external fetch and survive a venue changing its parameters. Canonical example: a
   Kalshi scalar ladder is a partition — one bottom tail, N interval buckets, one top tail,
   exactly one settling YES — therefore **settled YES per (series, target date) sums to exactly
   1**, and YES-rate across `≥ x` events is monotone in `x`. Under the geometry defect above,
   neither holds. One query, and it would have fired from the first settled ladder.

2. **Calibration bands.** Predicted probability versus realized frequency, per model, over a
   **deduplicated** population. MLB's model claims 58.8% and delivers 44.8% over 125 distinct
   games — a 14-point gap visible in month one, against a market that was off by 4.3.

3. **Sampled agreement with the venue's record.** For a sample of settled contracts, compare our
   recorded outcome against the venue's. Weakest (costs a fetch, rate-limited, and settled
   markets rotate out of the Kalshi API after ~2–3 months) but the only form that catches a
   wrong *station* or a wrong *source*.

**A domain with no reality-contact assertion is not considered instrumented**, regardless of its
test count.

## Consequences

**Wanted.** A wrong event, a wrong station, a wrong side or a wrong unit becomes a failing check
rather than a silent scoreboard row. The checks keep working when the venue changes its ladder,
which a fixture pinned to today's labels does not. And they are cheap: form (1) is SQL against
data we already store.

**Costs.** Form (3) needs venue fetches and a rate-limit budget, and cannot reach markets that
have rotated out — for those the observer is the only archive. Form (2) needs enough settled
volume to have power, and needs the deduplicated denominator: the MLB ledger holds 554 settled
rows over **125 distinct contracts**, and the row-weighted number is meaningless.

**A failing reality-contact assertion is not automatically a code bug.** It may mean the venue
changed. The response is to go read the venue, not to adjust the threshold until the check
passes — the threshold is the thing under test.

**This invalidates measurement, not just code.** Where an assertion shows we scored the wrong
event, the affected rows are quarantined under the established mechanism (migration 052:
`alpha_event_ledger.quarantined` + `quarantine_reason`, rows flagged and never deleted, every
scoreboard read carrying `AND NOT COALESCE(quarantined, FALSE)`). Quarantine is a forward guard
on reads: points already built into `model_performance_series` survive it, and rebuilding is a
separate explicit operator step.

## Notes on why this was missed for weeks, recorded so the shape is recognisable

- **Urgency is a poor proxy for importance.** Work was selected by what was most visibly broken.
  The audit that found this selected a *dimension* and swept it, which is why it found defects
  in domains nobody had flagged.
- **Summaries were inherited as measurements.** Counts written once were requoted for days
  without re-derivation; several were the scan's denominator rather than its finding (MLB "574
  contaminated rows" → 20; weather "6,428" → 3,063).
- **Review was applied to implementation, not premise.** External review ran on diffs already
  decided upon. The one round that changed an outcome was asked whether the thing was worth
  building.

The operational conclusion is in the decision above: the durable fix is a mechanism that fires
without anyone remembering this, not a document anyone must remember to read.
