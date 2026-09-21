# research_verdicts — a terminal-decision archive

**Date:** 2026-08-27
**Status:** Approved in design; revised after a 7-leg adversarial panel review
(2026-08-27) that overturned two core claims — see §4.2.1 (retraction) and §6.1
(containment). Not yet implemented.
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

Two panel legs argued the opposite: a table containing PASS rows makes
`SELECT count(*) ... WHERE subject_id = X` a tempting substitute for the DSR's
`n_trials`, lowering the barrier to exactly the coupling §6 forbids. That
objection is real, and it is answered by the database-role isolation in §6.1
rather than by discarding the base rate — the gate roles cannot read the table at
all, so there is no query for them to be tempted by. If isolation were only the
import test, the objection would win and PASS rows should be dropped.

### 3.2 Why a separate table rather than columns on `promotion_trial_registry`

One leg argued this is a split-brain anti-pattern: a trial's terminal state
belongs on the trial row, and treating migration 044's omission as immutable law
guarantees join anomalies. The argument has force, but two facts decide against
it:

* **Most deaths never reach that table.** A hypothesis that dies in the
  tournament never earns `shadow_production` and so has no
  `promotion_trial_registry` row to carry a verdict column. Putting terminal
  state there would capture only the small minority of failures that got far
  enough to be pre-registered — the opposite of the goal.
* **044's no-verdict property is load-bearing.** It is what guarantees a frozen
  bar cannot be edited after seeing data.

The middle path, adopted from a second leg: keep the separate table, but add a
nullable `trial_id` foreign key so a verdict traces back to its frozen trial
design where one exists, instead of string-matching on `subject_id`.

---

## 4. Schema (migration `063`)

Current alembic head is `062_paper_ledger_reseed_quarantine`.

```sql
CREATE TABLE research_verdicts (
    verdict_id      BIGSERIAL PRIMARY KEY,

    -- WHAT was tried
    subject_kind        TEXT NOT NULL,  -- challenger|model|strategy|feature|hypothesis
    subject_id          TEXT NOT NULL,  -- DISPLAY LABEL ONLY — not an identity
    subject_fingerprint TEXT NOT NULL,  -- content hash of the DEFINITION (§4.2.1 attack A)
    subject_version     INTEGER,        -- NULL for unversioned subjects
    domain              TEXT NOT NULL,
    trial_id            BIGINT REFERENCES promotion_trial_registry(trial_id),  -- NULL pre-shadow
    idempotency_key     TEXT NOT NULL,  -- writer-supplied; dedupes crash-retries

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
    regime_label      TEXT,             -- NULL = UNMEASURABLE. Never a default.
    regime_asof       DATE,
    regime_inputs     JSONB,            -- the raw observables behind the label
    regime_inputs_hash TEXT,            -- hash of the exact inputs used
    regime_taxonomy   TEXT,             -- 'macro_v1' — versioned, never re-labelled

    -- provenance
    build_sha       TEXT,
    source          TEXT    NOT NULL,   -- which writer produced this row
    written_by      TEXT    NOT NULL,   -- service account
    write_trigger   TEXT    NOT NULL,   -- e.g. 'tournament.py:auto_promote'

    CONSTRAINT research_verdicts_outcome_ck
        CHECK (outcome IN ('PASS','FAIL','INSUFFICIENT','ABANDONED')),
    CONSTRAINT research_verdicts_regime_pair_ck
        CHECK ((regime_label IS NULL) = (regime_asof IS NULL)),
    -- the label is read as of D-1 business day, so it must PRECEDE the decision.
    -- (A panel leg proposed equality here; that would re-admit the ~21h lookahead
    --  §5 exists to close.)
    CONSTRAINT research_verdicts_regime_lag_ck
        CHECK (regime_asof IS NULL OR regime_asof < decided_at::date),
    CONSTRAINT research_verdicts_idem_uq
        UNIQUE (idempotency_key)
);

CREATE INDEX ix_research_verdicts_subject
    ON research_verdicts (domain, subject_kind, subject_fingerprint);
CREATE INDEX ix_research_verdicts_regime
    ON research_verdicts (regime_taxonomy, regime_label)
    WHERE regime_label IS NOT NULL;
CREATE INDEX ix_research_verdicts_decided
    ON research_verdicts (decided_at DESC);
```

