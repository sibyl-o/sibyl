# Reality-contact gates — turning a month of wrong-layer work into mechanism

**Goal:** make "we predict a different event than the venue settles" a failing check instead of a
silent scoreboard row, and change the working practice that let it run for weeks.

**Spec:** `docs/adr/031-assert-against-reality.md`

**Why this exists:** ADR-029 asked *which day*. Nothing asked *which event*. The answer was wrong
in seven subsystems while the first question was being fixed. See ADR-031 for the table.

---

## Phase 0 — land what has already been found (highest value, lowest cost)

Twenty codex PRs are open carrying measured findings. **The discovery is already paid for; only
the landing is outstanding**, and landing is ~1% of a change's cost. Do this before starting
anything new.

Ordered by blast radius, not by PR number:

- [ ] **#2210 contract units** — a 100-share option booking 100¢ instead of 10,000¢, through cash,
      marked NAV, realized P&L and hedge sizing. This is money arithmetic; it goes first.
- [ ] **#2215 / #2216 sports contract semantics** — away contracts receiving the home-win
      probability; MLB/NHL intervals built from post-processed scores while calibrators trained on
      raw. **#2216 depends on #2215** for NHL short codes — merge in that order.
- [ ] **#2219 → #2233 weather geometry** — #2219 is documentation-only and carries the
      reproduction and the SHA-256-matched API fixture; #2233 is the fix. Land #2219 first so the
      evidence is on `main` independent of the fix.
- [ ] **#2217 → #2232 → #2236 economics** — monthly CPI bound to the original one-month release,
      Fed categories to the dated statement, source lineage preserved. Strictly ordered; #2236
      reuses #2233's migration 068.
- [ ] **#2211 / #2212 / #2209 dx math** — pricing limits, surface math, tail risk.
      **#2211 and #2212 both touch `ocaml/lib/kernel/handlers.ml`** — order them relative to each
      other and expect one re-resolution.
- [ ] Remainder: #2213, #2214, #2218, #2229, #2230, #2231, #2234, #2235, #2237.

**Migration 068 is contested.** #2233 and #2236 share it; #2082 holds an unmerged `066`.
`scripts/check_migration_safety.py` refuses multiple heads, so whoever lands second re-resolves.
Decide the order once, up front.

**Acceptance:** each merged against a head carrying its own `PANEL-VERDICT` record, and gmk
deployed. Note that #2210's arithmetic fix changes recorded P&L semantics — quantify what it
invalidates before merging, not after.

---

## Phase 1 — build the gates (the durable part)

**Ordering corrected after an external consult on the ADR's premise.** The first draft ranked the
partition identity strongest because it is cheapest. Four legs independently refuted that: the
identity is invariant under any bijection on the event space, so a wrong station, wrong CPI
vintage, uniform off-by-one strike parse or home/away swap all preserve it exactly — and with no
external fetch it compares our code to our own parser, which is the category that missed all
seven defects. Build in the order below, which is by **what each can identify**.

**Precondition on all of them:** the predict leg and the realize leg must be anchored
independently. If the ledger's outcome is computed by the parser that priced the contract,
calibration measures us against us and the partition is satisfied by construction. Establish this
per domain *before* writing any check, and write down which source anchors which leg.

### 1.0 Account reconciliation — `scripts/check_venue_reconciliation.py`

First, because it is the only form that sees **payoff** rather than **event**. All six consult
legs agreed the dropped-multiplier defect (a 100-share option booking 100¢ instead of 10,000¢) is
invisible to every event-shaped check — the event, the probability and the settled bit are all
perfect while the money is wrong by 100×.

- [ ] Reconcile positions, fills, cash and realized P&L against the venue's own statement.
- [ ] **Acceptance:** must flag the multiplier defect on a replay of the affected options rows
      before #2210 lands, and pass after. Same shape catches a side routed backwards or an
      omitted fee.

### 1.1 Ladder partition — `scripts/check_ladder_partition.py`

Cheapest, and weakest at identity. Build it, but label it honestly: it is a parser-consistency
test that catches a **shape** error (a ladder settled as nested thresholds), never a **binding**
error. Do not let its green status stand for "we settled the venue's event."

A Kalshi scalar ladder is a partition — one bottom tail, N interval buckets, one top tail, with
exactly one settling YES. Therefore, per `(series, target_date)`:

- settled YES count **== 1**
- YES-rate across `≥ x` events is **monotone** in `x`

- [ ] Implement over `alpha_event_ledger`, grouped by series and target date.
- [ ] **Deduplicate by contract first.** The MLB ledger holds 554 settled rows over 125 distinct
      contracts; a row-weighted statistic here is meaningless (one contract appeared 55 times).
- [ ] Run it over history and record how far back the violation goes — that number is the scope
      of the measurement damage and belongs in the quarantine decision.
- [ ] Wire as a timer with an `OnFailure=` pager, not a CI check: this must fail when the *world*
      moves, and CI does not run when the world moves.
- [ ] **Acceptance:** fails on today's weather history; passes after #2233 lands and the
      contaminated rows are quarantined. If it passes on today's data, it is not implemented
      correctly — the defect is known to be present.

