# A8 — path forward after the sealed-corpus recompute

**Status:** PLAN. Not a pre-registration, not a signature. Nothing here licenses
a collection run.

**Date:** 2026-08-30

## 0. What changed

The sealed A7 corpus was located at
`data/research/rsi_run4_a7/corpus_sealed.jsonl` on gmk (11,520 rows, 192 worlds,
6 rounds × 1,920 calls). It was previously reported missing; that report was
wrong — a `find ... | head -10` was filled by pytest tmpdir copies, and absence
was concluded from a truncated list.

Integrity is verified: `outcome.json` records
`seal=0b342b411e1e0a8d123e9618c7ef49490eaccc96ef60f947efa4883f99f61152`, the
file's sha256 matches it exactly, and so does the collector's journal line at
the TERMINAL verdict. The frozen geometry
(`73e15603f4c38ed219fe14c80e65f7303763a49e0bb49d219cdd5f790bced83f`) matches its
own recorded `geometry.sha256`.

## 1. The recompute settles the stale constant

Run on gmk at `af01ab6c` with the merged `sharp_bias_interval_per_world`:

```
worst_bound   0.221116      ratio 44.84x
interval      [-0.052846, +0.221116]
worlds        185 included / 7 wholly-unscored / 0 absent
```

This reproduces the pre-registration's corrected banner (0.22112 / 44.8x) to the
last digit. `SHARP_BOUND_MEASURED` was `0.176673` (35.8x) — stale, from a version
that silently dropped the 7 wholly-unscored worlds.

**RESOLVED 2026-08-31 (#2024).** The constant is now `0.221116`, and
`scripts/rsi_a8_recompute.py` exits 0 against the sealed ledger where it
previously exited 1. Two neighbouring figures in the same comment block were
stale on the same basis and are corrected with it: the identified width
(`0.195` → **0.228125**) and the upper endpoint's bootstrap SE (`0.014` →
**0.017966**). `REFERENCE_BIAS_SE = 0.001728` was checked and is NOT stale — it
is the `all_fail` corner imputation's SE, a different quantity, and it
reproduces to 1e-6.

The corrected width is worth stating on its own, because it checks the whole
derivation rather than just bookkeeping: **0.228125 = 0.076042 + 0.152083**, the
missingness of `a_own` plus that of `a_null`, exact to six decimals on the real
corpus. The identity `width = u_own + u_null` had until now been verified only
on synthetic data.

It also exposes an asymmetry the earlier analysis missed: **`a_null` carries
exactly twice `a_own`'s censoring** (584 vs 292 slots), because the 7
wholly-unscored worlds are `a_null` worlds. A common-`u` closed form is still
exact if `u` is the *pooled* rate (876/7680 = 0.1140625, and 2u = 0.228125 on
the nose); it understates by a third only if calibrated on the less-censored
stream alone (2 × 0.076042 = 0.152084). An earlier draft of this line said
"any closed form assuming a common `u` understates this corpus" — that is
false, and panel review caught it.

⚠ **Consequence for `2026-08-27-a7-tail-floor-replay-spike.md`.** That document's
cumulative-effect table is computed on the same dropped-worlds basis — its stage 0
reads `0.0751 / 0.1200`, width `0.19514`, `35.8x`, the stale row. Its downstream
stages (`22.5x` after tail_floor replay, `8.5x` after invalid_artifact replay)
are therefore understated too, and must be recomputed before anyone plans
against them.

## 2. Measured missingness (previously only estimated)

```
gated_scored           10427   90.51%
invalid_artifact         492    4.27%   <- 81.7% of it is a PARSER BUG (#2027)
ineligible_tail_floor    488    4.24%   <- estimand question
duplicate                 62    0.54%
abstained                 27    0.23%   <- model refusal
error                     24    0.21%   <- CLI retries exhausted
TOTAL UNSCORED          1093    9.49%
```

Zero `ineligible_identity`, zero `ineligible_proximity`.

## 3. THE SEALED CORPUS IS BURNED FOR CONFIRMATORY USE

