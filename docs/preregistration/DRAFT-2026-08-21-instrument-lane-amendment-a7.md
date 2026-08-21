# A7 — Instrument-Lane Amendment: graded gate score, associative margin feedback, rank-calibrated pass bar

**Status: DRAFT — pending 7-leg panel adjudication and operator sign-off.**
**Lane: INSTRUMENT (gate + feedback channel + prompt). Authorized by A6 §2.5's
recorded forward path after the 2026-08-21 terminal finding
`pass_fraction_endpoint_inviable_at_feasible_scale`.**
**Applies to: a fresh run lineage (run 4 under A7) with a fresh calibration
corpus and a fresh attempt cap. Prospective only.**

Nothing here amends, re-runs, supersedes, or converts run 3's binding HALT
(its finality clause stands), un-seals the A6 terminal corpus, or recalibrates
any A6 criterion onto that corpus. The A6 criteria-lane MACHINERY (collection
design, sufficiency checks, replicate family, crit1/2/3 forms, seal/freeze
discipline) is re-used verbatim in form on the fresh lineage; only the
bindings this amendment names change.

## 1. The measured failure this amendment repairs

The A6 calibration corpus (3,840 calls, sealed `1786bbce…`) returned a
TERMINAL verdict whose mechanics are now **measured, not inferred** (margin
probe, full replay with per-row gate seeds, 801/801 recomputed verdicts
matching the sealed records; aggregates only — no proposal contents were
inspected):

- **The score sits on an atom.** All 801 gated fails scored
  `min_leg_lb == 0.0` exactly. The leg statistic is floored at 0 by
  construction, and the binding leg showed zero information gain in a median
  2,000/2,000 bootstrap resamples. The single best proposal in the corpus had
  zeros in 84.8% of resamples against a 5% budget. **No bar, quantile, or α
  shift produces a nonzero base rate inside the floored statistic family**
  (the α needed for a 5% pass rate is 1.0).
- **The projection legs annihilate the explored family.** The LLM's
  Student-t triples behave as flattened temperature recalibrations of the
  incumbent (fitted τ* median 1.29); the two outcome-free projection legs
  (τ*, τ*_day) killed 100% of gated fails. The collection world draws
  settlements from the incumbent's own PMF, so under it every distinct
  challenger has non-positive expected gain and a pass is by construction a
  bootstrap tail event.
- **The channel carried no gradient and the space collapsed.** The
  feedback-free f-stream produced 14 unique triples in 1,920 slots (88.2%
  within-trajectory duplicates); the a_null stream, shown permuted
  incoherent class tokens, abstained 46.8%. 2,031 duplicate rows collapse to
  24 distinct proposals.