### 1.2 Calibration band — `scripts/check_calibration_band.py`

- [ ] Predicted probability vs realized frequency, per `model_id`, over a **deduplicated**
      population, with a confidence interval sized to the sample.
- [ ] Alert on a sustained band breach, not a single window.
- [ ] **Known baseline to reproduce:** MLB claims 58.8%, delivers 44.8% over 125 distinct games;
      the market sat at 40.5¢ and was off by 4.3 points. A correct implementation flags MLB today.
- [ ] Report the market's implied probability alongside ours. *Losing to the market is the signal*
      — a model worse-calibrated than the price it trades against has no edge by construction.

### 1.3 Venue agreement sample — `scripts/check_venue_agreement.py`

Weakest and most expensive; the only form that catches a wrong station or source.

- [ ] Sample settled contracts per domain, fetch the venue's own record, compare outcome,
      strike geometry, and settlement source/station.
- [ ] **Settled Kalshi markets rotate out after ~2–3 months** — sample recent, and treat the
      observer as the only archive for anything older.
- [ ] Rate-limit and make a fetch failure `UNKNOWN`, never `PASS`.
- [ ] **Acceptance:** run against `KXHIGHCHI` today; it must report the station as `CLIMDW` and
      the geometry as `between`, disagreeing with what the parser records.

### 1.4 Settlement-rule branch fixtures — the class all four forms miss

Every form above is retrospective, so a branch of the settlement rule that has **never fired** is
invisible to all of them until the day it fires, correlated across the whole book.

- [ ] Read `rules_primary` per series and enumerate its branches: fallback source, void, tie,
      halt, source substitution, revision after cutoff.
- [ ] Pin a CI fixture per branch — **including the ones with zero historical firings**.
- [ ] **Worked example to implement against:** the venue names a primary station *and* a
      designated fallback; the scorer hard-codes the primary. Eleven months green, then an ice
      storm takes the ASOS offline and the venue settles from the fallback.
- [ ] This is the one item here that cannot be validated by a query against our own history.

### 1.5 Make "not instrumented" visible

- [ ] Extend `sibyl doctor` with a per-domain reality-contact column: which of the three
      assertions exist, when each last ran, and its verdict.
- [ ] A domain with none reads **NOT INSTRUMENTED**, regardless of test count.

---

## Phase 2 — change the practice, not the documentation

### 2.1 Scheduled dimension sweep

- [ ] A recurring routine that picks **one subsystem** and audits it end to end against its
      external contract, producing "computes X / should compute Y".
- [ ] On a timer specifically so that urgency cannot displace it — that is the entire mechanism.
- [ ] Fresh context per sweep. No inherited summaries; go to source and to the venue.

### 2.2 Memory stores queries, not numbers

- [ ] Audit the 384 auto-memory files for bare counts presented as facts and replace each with
      the query that regenerates it.
- [ ] **Prune aggressively.** 384 files with a 22KB index is the dilution that made the store
      unreadable; a lesson that cannot be found is not preserved. Target an index that fits in
      one screen.
- [ ] Convention: a memory may record *where to look* and *what shape of error to expect*. It may
      not record a number that will drift.

### 2.3 Consult on premise, review on diff

- [ ] Use `panel_consult` **before** building, on the question "what should this assert that it
      does not" — external review on a diff validates implementation and never questions premise.
- [ ] Keep `panel_review` for diffs, and **proportion effort to risk**: full strength for
      risk-bearing changes, a light pass for mechanical ones.

### 2.4 Division of labour

- [ ] Fresh-context exhaustive sweeps → codex. No inherited context is an *advantage* there.
- [ ] Operations, live state, integration, deploys, incident response, and the judgment between
      them → Claude Code.
- [ ] Do not use the integrator as the discovery engine. That is the substitution that cost weeks.

---

## Phase 3 — the open operator decisions this surfaced

Not tasks; calls only the operator can make.

- [ ] **CSP conviction threshold.** `conviction_min = 0.60` against a distribution where 4 of
      8,784 ticker-runs have ever cleared it, p99 ≈ 0.40–0.47, support ≈ [−0.91, 0.68].
      Re-threshold to a quantile, or state that CSPs are meant to be near-never.
- [ ] **Weather quarantine.** Held pending geometry: a day-basis flag over rows whose *event* is
      also wrong would flag a subset and make the remainder look clean.
- [ ] **`weather_settle:iem_delta_gt_3f`** (#2252) — 171 rows quarantined under a reason no
      committed code writes, with no `--restore` path.
- [ ] **~500 missing postseason games** (#2251) — re-ingesting is a membership change.
- [ ] **`model_performance_series` rebuild** after the MLB quarantine — 108 points built partly
      from flagged rows.

---

## What "done" looks like

Every trading domain has at least one assertion that fails when the venue moves; `sibyl doctor`
names the domains that do not; the codex backlog is landed and deployed; and the memory index
fits on one screen.

The test of whether this worked is not that the checks exist. It is that the next wrong event is
found by a check rather than by an audit.