`decided_at` is **always** the database `DEFAULT now()` and is never supplied by
a writer (§4.2.1 attack C). `idempotency_key` closes the crash-retry double-count:
a writer that dies after INSERT but before committing its own round writes the
same key on retry and the UNIQUE constraint absorbs it.

### 4.1 Append-only, enforced

A `BEFORE UPDATE OR DELETE` trigger raises. Same argument that makes
`strategy_trials.COUNT(*)` monotonic — and there, the invariant is held by
convention plus a quarantine prefix. Here it is held by the database.

Correction of an erroneous row is a **new row** with
`stage='correction'` and `reason_detail.corrects_verdict_id`.

### 4.2 Decisions, and a retracted claim

1. **`regime_label` NULL means unmeasurable, never a default** (§2.3's lesson).
   The paired CHECK constraint makes a label without an as-of date
   unrepresentable.
2. **`regime_taxonomy` is versioned** — a new taxonomy is a *new label*; old rows
   keep the label they were judged under.
3. **`regime_inputs` stored beside the label** — permits retroactive relabelling
   under a new taxonomy without mutating the decision-time label.
4. **`bar` is stored, not referenced.** A later reader must be able to tell
   whether the bar moved. A foreign key to a mutable threshold would defeat this.

#### 4.2.1 RETRACTED: "append-only + versioned taxonomy makes history un-shoppable"

The first draft asserted this. It is **false**, and three legs independently
constructed surviving attacks. Append-only prevents *erasure*; versioned taxonomy
prevents *relabelling*. Neither touches what history *means*.

**Attack A — identity churn (the strongest; needs no taxonomy machinery at all).**
`subject_id` is free text, minted independently by five writer sites. Re-run a
failed hypothesis under a new slug and its history attaches to a different
identity: a clean record, with no row mutated. The reader's dedup is a soft
title-only prompt string, so a rename defeats that too. **The archive would
accumulate rows but not knowledge.**

*Mitigation:* rows carry `subject_fingerprint` — a content hash of the
hypothesis *definition* (parent model, feature set, hyperparameters, target),
not its name. Identity is what a thing *is*, not what it was called. The reader
keys on the fingerprint; `subject_id` becomes a display label.

**Attack B — boundary hysteresis / cut-point flicker.** The same idea falls in
two different cells on adjacent days when an input sits near a cut. Frozen
constants do not prevent this.

*Mitigation:* a band around each cut point resolves to `NULL` (fail-closed),
never a flip.

**Attack C — decision-time shopping.** Choosing *when* to declare a trial
terminal selects its regime cell.

*Mitigation:* `decided_at` is set by the database (`DEFAULT now()`), never passed
by the writer, and `regime_asof` is derived from it rather than supplied.

**Residual, unmitigated:** an operator determined to shop can still choose which
hypotheses to run in which conditions. No schema prevents that. This is
acknowledged rather than papered over — and it is the second reason §6's global
deflator must not be regime-conditioned.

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

**Applicability — the label is NOT computed for every domain.** A macro risk
regime is meaningful for equities, crypto, and futures. It is noise for NHL, MLB,
and NFL, and misleading for weather: an NHL challenger that failed during a
credit-spread widening did not fail *because* of it, and a label that implies
otherwise is worse than no label. Those domains receive `regime_label = NULL`
with reason `regime_not_applicable`.

This is deliberately *not* solved by minting a per-domain taxonomy. Domain-scoped
labels would multiply the partition space — more taxonomies means more cells,
which is the cell-thinning surface §6 and §4.2.1 exist to keep small. If a sports
domain later needs a conditioning variable, the right one is domain-native
(injury load, rest days, travel) and it earns its own spec and its own
pre-registration.

**Consequence, stated honestly:** on day one the regime dimension is populated
only for the financial domains. The archive is still complete — every terminal
verdict is recorded — but regime-conditional *reads* cover a subset. The reader
reports that subset explicitly rather than silently filtering.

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

**Frozen thresholds — pinned, not gestured at.** A label that cannot be
reproduced cannot be tested. `macro_v1` is exactly:

```python
# UNITS, verified against the stored parquet 2026-08-27 (2020-01-02 -> present):
#   VIXCLS        index points. observed 11.86 - 82.69, p10/p50/p90 = 13.74/18.92/29.58
#   BAMLH0A0HYM2  PERCENT, not basis points. observed 2.59 - 10.87,
#                 p10/p50/p90 = 2.87/3.54/5.16
# An earlier draft of this spec wrote these cuts as 350/500 "bps" — at percent
# units that threshold is never reached and every day would label risk_on.
MACRO_V1_VIX_CALM   = 16.0   # VIXCLS below this          -> risk_on candidate
MACRO_V1_VIX_STRESS = 26.0   # VIXCLS above this          -> risk_off candidate
MACRO_V1_OAS_CALM   = 3.25   # BAMLH0A0HYM2 PERCENT below -> risk_on candidate
MACRO_V1_OAS_STRESS = 4.75   # PERCENT above this         -> risk_off candidate
MACRO_V1_HYSTERESIS = 0.05   # +/-5% band around every cut -> NULL, never a flip

# both agree -> that label; they disagree -> neutral; either inside its
# hysteresis band -> NULL (regime_boundary), never a flip
```

A units test is mandatory (§11): the label computed over the real stored series
must produce **all three** buckets across history. A taxonomy that can only ever
emit one label is the units bug above, silently.

Changing any constant requires a new taxonomy version string; existing rows are
never relabelled.

**Boundary hysteresis.** An input inside the ±5% band around a cut point yields
`NULL`, not a bucket. Without this, the same hypothesis lands in different cells
on adjacent days purely from cut-point flicker (§4.2.1 attack B).

**Vintage realism — a known limitation.** The point-in-time test proves
determinism under *append*: recomputing an old label after new data arrives
returns the same answer. It does **not** prove vintage realism, because FRED
revises series. `VIXCLS` is not materially revised, but `BAMLH0A0HYM2` and
`T10Y2Y` can be. The store therefore records `regime_inputs` and
`regime_inputs_hash` so a later reader can detect that a label was computed from
values the vintage no longer holds. True ALFRED-style vintage reconstruction is
out of scope and is stated as a limitation rather than implied away.

---

## 6. Gate isolation — the whole design

The panel was asked whether, once negative results are queryable by regime, it
would be legitimate to deflate the DSR by regime-conditional trial counts
instead of the global count. **All seven legs said no** (three allowed a narrow
conditional path under preconditions this spec does not attempt).

Reproduced 2026-08-27 by calling the repo's own `deflated_sharpe_ratio`
(`research/tournament.py`) directly, `sample_sharpe=2.0, n_observations=60`:

| `n_trials` | DSR | Outcome |
|---|---|---|
| 100 | 0.001138 | reject |
| 10 | 0.791282 | clears the 0.5 eligibility floor **and** the 0.6 auto-promote floor |
| 2 | 0.999974 | clears everything |
| **1** | **1.000000** | **maximum possible score** — `sr_zero` is hardcoded to 0.0 at `n_trials == 1` |

The `n_trials = 1` row is the sharpest statement of the hazard, and it is worse
than a weak deflator: at `n_trials = 1` the PBO overfitting gate *also* disarms.
From `autopilot/overfitting_gate.py:427`:

```python
hard_gating = n_trials is not None and n_trials > 1
```

which then guards the vacuous check (`:428`), the PBO check (`:436`), and the
verdict block (`:454`). So a regime cell containing exactly one trial would score
a perfect DSR **and** skip overfitting gating entirely. Partitioning finely
enough to produce singleton cells is not a marginal weakening — it is a complete
bypass of both statistical gates simultaneously.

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

### 6.1 Containment — and an honest statement of its limit

**Revised after panel review. The first draft claimed an import-graph test made
this "structural". Six of seven legs called that theatrical, and they were
right.** An import test catches accidental Python coupling. It does not catch
raw `text("SELECT ...")` in a gate path, `importlib`, a materialized view or
cached config carrying regime counts, a portal endpoint later consumed by gate
code, or an operator reading the portal and typing a number into a manual
`n_trials` override.

**Real containment is at the database, not in the import graph:**

* `research_verdicts` lives in its own schema.
* Promotion-gate and DSR runtime roles get **no `SELECT`** on that schema.
* Writers get only `EXECUTE` on a `SECURITY DEFINER` append procedure — not
  table read access.
* The synthesizer and the portal get separate read-only roles.
* A **negative integration test** asserts the gate role's `SELECT` on
  `research_verdicts` raises a permission error.
* A CI check greps gate-path files for the table name **as a string**, not only
  as an import.

The import-graph test is retained as a **tripwire for accidental coupling**, and
is described as such rather than as a boundary.

#### 6.1.1 The path that is NOT contained, stated plainly

OpenAI's finding, which no amount of database permission fixes: the archive
feeds `synthesis_panel`, which chooses what gets proposed. Proposals then enter
the ordinary promotion process. **The archive therefore changes the tested
population even though no threshold function ever reads it.** It is not
gate-isolated; it is *upstream-selection-adjacent*.

The claim this spec is entitled to make is narrower than the first draft's:

> `research_verdicts` is never used to compute trial counts, thresholds, or live
> verdicts. It does influence which hypotheses are proposed, and that influence
> is a change to search behaviour that multiplicity accounting must continue to
> capture globally.

This is precisely why §6's global-`n_trials` discipline must remain untouched:
the global counter is what keeps counting while the archive changes *what* gets
tried. Mitigation: proposals carry `proposal_origin` and `source_verdict_ids`,
and a research-derived proposal must still be pre-registered before evidence
collection.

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
The exact unrounded per-contract rate is `7·p·(100−p)/10000` cents. This table is
about the **gate**, not the venue: it compares what Rule 5 charges at a
hardcoded `n=1` against the asymptotic amortized cost the book actually pays at
size, and it holds at either membership tier (see the Consequence below, where a
numerically identical `7.29×` means something different and is corrected):

| price | unrounded per-contract | gate charges (ceil @ n=1) | gate's over-charge vs amortized |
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

**Step 1 is anti-conservative, and that is deliberate.** Since
`ceil(n·r)/n >= r` always, the unrounded rate is a *lower bound* on the true
amortized fee — step 1 under-charges. All safety rests on step 2. Any early
return, skip, or `n=1` special case that bypasses step 2 is therefore a
**regression** against today's over-strict gate, not a neutral refactor. This
must be stated at the call site.

**Exact integer comparison — do not divide.** The first draft said "compare in
hundredths of a cent". An exhaustive sweep (p∈[1,99], n∈[1,1250], spread∈[0,11],
G∈[T,T+3]) found **0** false-passes for a correctly hundredths-scaled step 2 and
**1,480,284** for a naive `F // n` — so the panel's "mathematically broken"
verdict on hundredths was overstated, but a naive floor-divide really is broken.
Rather than defend a scaling that happens to work in the tested region, the
implementation cross-multiplies and is exact by construction. With `G` the
per-contract gross edge in cents, `T = max(6, round(1.5 × spread))` (already an
integer in the existing code), and `F` the aggregate fee:

```python
# pre-size (permissive by design, see above) — units: 1/10000 cent
10_000 * (G - T) >= 7 * p * (100 - p)

# post-size (the safety check) — units: whole cents, no division anywhere
n * (G - T) >= F          # F = (7*n*p*(100-p) + 9999) // 10_000
```

The post-size form is the aggregate comparison: `n·G >= F + n·T`. No rational is
ever materialised, so there is no rounding mode to get wrong and no float in the
money path.

**RESOLVED — venue citation obtained 2026-08-27.**
Source: <https://docs.kalshi.com/getting_started/fee_rounding> (Kalshi API
documentation, "Fee Rounding"), corroborated by the fee-schedule listing at
<https://kalshi.com/fee-schedule>.

What the venue actually does, verbatim from that page:

* Trade fee is *"rounded up to the nearest `$0.000001`"* — **not** to a whole cent.
* *"The fee accumulator is maintained per order across all fills regardless of
  whether the fills are taker or maker."*
* *"The fee accumulator carries rounding overpayment across an order's fills."*
* Balance precision targets: direct members `$0.0001` (0.01¢); non-direct members
  `$0.01` (1¢).
* Rebates are paid *"in increments of the user's target balance precision, capped
  so the fill's net fee cannot be negative."*

**The partial-fill hole is closed.** Because the accumulator is per order and
carries overpayment forward, a partially-filled order converges toward the cost
of a single equivalent fill rather than paying `Σ ceil(nᵢ·r)`. Kimi's concern
does not apply. The invariant test is still worth having, but as a regression
guard rather than an open question.

