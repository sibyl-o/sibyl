# research_verdicts — a terminal-decision archive

**Date:** 2026-08-27
**Status:** Approved in design. Not yet implemented.
**Scope:** Decision-support only, gate-isolated. Ships with an unrelated but
co-approved fix to the crypto RV overlay's fee gate (§10).
**Origin:** An investigation into why Sibyl's research loop does not compound
(6 parallel streams + adversarial verification, plus a 7-leg expert panel
consulted with the hypothesis withheld).

---

## 1. The objective

Make failed research **accumulate**. Today a hypothesis that is tested and dies
leaves either nothing, or prose. The next cycle starts from the same place.

This spec builds the missing half of a compounding loop. It deliberately does
**not** touch any promotion gate or the multiple-testing deflator — see §6 for
why that restraint is the whole design, not a limitation of it.

---

## 2. What is actually broken

Measured 2026-08-27 against the live repo and the gmk box. Every claim below
was verified at the source; agent-reported claims that did not survive
verification are excluded.

### 2.1 The structural mechanism: verdicts are computed on read

`promotion_trial_registry` (migration 044) freezes the trial *design* — the
incumbent, the metric, the bar — and deliberately carries **no verdict column**.
From `autopilot/promotion_candidates.py:487-493`, verbatim:

> `promotion_trial_registry` (migration 044) deliberately has NO status/verdict
> column — the table freezes the trial (incumbent + metric + thresholds); the
> Layer-1 verdict is always computed on read via `live_confirmation` so it
> reflects the live-settled evidence as of now.

This is a coherent design for goalpost-protection, and this spec preserves it.
But it has an unintended consequence: **there is no insertion target for a
negative conclusion.** A terminal evaluation produces no append-only event.

All seven panel legs, given only the schemas and docstrings and with the
hypothesis withheld, independently identified this as the structural blocker.
Two went further than the original diagnosis:

* **The on-read verdict is not even reproducible.** The evidence ledger it reads
  is subject to reconciler backfill, row quarantine, and age/size archival
  rotation. A failure verdict computed today may not be recomputable next cycle.
  The verdict has a finite TTL.
* **Pre-shadow deaths leave no PG trace at all.** Migration 051's "variants and
  gate-runs in Phase 5+" was never built: `register_seed_trial` is the sole
  production INSERT into `strategy_trials` (callers `scripts/run_r_strategies.py:167`
  and `scripts/seed_strategy_sleeves.py:105`). A hypothesis that dies before
  earning `shadow_production` exists only in a mutable JSON file.

### 2.2 The asymmetry: PASS is durable, FAIL is discarded

| Site | On success | On failure |
|---|---|---|
| `research/tournament.py` auto-promote | writes a `lessons` row with full `promotion_evidence()` — mean_ic, baseline_ic, DSR, streak, gate_reason, registry status before/after (`:1339-1372`) | **nothing** (the 10 `promoted=False` branches at `:1118-1284`) |
| `scripts/tournament_round.py:567-576` | keeps `[d.challenger_name for d in decisions if d.promoted]` | the 10 distinct `reason` strings are **dropped** |
| `deactivate_challenger` | — | flips `active: false`, records **no reason and no timestamp** |
| `autopilot/gate_sweep.py` | — | module exists specifically to record live-gate rejections, docstring says rejections are evidence; **zero production callers**, writes nothing |

### 2.3 Existing regime columns are populated with a constant

* `alpha_event_ledger.regime_id` — **1,113,233 / 1,851,929** rows populated, all
  with the literal `1`, the hardcoded neutral fallback in
  `LiveTrader._get_regime_state()` (no cycle signal ever sets a `regime` key).
* `model_performance_series.regime_id` — **0 / 1790** populated; migration 041
  states this in its own text.
* `RoundResult.cohort_label` — the tournament's only regime field — is dead,
  `""` at every construction site; no producer ever sets the payload key.

This is the single most important design input: **a regime field that defaults
instead of failing closed produces 1.1M rows of fiction.** §5 fails closed.

### 2.4 The nightly regime trail is too thin to key on