Unanimous across all seven panel legs. A grid of lever projections was computed,
and exactly one cell passes (`A + D + abstention-as-failure`, 0.0x) while every
other fails (2.5x – 44.8x). Having selected that cell by seeing which one passes,
it cannot now be pre-registered and a re-run called confirmatory. A new timestamp
does not restore temporal priority.

**Consequences, binding:**

- This corpus is a **pilot / feasibility study**. Permanently.
- It may not be pooled with any future corpus.
- Every number in this document is exploratory.
- No verdict, gate result, or promotion claim may cite it.

## 4. What is still legitimately registrable

Engineering fixes, sampling design, the budget (unchanged at the registered 1% of
separation = 0.004931), the gate code, and the burned-pilot status of this corpus.

**Not registrable as a primary estimand:** the `tail_floor` population question
or the abstention treatment. Their prices are now known, in both directions.

## 5. The path that remains open

### 5a. Move the contested decisions UPSTREAM, out of the analysis

The strongest move is to stop the censoring happening at all, so these stop being
analysis choices:

- **Fix the parser (#2027).** Worth ~3.3 points of the 9.49%.

  An earlier draft of this section claimed the fix "carries no researcher degree
  of freedom," on the ground that a parser rejecting fenced JSON is simply broken
  with no defensible alternative reading. **That claim is withdrawn.** The
  degree of freedom is not *how* the bug is fixed — that part really is forced.
  It is the **asymmetric decision to audit the pipeline at all**, which was taken
  after seeing the bound fail. Had the bound passed, nobody would have gone
  hunting for 492 discarded artifacts, and the same bug would still be sitting
  there uncounted. Searching for recoverable data only in the direction that
  helps is a researcher degree of freedom no matter how deterministic the repair
  is, and writing the opposite into a pre-registration would license exactly the
  behaviour this document exists to constrain.

  The fix is still right, and the bug is still real and independently verifiable
  from `invalid_text`. What does not follow is that it is *epistemically free*.
  It is therefore listed here as a **collection-protocol change binding a future
  corpus**, on the same footing as every other item in this section — not as a
  repair that licenses re-reading the sealed one.
- **Retry `error` slots.** All 24 are `claude CLI retries exhausted` — pure
  infrastructure. Raise the retry budget.
- **Decide `abstain` in the PROTOCOL, not the analysis.** Either re-prompt until
  a proposal is obtained (removing the category), or declare in advance that a
  refusal is a scored failure. Made upstream, before data, that is a design
  choice; made downstream, on this corpus, it is the single lever that flips the
  verdict.

### 5b. Register a MULTIVERSE, not the winning cell

For anything that cannot move upstream, register the full grid with **no
primary**, and commit to reporting every cell:

- `tail_floor`: (i) in-population hole, (ii) out-of-population — with worlds whose
  contrast stream is thereby emptied leaving **by definition**, and `N_worlds`
  reported as an outcome rather than fixed at 192.
- `abstention`: (i) censored, (ii) scored failure.

Register the **predicted outcome per cell**, including "expected FAIL under the
strict reading." Predictions that can be lost are the only credibility available
after unblinding.

### 5c. Report the interval, not only a binary

The separation is already identified assumption-free; at the pilot's own ~9.5%
missingness it is bounded well away from zero. The 1%-of-separation *bias
certificate* is a far stronger claim than the science needs. Reporting the
identified interval avoids needing a post-hoc budget at all.

## 6. Sequence

1. Fix #2024 (stale constant) and #2027 (parser). Unit-test both.
2. Validate the parser fix **on the pilot**: a deterministic re-parse recovers
   383 in-bounds slots of 492 with no new calls. That validates the fix; it does
   NOT produce a verdict.
3. Decide the upstream protocol questions (5a) and write them down BEFORE any
   collection.
4. Register the multiverse (5b) with per-cell predictions.
5. Collect a fresh corpus.
6. Report every cell of the grid.

## 7. Honest bottom line

A single-path binary PASS on this corpus is **closed**. What is open is a
disclosed, pilot-informed registration binding a fresh corpus — a new experiment,
not a repaired confirmation of A8. The most likely honest outcome remains that
the 1%-of-separation certificate is the wrong claim for this instrument, and the
identified interval is the right one.
