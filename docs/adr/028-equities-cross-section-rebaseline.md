# ADR-028: Equities Cross-Section Repair & v7 Gate Rebaseline

**Status:** Accepted (executed 2026-08-04, ratified post-hoc — solo-operator audit trail)
**Related:** ADR-024 (the NFL template: defect fix → exact rebaseline → honest gate), ADR-025 (the same anti-pattern in MLB/NHL), ADR-021 (measurement-first), ADR-002 (Festina/v7 as canonical production), PR #1644

## Context

**The fictional-bar anti-pattern named in ADR-024 has now recurred a third
time, in the flagship domain.**

`EquitiesModelTrainer._build_feature_matrix` subsampled dates INSIDE the
per-ticker loop:

```python
all_dates = fwd_return.index.tolist()      # this ticker's own index
step = max(1, self.config.sample_frequency_days)   # 5
sample_dates = all_dates[::step]           # positional, per-ticker phase
```

The slice is positional and starts at each ticker's own first date. Tickers
with different listing dates or trading-day gaps fall into different phase
classes, so the groups a CROSS-SECTIONAL ranker trains on — and that
`compute_rank_ic` scores — were an emergent accident of listing dates and
halt patterns rather than a cross-section of the universe.

Measured on the live store before the fix: the median sampled date carried
**27 names out of 439**, and `cross_sectional.compute_rank_ic` skips any date
with fewer than 10. Both stores held ~302 genuinely full cross-sections; the
IEX store put only 67% of its rows there against SIP's 99%.