`data/regime/history.jsonl` on gmk: 125 gapless daily rows (2026-04-25 →
2026-08-27), but 7 of 11 axes are NULL on every row, `hurst_regime` is the
constant 2, `hmm_regime` is populated on 77/125 and **never once takes the bear
value**, and the snapshot does not record which price series produced it (it is
BTC — no `SPY_1d.parquet` exists on gmk). Not usable as a key, and no history
before 2026-04-25.

Additionally `regime_router.regime_label()` inverts bull/bear relative to every
other consumer, and its test suite locks the inversion in.

---

## 3. The principle

A compounding system needs two things Sibyl currently conflates into one:

| | Purpose | Decays? | Status |
|---|---|---|---|
| **Current-relevance model** | "what is true *now*" | yes, by design | exists — on-read verdicts, NIG posteriors with geometric forgetting |
| **Permanent archive** | "what was *concluded*, when, under what conditions, against what bar" | **never** | **does not exist** |

`research_verdicts` is the archive. It does not replace the on-read verdict; it
**snapshots** it at terminal moments. Nothing about migration 044's
goalpost-protection changes.

### 3.1 Records every terminal verdict, not only failures

A failure-only corpus has no base rate. It cannot distinguish *"this idea is
bad"* from *"everything failed that quarter"* — which is precisely the
distinction regime-conditioning exists to make. Cost is one `outcome` column.

---

## 4. Schema (migration `063`)

Current alembic head is `062_paper_ledger_reseed_quarantine`.

```sql
CREATE TABLE research_verdicts (
    verdict_id      BIGSERIAL PRIMARY KEY,

    -- WHAT was tried
    subject_kind    TEXT    NOT NULL,   -- challenger|model|strategy|feature|hypothesis
    subject_id      TEXT    NOT NULL,
    subject_version INTEGER,            -- NULL for unversioned subjects
    domain          TEXT    NOT NULL,

    -- WHAT HAPPENED (the column nothing in the system currently has)
    outcome         TEXT    NOT NULL,   -- PASS|FAIL|INSUFFICIENT|ABANDONED
    stage           TEXT    NOT NULL,   -- tournament_round|auto_promote|live_gate|revocation|deactivation
    reason_code     TEXT    NOT NULL,   -- machine-readable, e.g. 'dsr_below_floor'
    reason_detail   JSONB,              -- observed vs bar, as numbers
    bar             JSONB,              -- what it was judged against

    -- WHEN, over what evidence
    decided_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    evidence_start  TIMESTAMPTZ,
    evidence_end    TIMESTAMPTZ,
    n_observations  INTEGER,

    -- REGIME (exogenous, point-in-time, lagged)
    regime_label    TEXT,               -- NULL = UNMEASURABLE. Never a default.
    regime_asof     DATE,
    regime_inputs   JSONB,              -- the raw observables behind the label
    regime_taxonomy TEXT,               -- 'macro_v1' — versioned, never re-labelled

    -- provenance
    build_sha       TEXT,
    source          TEXT    NOT NULL,   -- which writer produced this row

    CONSTRAINT research_verdicts_outcome_ck
        CHECK (outcome IN ('PASS','FAIL','INSUFFICIENT','ABANDONED')),
    CONSTRAINT research_verdicts_regime_pair_ck
        CHECK ((regime_label IS NULL) = (regime_asof IS NULL))
);

CREATE INDEX ix_research_verdicts_subject
    ON research_verdicts (domain, subject_kind, subject_id);
CREATE INDEX ix_research_verdicts_regime
    ON research_verdicts (regime_taxonomy, regime_label)
    WHERE regime_label IS NOT NULL;
CREATE INDEX ix_research_verdicts_decided
    ON research_verdicts (decided_at DESC);
```

### 4.1 Append-only, enforced

A `BEFORE UPDATE OR DELETE` trigger raises. Same argument that makes
`strategy_trials.COUNT(*)` monotonic — and there, the invariant is held by
convention plus a quarantine prefix. Here it is held by the database.

Correction of an erroneous row is a **new row** with
`stage='correction'` and `reason_detail.corrects_verdict_id`.

### 4.2 Four decisions worth arguing with