Terminal-corpus aggregates are used here exactly as A6 §2.5 sanctions ("the
report-only gate-margin diagnostic exists to accumulate exactly the data an
instrument-lane amendment would need") — as design inputs, disclosed in this
section, and never as inputs to any A7 criterion, threshold, or verdict.

## 2. The A7 instrument

### 2.1 Measurement-lane gate score (replaces the blend-LB decision for measurement only)

Per gated slot, per leg ℓ of the SAME eleven legs (nine fixed temperatures
τ ∈ {0.7..1.5}, τ*(Q), τ*_day(Q); leg construction, clipping, identity guard,
tail floor all verbatim from the A4 gate):

    D_ℓ = mean_i [ log q_i − log p_{ℓ,i} ] / ln 2   (bits/event, realized cells)

    S = min_ℓ D_ℓ

`S` is continuous, signed, and atom-free: the floored λ-blend machinery, the
B=2,000 bootstrap, and the per-leg LB are **retired from the measurement
lane**. `GateVerdict` gains `score_s_bits`, `leg_d_bits` (11 entries), and
`distance_nats`; the envelope audit-copy gap the terminal corpus exposed
(envelope None on all 3,840 rows) is closed — persisting the full verdict
envelope becomes a hard postcondition of slot commit.

**Deploy-lane decoupling:** the strict 11-leg blend-LB gate (min per-leg
LB > 0, B=2,000) is retained VERBATIM as the only bar with deploy/promotion
meaning. An A7 measurement pass has no deploy semantics whatsoever.

### 2.2 Pass bar (rank-calibrated, out-of-sample, sealed once)

    PASS  ⇔  S > bar_M      (strict; S == bar_M is FAIL — pre-registered tie rule)

`bar_M` = the empirical (1 − α_pass) quantile, **α_pass = 0.10**, of the
reference set R_ref = all gated-slot S values from the **a_null stream of
calibration rounds 1..R−1** (R = final collected round). The RULE (quantile
level, reference basis, tie convention) freezes before the first calibration
call; the numeric `bar_M` is computed exactly once at corpus seal by a frozen
deterministic `derive_bar(corpus, α) → BarCertificate{bar_m_bits, n_ref,
rounds_used, quantile_ci, corpus_sha256}` and is a constant of the lineage
thereafter. Precondition `n_ref ≥ 300`, else the standing extend-by-one-round
rule applies (pre-seal only; round cap unchanged).

- **No retroactive stamping:** corpus rows keep their gated statuses; PASS is
  a measurement-layer predicate evaluated from persisted S against the sealed
  bar. The §2.5-analog viability floor (≥ 5 collection passes) is evaluated
  **out-of-sample**: passes counted on round R's gated slots against the
  bar derived from rounds 1..R−1.
- **Named consideration (run 4):** the reference population (a_null,
  token-bearing) matches neither run arm exactly; the run-4 canary band is
  the pre-registered catch for null-arm pass-rate drift off α_pass.

### 2.3 Eligibility: proximity ring + retained guards + satisfiability sweep

The signed score is maximized by hugging the incumbent, so eligibility gains
a ring: **INELIGIBLE_PROXIMITY** (ITT non-pass, feeds `ineligible`) when
mean_i |log q_i − log p_i| < `proximity_min_nats = 1e-3` on realized cells.
The identity guard (1e-9 nats / 99%) and tail-floor envelope (0.25× beyond
q=0.005, >1%-of-events breach) are retained verbatim beneath it.

Before any calibration call, a deterministic **bar-vs-ring satisfiability
sweep** (A5-5.2 style) computes the maximum achievable S at ring distance
under each round world and publishes the arithmetic in BOTH directions
(bar above ring-max, ring-max above bar). If `bar_M ≤ S_ring` cannot be
excluded pre-freeze, the lineage carries the pre-registered
**PROXIMITY_RIDGE** regime flag; at run time, >50% of passes within 2× ring
distance raises the same flag in the report.

### 2.4 Feedback channel: six tokens, frozen absolute buckets, associative rendering

**Alphabet (6 tokens; ≤ log₂6 ≈ 2.585 bits/slot, up from A6's 1.585 —
declared, budgeted, and bounded below):** gated slots feed a margin bucket
from FROZEN ABSOLUTE edges on S in bits — `m4`: S ≥ −0.001; `m3`:
−0.01 ≤ S < −0.001; `m2`: −0.1 ≤ S < −0.01; `m1`: S < −0.1. `duplicate` is
unmasked as its own token. ABSTAINED / INVALID_ARTIFACT / INELIGIBLE_* feed
`ineligible`. **PASS is never fed** — no pass/fail token exists in the
alphabet, so the bar value cannot leak into generation and the calibration
corpus (collected before any bar exists) and the run share an identical
channel. Absolute edges (not bar-relative) keep the buckets outcome-coarse
and lineage-constant.

**Associative rendering (the causal channel, declared):** the adaptive
arm's prompt renders its own trajectory's accepted distinct proposals as
explicit pairs, chronological, 6 dp:

    (nu=…, scale_mult=…, shift_sd=…) -> m2

The frozen arm / f-stream renders the SAME list as bare triples with no
tokens (its feedback condition remains "none"). The a_null stream renders
its own triples with **donor-permuted tokens attached positionally** (donor
derangement σ(i)=(i+1)%n, within-(pair×block)-cell permutation, sequential
reveal — all A6 §2.1 machinery unchanged); overflow beyond donor supply
renders `ineligible` and is recorded and band-checked. Rendering one's own
proposals adds zero outcome information; the tokens are the entire outcome
channel and are identically distributed across arms by the yoking.

**Anti-duplicate surgery (both arms, outcome-free):** one instruction
sentence — "Re-proposing any listed triple is wasted: repeats are discarded
unevaluated. Propose a triple you have not tried." — plus one token-legend
sentence defining the six tokens. No exemplars, no corpus excerpts, no
market data; A1-12 market-blindness is unchanged.

### 2.5 Prompt

The full template v3 is frozen VERBATIM in the freeze record (§5) before any
call: A6's skeleton (proposal-space bounds text, strict-JSON/ABSTAIN
grammar, slot nonce) + the §2.4 associative history rendering + the two
sentences above. The proposal space itself — the A3-4 Student-t triple and
its bounds — is **unchanged**: under a relative bar the space needs no
widening to be powerable, and not touching it keeps the diff and its new
degeneracy surface minimal.