**Verified against Kalshi's own worked example.** The page states: a buy with
revenue `-$0.055000` and model fee `$0.00363825` yields trade fee `$0.003639`.
Computing `0.07 × 1 × 0.055 × 0.945` gives `$0.00363825` — an exact match, which
confirms both the rate and that `P` is the price in dollars.

**Consequence: whether the ceil in `kalshi_fee_cents` is an artifact depends
entirely on the membership tier — and under one of the two answers it is the
venue exactly.** *(This paragraph, the table beneath it, the caveat that used to
follow them, and §10.1's opening were rewritten on 2026-09-08. As first written
on 2026-08-27 they asserted the over-charge unconditionally, stopping one step
short of the venue's balance alignment; that version was then cited into a 7-leg
panel with its own caveat dropped, and five legs re-derived the arithmetic and
inherited the error. The arithmetic was never the defect. The heading was — so it
is replaced here rather than annotated, which is also why you are not reading a
correction banner above stale text.)*

With `p` in integer cents, `7·n·p·(100−p)` is the raw **trade** fee *exactly*,
in units of 1/10000 cent — which is precisely `$0.000001`, the venue's trade-fee
granularity, so for integer-cent prices that granularity is a no-op. What is not
a no-op is the balance alignment that follows it. The page defines

    net fee = trade fee + rounding fee − rebate      (always ≥ $0.00)