1. **`regime_label` NULL means unmeasurable, never a default** (§2.3's lesson).
   The paired CHECK constraint makes a label without an as-of date
   unrepresentable.
2. **`regime_taxonomy` is versioned.** This answers the partition-shopping
   attack: a new taxonomy is a *new label*, old rows keep the label they were
   judged under. Append-only + versioned taxonomy makes history un-shoppable.
3. **`regime_inputs` stored beside the label** — permits retroactive relabelling
   under a new taxonomy without mutating the decision-time label.
4. **`bar` is stored, not referenced.** A later reader must be able to tell
   whether the bar moved. A foreign key to a mutable threshold would defeat this.

---

## 5. The regime label — `macro_v1`

Three buckets: **`risk_on` / `neutral` / `risk_off`**. Deliberately small K —
many buckets means thin cells, and thin cells are the attack surface.

**Inputs** (all verified present on gmk, `2020-01-02 → 2026-08-26`, refreshed
07:31 on 2026-08-27): `VIXCLS`, `BAMLH0A0HYM2`, with `T10Y2Y` recorded in
`regime_inputs` but not initially gating.

**Exogeneity.** The label is computed from macro observables, never from the
series under test. This is the condition the panel named as necessary for a
regime label to be usable at all: today's in-repo regime detectors (`hmm_regime`,
`VolPercentileRegime`) are fit on the series they classify.

**The lookahead fix.** `VIXCLS` for day D is stamped `D 00:00` but is D's
*close*, published ~21:15 UTC. `MacroDataProvider.latest_value`
(`domains/shared/macro_provider.py:196`) filters `timestamp <= as_of`
inclusively, so an `as_of = D` read leaks up to ~21 hours. **The label reads
`as_of = decision_date − 1 business day.`**

**Fail-closed.** Missing series, a stale series (last observation older than a
configured tolerance), or a degenerate value yields `regime_label = NULL` with a
recorded reason. It never yields a default bucket. The mac checkout's macro
parquet is stale to 2026-03-05, which makes this path exercisable in tests
against real data.

**Frozen thresholds.** The cut points live in code as module constants named
with the taxonomy version. Changing them requires a new version string; the old
version's rows are never relabelled.

---

## 6. Gate isolation — the whole design

The panel was asked whether, once negative results are queryable by regime, it
would be legitimate to deflate the DSR by regime-conditional trial counts
instead of the global count. **All seven legs said no** (three allowed a narrow
conditional path under preconditions this spec does not attempt).

Measured against the repo's own `deflated_sharpe_ratio`
(`research/tournament.py:249-286`), with `sharpe=2.0, n_obs=60`:

| `n_trials` | DSR | Outcome |
|---|---|---|
| 100 | 0.0011 | reject |
| 10 | 0.7913 | clears the 0.5 eligibility floor **and** the 0.6 auto-promote floor |

And `n_trials <= 1` disarms the PBO hard gate entirely (`hard_gating = n_trials > 1`).

The codebase already blocks this manoeuvre under a different key —
`_effective_n_trials` floors on the ever-tried count "because of the
cull-then-DSR-weakens laundering the panel flagged"
(`strategy_tournament.py:332-337`); `_tighten_n_trials_with_cumulative` is
documented as "a pure tightening… can only raise n_trials, never lower it"
(`retrain_loop.py:1426-1430`); and the locked decision protocol states **"No
slicing. No post-hoc sub-periods, no subset selection."**

One additional attack the panel surfaced that the code review did not: with
regime cells, the existing quarantine mechanism gains a payoff — **migrating
failures out of a cell lowers that cell's bar.**

### 6.1 The constraint, made structural

```
ALLOWED READERS    learning/synthesis_panel.py  ·  operator portal (read-only)
FORBIDDEN          DSR n_trials · sports_promotion · live_secondary
                   · equities 6-metric gate · live_confirmation
```

Enforced by an import-graph test asserting that no module reachable from the
promotion gates or the DSR path imports the reader. Convention rots; a test does
not.

---

## 7. Writers

| Site | Today | After |
|---|---|---|
| `tournament.py` 10 × `promoted=False` | computed, discarded by caller | one row each, `stage='auto_promote'` |
| `tournament.py` promotion path | `lessons` + `promotion_evidence()` | also one row (symmetry — see §3.1) |
| `autopilot/gate_sweep.py` | zero callers, writes nothing | wired as a writer; it already computes exactly this shape and is read-only by construction |
| `deactivate_challenger` | `active: false`, no reason, no timestamp | one row, `stage='deactivation'` |
| model revocation | markdown post-mortem | one row, `stage='revocation'` |