### 2.6 Collection design

A6 §2.1 carries verbatim (streams f and a_null, K=8 pairs, H=2 blocks,
lagged alternation, per-round world sharing, refusal floors, ledger and
seal machinery) with two bound changes:

- **World cadence:** the incumbent-generated world is redrawn per BLOCK
  (20 slots), not per round, still shared between streams at the same index.
  A **cross-block transfer diagnostic** (report-only) measures whether
  within-block S-improvement persists across block boundaries — the
  pre-registered memorization-vs-generalization discriminator for the
  richer channel.
- **Fresh lineage identity:** new master seed **20260828**, new ledger
  path (`data/research/rsi_run4_a7/`), CORPUS_SCHEMA_VERSION bump (rows
  gain `score_s_bits`, `leg_d_bits`, `fed_token`, `world_block_id`).

### 2.7 Sufficiency: A6 floors carried + saturation ceilings added

All A6 §2.4 floors carry (volume, composition split-half + no-monotone,
instrument constancy, relative range, concentration, viability-floor form).
The rank bar introduces saturation modes the floors cannot see, so the
following are added as named sufficiency checks (breach ⇒ extend pre-seal or
terminal at cap — never discretion):

| Check | Bound |
|---|---|
| top-bucket (m4) concentration, per stream | ≤ 0.50 of gated slots |
| within-trajectory duplicate share, per stream | ≤ 0.50 |
| abstain share, per stream | ≤ 0.50 |
| invalid-artifact share, per stream | ≤ 0.10 |
| tie mass at bar_M (|S − bar_M| exact ties) | ≤ 0.02 of R_ref |
| round-wise OOS pass-rate band (round R vs bar) | [0.05, 0.20] |
| a_null token-overflow share | ≤ 0.10 of accepted proposals |

### 2.8 Endpoints

- **Primary (form unchanged):** paired F-vs-A pass-fraction slopes, now over
  a base rate engineered to ~α_pass by construction.
- **Co-registered secondary:** trajectory slopes of S over gated slots, same
  paired machinery — pre-registered as SECONDARY; it cannot substitute as
  primary at run time under any outcome.
- **Report-only (operator option A7-Q2):** each gated proposal also scored
  (S only, never fed, never in any criterion) against a yoked
  `truth_noise_market` world with noise η frozen in the freeze record — the
  headroom axis for a future lineage.

### 2.9 Criteria machinery binding