where the rounding fee is the adjustment that restores the user's target balance
precision — `$0.01` for a non-direct member, `$0.0001` for a direct one. At an
integer-cent price and an integer contract count the stake `n·p` is already
aligned to *both* targets, so the alignment falls entirely on the fee, and the
venue's net fee is `ceil_to_precision(raw fee)`. Read at the two precisions that
resolves in opposite directions:

* **Non-direct member (`$0.01`): `kalshi_fee_cents` is exactly right**, because
  `ceil_to_$0.01(raw fee)` *is* `ceil_cent(raw fee)`. Checked exhaustively on
  2026-09-08 over all 99 integer-cent prices × 1–2000 contracts in exact
  `Decimal`: **0 mismatches.** That check is exact for **taker fills compared on
  the order aggregate at integer-cent prices and integer contract counts**; it
  does not vary the maker/rebate leg, the sell-side alignment direction, or a
  multi-fill order at mixed prices.
* **Direct member (`$0.0001`): the whole-cent ceil over-charges.** The residual
  is the gap between a whole cent and a hundredth of one — at (2¢, n=1) the
  venue's aligned net fee is `$0.0014` against the repo's `$0.01`, a residual of
  **`$0.0086`**, nearly the entire cent. (An earlier version of this correction
  said the residual was "bounded by `$0.0001` granularity". That was wrong:
  `$0.0001` is the *alignment* grain, not the size of the discrepancy.)

The domain restriction is load-bearing, and the venue's own worked example shows
why: it prices a fill at `$0.055` — a half-cent price, off the integer-cent grid
— where `stake + fee` aligns to a net fee of `$0.005`, while `ceil_cent(fee)`
would give `$0.01`. At a half-cent price the two quantities genuinely differ. At
Kalshi's integer-cent binary grid they cannot.