All writes are **fail-soft**: a ledger failure logs and continues. This is an
observability store; it must never be able to break a research cycle.

---

## 8. Reader

`learning/synthesis_panel.py`. Today it dedupes only against past *proposals*,
via a soft title-only 28-day/30-item prompt string, and pruned losers are
structurally invisible because `write_leaderboard` iterates `active_only=True`.
It has never seen a negative result. That is the entire flywheel gain.

The injected evidence is *advisory context in a prompt*, not a hard filter — a
regime-conditional failure should discourage a re-proposal, not forbid it.

---

## 9. Phasing

1. **Spine** — migration 063, ledger module, `macro_v1` label, tests. No writers,
   no readers.
2. **Writers** — the five sites in §7.
3. **Reader + backfill** — synthesizer wiring, plus a one-time operator-run
   backfill of the markdown corpus (MLB look-1 FAIL, v8 levers forensic,
   ADR-028 invalidation, v9 gate forensic, butterfly/gamma_scalp kills) stamped
   `source='backfill:manual'` so hand-entered rows can never masquerade as
   live-captured.

Each phase is a separate PR, panel-reviewed before merge.

---

## 10. Co-approved fix: the RV overlay's n=1 fee gate

Unrelated to the store; approved in the same session; ships as its own PR.

**The defect.** `trading/crypto_rv_overlay/sampler.py:203` estimates the entry
fee at a hardcoded one contract:

```python
est_fee = _kalshi_fee_cents(entry_price_cents, n_contracts=1)
```

which feeds `net_edge_cents_after_fees` and thence Rule 5
(`edge_threshold_ok`: `net_edge >= max(6, 1.5 × spread)`). The book, meanwhile,
charges the real quantity at `scripts/run_crypto_rv_soak.py:323`.

**Why the obvious fix is wrong.** `kalshi_fee_cents(price, n)` returns the
**aggregate** fee for the order, ceiled once; `gross` in
`net_edge_cents_after_fees` is **per-contract**; `edge_threshold_ok` compares
per-contract. Passing the real `n` would subtract an aggregate fee from a
per-contract edge — a units error scaling linearly in `n`. The correct quantity
is the **amortized per-contract fee**, `kalshi_fee_cents(price, n) / n`.

**Magnitude.** On a 2¢ contract the gate charges 1.0¢/contract
(`ceil(0.1372) = 1`); amortized at n=50 the true cost is `7/50 = 0.14¢`. Against
Rule 5's 6¢ floor that is a ~14% over-charge, applied selectively to cheap tails.

**Why it matters beyond the arithmetic.** ADR-027 retired the cheap-tail
convexity thesis partly on a fee argument. Its "50% of premium at 2¢" figure is
itself an n=1 `ceil` artifact that amortizes to 7.0% at n=50. A live gate that
over-charges cheap tails suppresses the evidence that could refute the ADR — an
epistemically closed loop.

**Quantifying the bias.** The ceil is the entire source of the `n`-dependence.
The exact unrounded per-contract rate is `7·p·(100−p)/10000` cents:

| price | unrounded per-contract | gate charges (ceil @ n=1) | over-charge |
|---|---|---|---|
| 2¢ | 0.1372¢ | 1.0¢ | **7.29×** |
| 10¢ | 0.63¢ | 1.0¢ | 1.59× |
| 50¢ | 1.75¢ | 2.0¢ | 1.14× |

The penalty is not uniform conservatism — it is a 7× tax applied selectively to
cheap tails and a 1.14× tax applied to the middle.

**Ordering constraint, and the fix.** Rule 5 gates *before* Rule 7 sizes, so the
gate cannot know the true `n`. Rather than introduce a reference-size constant
(a new free parameter, and one that under-charges if set too high), the fix is
two-pass and parameter-free:

1. **Rule 5 (pre-sizing)** uses the exact unrounded per-contract rate
   `7·p·(100−p)/10000`. This is the asymptotic amortized cost and removes the
   selective cheap-tail bias entirely.
2. **After Rule 7 sizes**, re-apply `edge_threshold_ok` with the *true* amortized
   fee `kalshi_fee_cents(price, n) / n`. A trade that no longer clears is
   rejected with a distinct reason code (`edge_below_threshold_post_size`).