The A6 derivation machinery re-runs on the fresh corpus as a NEW frozen
derive script (own §4-analog freeze record): crit1/2/3 forms, LOGO/LORO
calibration, replicate family, taxonomy, and the A5-5.2 certificate all
verbatim in form, with the pass predicate bound to (S, bar_M) and the
replicate replay reproducing S from persisted ladders/worlds. The A5
decision-level ceiling (k ≤ 4 over n ∈ [190,200]) does **not** re-derive
under the successor null family (its anchor is the pre-registered
Clopper-Pearson target, not any null family). The certificate's
both-directions arithmetic is computed with α_pass jointly against the
non-INERT and within-ceiling directions BEFORE the freeze record is signed.

## 3. What is explicitly unchanged

Arm structure (adaptive vs frozen; collection streams f / a_null and their
A6 semantics — for naming hygiene: **f is the feedback-free frozen-arm
stream**; a_null is the donor-permuted-feedback stream); canary K=8, H=2 and
its binding rules; attempt-cap discipline (fresh cap, same form); A5 ceiling;
run-3 finality; the sealed A6 terminal corpus; the deploy-lane strict gate;
market-blindness (A1-12); the CLI-backed bare single-turn call discipline and
its launch-driver preconditions (tripwire, clean-tree allowlist, import
closure, provenance continuity with the signed supersession mechanism).

## 4. Firewall (A7 §2.7-analog)

Freeze-before-first-call: prompt template v3 hash, model snapshot identity,
S definition, α_pass and the bar RULE, bucket edges, proximity ring, tie
rules, ceilings and floors, world cadence and seed derivations, master seed,
banned-list rendering rule, a_null yoking, the satisfiability-sweep artifact,
and the yoked-world η (if A7-Q2 is on). Corpus outcomes may not change any
of these. Enumerated corpus uses = the A6 whitelist + `derive_bar` +
the transfer diagnostic + the saturation ceilings. Operator inspection of
proposal contents remains prohibited until seal. No A6-terminal-corpus
datum enters any A7 criterion; its aggregates informed the DESIGN only
(disclosed, §1). No run-3 record is an input to anything.

## 5. Process to activation (nothing collects until all five)

1. Panel adjudication of this draft (7 legs) + operator sign-off on the
   surface: α_pass, bucket edges, ring, ceilings, block grain, master seed,
   collection min/cap (3/6 carried), and the A7-Q open questions.
2. Implementation, TDD red-first, of: score/bar/ring (gate + derivation),
   feedback alphabet + associative rendering (generators/runner/collector),
   world cadence, schema bump, `derive_bar`, sweep, transfer diagnostic.
3. §4-analog freeze record: sha256 of every A7-frozen file + the new derive
   script + driver table updates, recorded in this document.
4. Pre-launch artifacts: eligibility/satisfiability sweep published; canary
   re-verification (K=8/H=2 MC) under the A7 alphabet.
5. Fresh calibration collection via the A6 launch driver (fresh out-dir,
   fresh provenance lineage) → seal → derive → certificate → run-4
   pre-registration. Zero calibration calls before the freeze record.

## Open questions for the operator

- **A7-Q1:** α_pass = 0.10 as proposed, or 0.08 (P2's value; lower bar-band
  [0.04, 0.16])? The certificate arithmetic will be published for the chosen
  value before freeze.
- **A7-Q2:** yoked truth_noise_market report-only diagnostic — on or off for
  this lineage?
- **A7-Q3:** the six-token alphabet doubles the per-slot channel to ≤ 2.585
  bits. Accept as specified, or require the coarser 5-token variant (merge
  m1/m2) at ≤ 2.32 bits?

*Design provenance: 9-agent internal workflow (4 read-only analysts incl. a
full-replay margin probe on the sealed terminal corpus; 3 lens-diverse
designers; 2 judges), synthesized per the two judges' convergent graft lists;
7-leg external panel adjudication attached to the PR. The margin probe's
scratch artifacts live at gmk:/tmp/a7_margin_probe/ (read-only inputs; the
sealed corpus directory was never written).*