The over-charge table is therefore a **direct-member** table, and its
denominator is that member's aligned net fee, not the unrounded rate:

| p | n | raw fee (¢) | direct-member net fee (¢) | `kalshi_fee_cents` (¢) | over-charge, DIRECT member only |
|---|---|---|---|---|---|
| 2 | 1 | 0.1372 | 0.14 | 1 | **7.14×** (residual $0.0086) |
| 10 | 1 | 0.6300 | 0.63 | 1 | 1.59× |
| 50 | 1 | 1.7500 | 1.75 | 2 | 1.14× |
| 2 | 50 | 6.8600 | 6.86 | 7 | 1.02× |
| 2 | 1250 | 171.5000 | 171.50 | 172 | 1.00× |

For a **non-direct** member every row of that column is `1.00×`. Only the first
row moves when the denominator is corrected — `0.1372¢` is the sole entry not
already on the `$0.0001` grid — so the `7.29×` this spec published on 2026-08-27
was measured against the *unrounded* rate, which no tier pays. Against a direct
member's actual net fee it is `7.14×`.

**On the caveat that used to sit below this table.** An earlier draft worried
that a non-direct member's single-fill whole-cent effect made the repo's ceil
"approximately right *by coincidence*", since the repo ceils the **fee alone**
while the venue aligns **revenue + fee** — "different quantities that only
sometimes agree." Both halves are now settled and neither survives as written.
The two quantities always agree at integer-cent prices and integer contract
counts, for the structural reason above; and the whole-cent effect on a
non-direct member is not something the ceil approximates by luck — it *is* the
venue's own alignment, reproduced exactly.

**The tier is unknown and it decides which column is our cost.** That is the
operator question §10.1 names. It is not, however, the *only* thing in the way:
the identity is established for taker fills on the order aggregate at
integer-cent prices, and maker/rebate legs, sell-side alignment, off-grid prices
and multi-fill orders are untested. So the honest short form is not "the repo is
right unless we are a direct member" — it is **"inside that domain the repo is
right unless we are a direct member, and outside it nobody has checked."** An
earlier draft of this paragraph used the shorter version, which is the form a
reader would quote and the one that drops the domain.

**The §10 gate fix above is tier-independent and is not affected by any of
this.** Its defect is that the gate charges a *one-contract* fee against a
per-contract edge: at n=50 on a 2¢ contract the true amortized cost is 0.14¢
non-direct (7¢ aggregate ÷ 50) or 0.1372¢ direct, against the gate's 1.0¢. The
two-pass fix stands at either tier.

**Scope note.** Correcting `kalshi_fee_cents` itself is deliberately *out of
scope* for this spec — see §10.1.

**Also unhandled:** a marketable order that walks the book pays fees at prices
worse than `entry_price_cents`, so step 2 understates. If the overlay is
single-level/post-only, the spec must say so in one sentence; otherwise the
post-size check must use the realised fill prices.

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

### 10.1 Out of scope, and why — the canonical fee function

The venue citation above establishes a fee identity, not a bug: for **taker buys
compared on the order aggregate at integer-cent prices**, `kalshi_fee_cents` is
**exactly** the venue's net fee for a **non-direct** member (0 mismatches over
198,000 price × size pairs, re-run independently 2026-09-11 and extended clean to
`C=1..2500`, which covers `max_leg_cents = 2_500` at 1¢) and **over-charges a
direct member by up to 14.29× — at 1¢ *and* at 99¢, both at C=1.** An earlier
draft of this sentence said "up to ~7.1× at cheap tails", which is the value at
2¢ and is not the maximum; the argmax over the same grid is:

    MAX direct-member over-charge ratio over p=1..99 x C=1..2500: 14.2857x at p=1c C=1
     p   raw($)      direct_aligned($)  repo($)   ratio
      1  0.000693    0.0007             0.01      14.2857x
      2  0.001372    0.0014             0.01      7.1429x
     99  0.000693    0.0007             0.01      14.2857x
    MAX residual: $0.0099, attained at 2258 of the 247500 grid cells
                  (every cell with 7*C*p*(100-p) mod 10000 in [1,100]),
                  e.g. (1c, C=29) and (99c, C=29); 118 of those cells are
                  orderable under max_leg_cents=2500, and (99c, C=2482) --
                  a $2457.18 leg -- is NOT one of them