Step 2 is what makes step 1 safe. Today's single n=1 check is conservative but
biased; this design is unbiased *and* cannot let through a trade whose real
amortized fee kills it, because the final check sees the real `n`.

Integer discipline is preserved: step 1 compares in hundredths of a cent
(`gross × 100` vs `7·p·(100−p)/100`) rather than introducing floats into a
money path.

`bounded_size_cents` caps a leg at `max_leg_cents = 2_500` ($25), so at 2¢ a leg
may carry up to 1250 contracts and at 50¢ only 50 — cheap contracts get the most
amortization, which is exactly where the n=1 bias was worst.

**Risk: none to any live instrument.** Verified 2026-08-27: the
`sibyl-crypto-rv-soak` unit does not exist on gmk (`systemctl list-unit-files
'*rv-soak*'` → 0 unit files) and no RV soak data has ever been written. No
pre-registration references the RV overlay.

**Related finding, not fixed here.** Memory records "v18 flag OFF until RV-soak
GO (≥14d)". That soak's unit was never deployed, so the GO condition cannot be
met — v18 is blocked on a gate whose producer does not exist. Same class as
`gate_sweep.py` having zero callers. Flagged for a separate decision.

---

## 11. Testing

TDD throughout. The tests that must exist before the code:

* **Label — point-in-time.** A label computed for date D must not change when
  data after D is appended. Constructed by computing D's label, appending later
  observations, recomputing, asserting equality.
* **Label — no same-day lookahead.** Asserts the read is `D − 1 business day`;
  mutating D's own observation must not change D's label.
* **Label — fail-closed.** Missing series, stale series, and degenerate values
  each yield NULL with a reason, never a bucket. Mutation-verified: breaking the
  fallback must redden this test specifically.
* **Ledger — append-only.** UPDATE and DELETE both raise.
* **Ledger — NULL is never a default.** A write with unavailable macro data
  stores NULL, and the read path reports the count it dropped rather than
  silently filtering.
* **Gate isolation — import graph.** No module reachable from the promotion
  gates or the DSR path imports the reader.
* **Fee gate — units.** A test pins the concrete per-contract values rather than
  an inequality: on a 2¢ contract, 1.0¢ under the old n=1 ceil, 0.1372¢ under the
  unrounded rate, 0.14¢ amortized at n=50. Bare inequalities are excluded — a
  prior defect in this repo was satisfied by 1e-17 of float dust.
* **Fee gate — the second pass actually rejects.** A constructed case that clears
  Rule 5 on the unrounded rate but fails on the true amortized fee at the sized
  `n` must be rejected with `edge_below_threshold_post_size`. Mutation-verified:
  deleting the second pass must redden this test specifically.
* **Fee gate — no float in the money path.** Asserts the comparison is integer
  throughout.

---

## 12. What this deliberately does not do

* Does **not** add a verdict column to `promotion_trial_registry`. That table's
  no-verdict design is preserved; this store snapshots alongside it.
* Does **not** change the DSR deflator, any promotion gate, or
  `live_confirmation`.
* Does **not** change `tournament_posteriors`' geometric forgetting. Decay is
  correct for a current-relevance model; the archive is the separate thing.
* Does **not** make the synthesizer's use of failure evidence a hard filter.
* Does **not** attempt the pre-registered regime-specific-hypothesis path that
  three panel legs allowed. If it is ever wanted, it is its own spec with its own
  pre-registration.

---

## 13. Risks

| Risk | Mitigation |
|---|---|
| The store becomes a gate input by drift | Import-graph test (§6.1) |
| Regime label silently defaults, repeating the `regime_id=1` failure | Fail-closed to NULL + paired CHECK constraint + mutation-verified test |
| Taxonomy changes retroactively relabel history, enabling partition shopping | `regime_taxonomy` version column + append-only trigger |
| Writers slow or break a research cycle | All writes fail-soft |
| The corpus is too small to be useful for months | Phase 3 backfills the existing markdown corpus; the store is useful as an operator surface before it is useful to the synthesizer |
| gmk macro data goes stale, silently NULLing every label | Staleness tolerance is explicit and the read path reports drop counts |
