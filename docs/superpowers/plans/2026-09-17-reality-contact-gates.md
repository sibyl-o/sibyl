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

**Rewritten after a panel review of the first draft.** Its verdict: *"This ADR does not close the
class it was written for. It ranks checks, then specifies them so the ranking cannot do the work.
Several acceptance lines train an implementer to reproduce the failure mode the decision text just
warned about."* The acceptance criteria below are the part that changed most — the previous ones
would have produced green checks over a system still trading the wrong event.

### 1.0 The independent determination writer — EVERYTHING depends on this

Nothing else in this phase is real until this exists. The previous draft declared independent
anchoring a precondition and then specified five scripts, none of which provided it.

**SHIPPED for Kalshi weather, 2026-09-17.** `migrations/versions/069_venue_determination.py`
(069 because `066` is claimed by the open #2082 and `068` by the open #2233/#2236),
`src/sibyl/reality/kalshi_determination.py` (the decode path — stdlib + `httpx`, no `sibyl`
import at all), `src/sibyl/reality/determination_store.py` (INSERT-only writer),
`LiveTrader._capture_venue_determinations` (the hook, fired BEFORE the settler and not
conditioned on its result). **No other domain is instrumented.**

- [x] A second writer records the venue's **determination** — settled YES/NO, official
      observation, and the vintage of the series resolved against — **transcribed from the venue,
      never recomputed from anything we parsed.** Independence is a property of the DERIVATION
      PATH, not of the file: a separate module that imports the ticker parser, reuses its
      geometry, or re-derives the outcome from our own recorded fields is not a second record.
      The acceptance question is *"if our parser is wrong about what this contract settles, does
      this column still hold the right answer?"*
      **Partially — the venue serves the determination and NOT the observation or the vintage.
      See ADR-031 "OPEN GAP" and `src/sibyl/reality/README.md`. No observation column was
      created, because the only value available to fill it is ours.** Independence is asserted
      mechanically (`tests/unit/reality/test_independence.py`: a fresh-interpreter import closure
      plus an AST walk that catches a lazy function-level import).
- [x] Written **at settlement time**, while the venue still serves it. Settled Kalshi markets
      rotate out after ~2–3 months.
- [x] Append-only, joined to the existing ledger row. Enforced in the DATABASE by a
      `BEFORE UPDATE OR DELETE` trigger that raises — not by the discipline of future writers.
- [x] **Acceptance:** a row written by this path disagrees with the parser's outcome on at least
      one live weather contract today. If it agrees everywhere, check whether it is genuinely a
      second source or has collapsed onto the same code path.
      **Met on THREE of the four contracts of one real event.** `KXHIGHCHI-26SEP16`, captured
      live into `tests/unit/reality/fixtures/kxhighchi_26sep16.json`: the venue settled `T71` NO
      (its rule is "less than 71") while our parser reads `T` as "at or above"; it settled
      `B75.5` YES (its interval is [75, 76]) while our parser reads `B` as a bound; `B77.5`
      likewise. The production settler is driven over these tickers with a synthetic observation
      and the check goes red —
      `tests/unit/scripts/test_check_determination_agreement.py::TestItCanActuallyFail`.
- [x] **Accept that most existing history cannot be re-identified.** Anything older than the API
      window has no recoverable determination. Mark it, do not pretend to check it.
      **No backfill was attempted and none should be.** Capture starts at the next settle sweep,
      so every row settled before deploy reports `missing:no_capture` and the check reads FAIL
      until the window has turned over. That is the honest reading of an uninstrumented history,
      not a false positive to suppress.

### 1.1 Determination agreement — `scripts/check_determination_agreement.py`

**SHIPPED 2026-09-17, weather only.** Three states (exit 0 PASS / 2 FAIL / 3 INSUFFICIENT; exit 1
is reserved for the script itself failing, so a crash can never be read as a verdict).

- [x] Compare our recorded and scored outcome against the **determination column**, not against
      `strike_type`/`floor_strike`/`cap_strike`/`rules_primary`. Those are contract spec — a
      precondition that we read the contract right, never evidence of identity.
      None of those four fields is read anywhere in the script.
- [x] **Acceptance:** must disagree on a **settled outcome or observation**, not merely on the
      strings `CLIMDW` and `between`. A version that only compares metadata is a parser-regression
      test mislabelled as an identity check, and passes the moment the parser copies the field.
      **Demonstrated on the real event above: 3 mismatches, 1 agreement, verdict FAIL.**
- [x] Coverage is reported as expected-versus-present and a settled row with no usable
      determination is a FAILURE, not an excluded row. The join is a dictionary lookup with an
      explicit miss branch, so an inner join cannot be expressed.
- [x] The disagreement region is reported per named hypothesis (inversion, scorer-stuck-on-NO,
      scorer-stuck-on-YES), sized over DISTINCT CONTRACTS rather than rows, and a one-armed
      sample is INSUFFICIENT however long it has been green. The boundary-shaped hypotheses
      (wrong station, near-strike geometry, wrong vintage) report `UNSAMPLED`, not zero — sizing
      them needs the observation the venue does not publish.
- [x] Read-only, and it sees quarantined rows: no `AND NOT COALESCE(quarantined, FALSE)` in any
      query, flagged rows are compared like any other and counted separately.
- [x] A panel round on the built head named SIX mutations that survived, every one of them below
      `evaluate_agreement` — the pure comparison was well pinned and the DB/CLI boundary was not.
      All six were RUN and confirmed surviving, then closed: the `_LEDGER_SQL` WHERE clause is
      pinned as an exact predicate list, `_load` and `main()` are exercised against a fake DB, the
      reader's own import closure is asserted, a mixed-case verdict is UNREADABLE in the reader
      too, and the independence guard now sees `import_module("…")` as an import.
- [x] Four fail-open paths the same round constructed were also closed: freshness is measured over
      USABLE captures only (a heartbeat of failed fetches no longer certifies a dead decode path);
      an unmeasurable capture age is INSUFFICIENT rather than silence; a stale SETTLE path is
      INSUFFICIENT (old rows agreeing with old determinations is not evidence that anything is
      being scored today); and the kill switch logs once instead of disabling the instrument
      invisibly.
- [x] **Capture eligibility is no longer open-rows-only.** A contract leaves the open set the
      instant our settler resolves it, and our settler resolves on an NWS observation that can be
      published BEFORE the venue finalises — so the row settled carrying only `result=''` and
      nothing ever re-asked, a permanent unhealable failure. A backfill leg (`uncaptured_settled_
      tickers`) adds settled ledger contracts with no usable determination, which also reaches the
      two populations the sweep never offered: contracts held as POSITIONS (the rows with real
      money on them) and contracts dead-lettered after three misses.
      *(Corrected 2026-09-25, #2345: it reaches neither. A dead-lettered contract never settles,
      so it has no settled row. Since #2313 a held weather position settles only on a captured
      verdict, so it has none until one is captured. The sweep now offers its held contracts
      to the capture directly.)*
- [x] The capture pass is bounded in WALL CLOCK, not only in exceptions. It is synchronous on the
      settle path and 25 tickers × 4 attempts × a 10s venue timeout is ~16 minutes of stalled
      weather settlement.
- [ ] **Still to do, named:** a systemd timer + alerting on exit 2 AND 3 (INSUFFICIENT is the
      dead-path signature), the `sibyl doctor` per-domain coverage column (§1.6), promoting
      `venue_settled_ledger_open` to a verdict state behind an expected-skip allowlist (an
      operator decision — `KXWIND` never settles by construction), and domains other than weather.
      **Nothing runs this on a schedule yet**, so every verdict above is one that something must
      still be asked for.

### 1.2 Account reconciliation — `scripts/check_venue_reconciliation.py`

- [ ] Venue statement cash/positions/fills **and** an internal P&L computed from the independent
      determination column; disagreement between them is in scope.
- [ ] **Acceptance:** flags the multiplier defect on replay before #2210, passes after — *and*
      catches at least one of side-reversed, fee-omitted, quantity-mis-booked on synthetic input.
      The #2210 replay alone is a golden, not a form.
- [ ] **This is not evidence of event identity.** A wrong event settling in the same bin
      reconciles perfectly. It is mandatory for payoff defects and mute on binding defects.

### 1.3 Calibration band — `scripts/check_calibration_band.py`

- [ ] **Only after 1.0 lands.** Calibration against our own outcomes measures us against us:
      58.8% vs 44.8% on the *wrong* event is indistinguishable from the same gap on the right one.
- [ ] Deduplicate by contract for frequency; report the venue's implied probability alongside ours.
- [ ] **Acceptance:** the form exists and is venue-anchored. "Flags MLB today" is a smoke test,
      not the definition of done — a snapshot is not a band.

### 1.4 Ladder partition — `scripts/check_ladder_partition.py`

Cheapest, weakest, and **no domain sign-off authority**. It catches a shape error and nothing else.

- [ ] Evaluate only over a **venue-complete rung set**, keyed by series+expiry from the venue —
      not from our fills. We hold 554 settled rows over 125 distinct contracts and do not trade
      every rung, so "settled YES sums to 1" is simply false as a ledger query.
- [ ] Missing rungs, voids, or an incomplete ladder → **INSUFFICIENT**, never pass or fail.
- [ ] **Do not use this as the weather acceptance gate.** The previous draft did, which is
      incoherent: if the identity is invariant under a bijection it cannot sign off a binding
      defect, and a literal implementation would fail today for missing rungs rather than for
      geometry — after which the obvious "fix" (restrict to complete ladders) makes it pass with
      the geometry bug still in place.

### 1.5 Settlement-rule branch fixtures

- [ ] Per branch of `rules_primary` — fallback source, void, tie, halt, substitution, revision
      after cutoff — a **synthetic observation plus the venue's expected action, driven through
      the scorer**, in CI.
- [ ] A committed `rules_primary` string is **not** a fixture. Asserting the clause exists never
      runs the fallback path, and the ice-storm case ships anyway.
- [ ] Rules text is how you discover branches. It is not the test.

### 1.6 Make "not instrumented" visible

- [ ] `sibyl doctor` gains a per-domain column whose value is **independent-realize coverage and
      freshness** — what fraction of settled rows carry a determination, and how stale.
- [ ] Not script presence. A file-existence column is the 34,000-test failure with a nicer name.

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