The ratio argmax is exactly two cells, `(1¢, C=1)` and `(99¢, C=1)`; the
residual maximum is a **set**, not a point, so it is stated above as a value
plus its condition rather than as a location. An earlier draft named
`(99¢, C=2482)` as if it were the argmax: that cell does attain `$0.0099`, but
it is one of 2258 that do, its symmetric partner `(1¢, C=2482)` was dropped by
the same omission this fold corrects for the ratio, and at 99¢ it is an order
the `$25/leg` cap forbids — the grid runs to `C=2500` because that cap permits
2500 contracts **at 1¢**, not at any price.

"At cheap tails" was also wrong on its face: `p·(100−p)` is symmetric, so the
**expensive** tail is taxed identically in ratio terms — 99¢ is as bad as 1¢.
That symmetry is in the over-charge *ratio* only; fee as a share of stake is
`0.0007·(100−p)`, which is steeply asymmetric and still heaviest at the cheap
tail. The domain is part of the claim:
maker/rebate legs, sell-side alignment, off-grid prices and multi-fill orders
were not checked. Which tier we are is unrecorded. Fixing the function is
therefore conditional on an answer we do not have — and under the non-direct
answer "fixing" it would *introduce*
the error rather than remove it. Either way it is a materially wider change than
the RV gate and is not attempted here. Its blast radius is the same under either
tier — and as of 2026-09-11 this table is no longer a pure *caller* list: the
last row is a fee path that never calls the function, which is why a
caller-inventory had missed it:

| Consumer | Site | Why it matters |
|---|---|---|
| Net-PnL accounting in the measurement SoT | `alpha_event_ledger.py:1039` (`_derive_cost_cents`) | Net PnL is under-reported for small orders — the ADR-021 measurement spine |
| Execution cost model | `trade_executor.py:233` — and it passes `n=1`, the *same* defect as the RV gate | Every cost estimate on the Kalshi path |
| RV soak booking | `run_crypto_rv_soak.py:323` | The instrument this spec's §10 fix serves |
| **Six private re-implementations** | `paper_economics_live.py:44`, `paper_mm_kalshi.py:42`, `paper_vrp.py:54`, `paper_edge_harvester.py:45`, `crypto_edge_scan.py:27`, `economics_edge_scan.py` | Each a separate `def kalshi_fee_cents(price_cents: float)` with a **different signature** — no contract count at all. A money function duplicated six ways. (`economics_edge_scan.py` was missing from this list until 2026-09-11, so the row said "Six" over five paths; `rg -c "def kalshi_fee_cents" -g '*.py'` returns six under `scripts/`.) |
| **A flat-constant fee path — not a caller, which is why a grep missed it** | `execution/maker_taker.py:6,43,49` | *"Kalshi fees are flat 1 cent/side (no maker/taker differential)"*, `fee_cents: float = 1.0`, used in both `taker_ev` and `maker_ev`. It never calls `kalshi_fee_cents`, so a caller-inventory does not reach it. At 50¢ the raw schedule is 1.75¢/contract (2¢ at one lot after the `ceil`) against this 1¢, and the constant does not vary with price or size — the one-lot whole-cent assumption §10 exists to correct, frozen as a default. Added 2026-09-11. |

Two reasons to keep it separate rather than fold it in:

1. **It needs the membership-tier answer first.** For a non-direct member the
   current behaviour is exact at integer-cent prices, not approximately correct,
   and there is nothing to fix; for a direct member it over-charges, and the
   over-charge *ratio* is symmetric — 14.29× at 1¢ and at 99¢ alike, both at
   C=1. (This reason read "worst at cheap tails" until 2026-09-11; that is the
   phrase the top of this section retracts, and leaving it here would have made
   the section contradict itself. Only as a share of *stake* does the cheap tail
   dominate.) Changing a money path before that is settled would be guessing —
   and it would be guessing in a direction that is wrong half the time.
2. **It touches net-PnL history.** Any correction changes previously recorded
   costs, which is a measurement-continuity decision (restate? forward-only?),
   not a bug fix — and this repo's own ADR-028 precedent is that silently
   rebasing a metric is the failure mode, not the remedy.

Recommended as its own spec, gated on the membership-tier answer.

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
* **Label — hysteresis band.** An input inside the ±5% band around a cut yields
  NULL, not a bucket. Adjacent-day flicker across a cut must not produce two
  different labels.
* **Label — not applicable.** NHL/MLB/NFL/weather verdicts store NULL with reason
  `regime_not_applicable`; no financial label is fabricated for them.
* **Ledger — append-only.** UPDATE and DELETE both raise.
* **Ledger — idempotent.** The same `idempotency_key` written twice yields one
  row. Simulates the crash-after-INSERT-before-round-commit retry.
* **Ledger — `decided_at` is not writer-supplied.** An attempt to pass it is
  ignored or rejected (§4.2.1 attack C).
* **Ledger — identity is the fingerprint, not the name.** The same hypothesis
  definition submitted under two different `subject_id`s produces the same
  `subject_fingerprint` and the reader treats them as one subject (§4.2.1
  attack A). This is the test that decides whether the archive accumulates
  knowledge or merely rows.
* **Ledger — NULL is never a default.** A write with unavailable macro data
  stores NULL, and the read path reports the count it dropped rather than
  silently filtering.
* **Containment — DB permissions (the real boundary).** The gate role's `SELECT`
  on `research_verdicts` raises a permission error. This is an integration test
  against a real database, not a mock.
* **Containment — import graph (tripwire only).** No module reachable from the
  promotion gates or the DSR path imports the reader. Labelled in the test's own
  docstring as a tripwire, not a boundary, so a future reader does not
  over-trust it.
* **Containment — string grep.** Gate-path files do not reference the table name
  as a raw SQL string.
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
| The store becomes a gate input by drift | DB role isolation + negative integration test; import test and string grep as tripwires (§6.1) |
| **The store changes the tested population via the synthesizer** | **Not contained — accepted and stated (§6.1.1).** Global `n_trials` stays the honest denominator precisely because of this; proposals carry `proposal_origin` + `source_verdict_ids` and still pre-register |
| Regime label silently defaults, repeating the `regime_id=1` failure | Fail-closed to NULL + paired CHECK + mutation-verified test |
| **A failed idea returns under a new name and its history detaches** | **`subject_fingerprint` content hash; the reader keys on it, not on `subject_id` (§4.2.1 A)** |
| Cut-point flicker puts one idea in two cells | ±5% hysteresis band resolves to NULL (§4.2.1 B) |
| Choosing when to declare a trial terminal selects its regime cell | `decided_at` is DB-supplied; `regime_asof` derived, not passed (§4.2.1 C) |
| Crash-retry double-counts a verdict | `idempotency_key` UNIQUE |
| Writers slow or break a research cycle | All writes fail-soft |
| Fail-soft writes drop silently and the archive is quietly incomplete | Dropped-write counter + an alert; an archive nobody notices is broken is worse than none |
| Venue fees per *fill* rather than per *order*, breaking §10 step 2 | Flagged as an **unverified assumption**; citation + partial-fill invariant test required before merge |
| The corpus is too small to be useful for months | Phase 3 backfills the markdown corpus; useful as an operator surface first |
| gmk macro data goes stale, silently NULLing every label | Explicit staleness tolerance; read path reports drop counts |
| Dead `regime_id` columns confuse a future reader into using the fiction | Deprecation note on `alpha_event_ledger.regime_id` and `model_performance_series.regime_id` (not removal — that is its own migration) |