v7's own registered metrics carry the signature: `n_test 17,070 / n_periods
148` = **115 names per period**. The bar the #1049-style promotion gate
compares against was minted on ~115-name pseudo-cross-sections while the
model is DEPLOYED to rank ~439.

### How it surfaced

Not by looking for it. A full-history price re-ingest (single-venue IEX →
consolidated SIP) inverted the model, +0.1237 → −0.0438. Six hypotheses were
refuted by measurement — an added column, history length, venue-share-as-
signal, volume-feature scale breakage, stale-close label noise, a
row-fraction split — before a panel established that the comparison itself
was invalid (the two figures averaged over different date sets, 149 vs 49).
The store was never the cause. Swapping it re-phased every ticker and simply
changed which accident occurred.

## Decision

1. **Phase the subsample on ONE shared calendar** (union of ticker dates,
   sliced once, every ticker sampled on the same days). Decorrelation intent
   is preserved exactly — each ticker still advances `step` trading days
   between samples; only the phase is now common. A name without a bar on a
   shared date is absent from that cross-section, which is what a real
   cross-section looks like.
2. **Treat v7's registered 0.139 as INVALIDATED**, not merely stale. It is
   not reproducible on the corrected basis and must not be used as a
   promotion bar.
3. **Re-baseline the gate** against v7 re-scored on real cross-sections.

## The rebaseline: v7 re-scored, weights unchanged

The EXISTING v7 artifact, scored on shared-calendar cross-sections. All 97 of
its features were present in the corrected matrix (0 missing), so this is a
clean score of the deployed weights, not an approximation:

| metric | registered (broken basis) | **RE-BASELINED** |
|---|---|---|
| rank_ic | 0.1391 | **0.0474** |
| rank_ic_ir | 1.0559 | **1.3309** |
| n_periods | 148 | 50 |
| **names/period** | **115** | **431** |
| hit_rate | 0.8986 | 0.88 |
| long_short_return | 0.1534 | 0.0485 |

**v7's real skill is 34% of its registered claim.** And once again the
information ratio IMPROVES (1.06 → 1.33) as the mean falls: the old number was
a noisier estimate of an easier problem.

### Two different numbers, and only one of them is the gate bar

An earlier draft of this ADR said "a candidate already beats the incumbent",
comparing the 0.0563 shared-calendar run against v7's 0.0474. **That claim was
wrong and is withdrawn** — it compared two things differing in more than one
variable, which is the exact error that produced the invalid IEX-vs-SIP A/B
earlier in the same investigation.

The 0.0563 run is not a candidate. Its config matches v7's on every axis —
`cross_sectional`, `lambdarank`, 252-day horizon, `sample_frequency_days=5`,
`sector_neutral`, `vol_adjust`, Boruta — so it IS **v7's recipe retrained on
the corrected basis**. The only difference is 113 features against v7's 97,
because Boruta re-selected from a pool that has grown from 497 to 546
candidates since April.

That distinction sets which number does which job:

| number | what it is | used for |
|---|---|---|
| **0.0474** | the DEPLOYED ARTIFACT scored on real cross-sections | REPORTING — what the thing that actually runs achieves |
| **0.0563** | v7's RECIPE retrained on the corrected basis | THE GATE BAR — what a candidate must beat |

Gating on 0.0474 would have been a second fictional bar in the opposite
direction: v7's weights were fit on fragmented groups, so scoring them on 431
names handicaps them, and a candidate clearing that handicapped number has not
been shown to beat the recipe. **A bar that is too low promotes worse models
just as surely as a bar that is too high promotes nothing.**

Neither number licenses a promotion claim on its own. A 252-day forward label
over a 12-month test window gives roughly ONE independent year of evidence, so
the 0.0563-vs-0.0474 gap is nominal, not significant. What is established is
that the recipe still works on an honest basis and that the gate is reachable
again — not that any particular model is better.

## Measurements

Confirming run, SAME store (IEX), same code, only the sampling phase changed:

| metric | per-ticker phase | SHARED CALENDAR |
|---|---|---|
| rank_ic | +0.1237 | **+0.0563** |
| rank_ic_ir | +0.72 | **+1.88** |
| monotonicity | +0.7 | +0.5 |
| hit_rate | 0.79 | **0.98** |
| n_periods | 149 | 50 |
| **names/period** | ~144 | **431** |

Shared calendar: 303 dates from a union of 1,511, every 5th trading day.

**The headline IC fell by more than half, and that is the fix working.**
Ranking 431 names is strictly harder than ranking 27, so the old number
measured an easier problem than the deployed one. Every stability measure
moved the other way: IR 0.72 → 1.88, hit rate 0.79 → 0.98. A lower mean with
2.6× the information ratio is a better estimator, not a worse model.

An expert panel independently put the plausible range for a good 252-day
cross-sectional ranker on ~440 US large/mid caps at **0.02–0.06**, and
0.12–0.14 in world-class territory that should be treated as guilty on sight.
0.0563 lands inside the first band; 0.139 sat in the second.

## Consequences

- **v7's 0.139 is retired as a gate bar.** Any candidate compared against it
  was being measured against fiction, and no candidate could clear it.
- **Every historical equities IC in this repo is on the old basis** —
  including the weekly retrain series (0.207 May → 0.092 Aug-01). Those are
  not comparable to post-fix numbers and should not be plotted on one axis.
- The IEX-vs-SIP question is **reopened, not answered**. The A/B that appeared
  to settle it was invalid; with real cross-sections it must be re-run before
  any claim about which feed is better. Production remains pinned to IEX
  (`SIBYL_EQUITY_PRICE_FEED=iex`) because a model must be served the basis it
  was fit on.
- **Not addressed here**, and flagged by the same panel: training groups are
  not filtered by minimum size (only scoring is), and a possible walk-forward
  embargo/horizon mismatch. Both unverified.

## Anti-pattern (third sighting)

ADR-024 named it, ADR-025 saw it recur, and this is the third: **a promotion
gate that compares against a frozen metric minted under a defect makes the
defect permanent.** The gate cannot fire, so nothing is promoted, so nobody
looks at the bar, so the defect survives. In all three cases the cure was the
same — fix the measurement, re-score the incumbent on the corrected basis,
and write the invalidation down where the next reader will find it.

The generalisable rule: **a registered metric is a claim about a basis, and a
basis that is not recorded alongside it cannot be checked.** v7's metadata
recorded `n_periods` and `n_test` — the two numbers whose ratio exposes this —
and nobody divided them for four months.

## Addendum 2026-10-27: snapshot rows are dated by their decision session

**A now-anchored snapshot row carries the NYSE session whose decision it can
inform, not the calendar day it was fetched on.** This is the same class of
look-ahead this ADR voided metrics for: the training assembly
(`equity_feature_assembly.py`) slices every table with `date <= as_of`, so a
row dated D is treated as known before D's close. A snapshot fetched after
that close was not.

The rule (`_decision_session_day()` in `src/sibyl/domains/equities/ingestion.py`,
the one helper behind all 13 now-anchored `date` sites in 13 lanes — the UW
insider, volatility, shorts, generic-ticker, analysts, market-wide, earnings
and ETF-holdings lanes, FMP value and FMP extended, and the three that stamped
the UTC day before this change: options flow, price targets, financial scores):

- taken **before** the close of an NYSE session day → that session day;
- taken **at or after** the close (`>=`: 16:00:00 ET exactly is already the
  next session), or on a weekend or holiday → the **next** NYSE session day.

**The close is that session's own close: 13:00 ET on a half day**
(`nyse_calendar.session_close_hour_et`). A 13:30 snapshot on 2026-11-27
postdates that session's last trade, so dating it 11-27 would be the leak
this addendum removes; it is dated 2026-11-30. This is the point-in-time
reading, chosen deliberately over a flat 16:00.

The arithmetic is in America/New_York (`Basis.NYSE_SESSION`), never the host
zone. The holiday and half-day lists in `trading/festina/nyse_calendar.py`
cover 2024-2027; outside that coverage the helper knows weekends only, as
`is_trading_day` and `pit_availability.next_trading_day` already do. A
holiday after 2027 is therefore read as a session day until the calendar is
extended (pinned by a test, so the extension is a visible change).

**Historical rows are not rewritten.** Rows already on disk keep the date
they were written with; the rule applies to rows written from this change on.

**Exposure (read-only on gmk, 2026-10-27).** Journal retention starts
2026-10-21 21:28 ET; in it every `sibyl-ingest-equities` run started
06:01-06:04 ET and every `sibyl-altdata-equities` run 06:34-06:39 ET (both
timers `Persistent=yes`). wtmp: the only boot in the last 60 days was
2026-10-14 02:01 ET — pre-open, so any catch-up then was pre-open and lands
on the same session under every rule. The previous boot, 2026-08-14 17:05 ET
(outside the 60-day window), was **after** the close: a Persistent catch-up
then would have produced post-close rows dated Aug 14. 0 `ingest equities`
lines in the sibyl user's zsh/bash history. Runs launched by non-interactive
ssh leave no trace, so that residual is **[UNVERIFIED]**. Under the old code
(host-local on gmk = the ET day; three lanes on the UTC day) a scheduled
06:00 ET row is identical under every rule, so **no scheduled row is
affected**.
