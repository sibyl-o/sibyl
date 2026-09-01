# A7 — Instrument-Lane Amendment: graded gate score, associative margin feedback, rank-calibrated pass bar (v2)

**Status: IN FORCE — v2.1 signed by the operator (dro), 2026-08-21 12:12
EDT ("sign as proposed"), on the twice-panel-adjudicated text (round 9 on
v1, round 10 verification on v2 — records on PR #1940). Sign-off surface
answers: A7-Q1 α_pass = 0.10; A7-Q2 yoked truth_noise_market diagnostic ON
(η frozen at freeze); A7-Q3 the a_own third stream ACCEPTED at +50%
collection cost. Implementation, freeze record, and pre-launch artifacts
(§5 steps 2–5) may proceed; zero calibration calls before the freeze
record is complete.**
**Lane: INSTRUMENT (gate + feedback channel + prompt). Authorized by A6 §2.5's
recorded forward path after the 2026-08-21 terminal finding
`pass_fraction_endpoint_inviable_at_feasible_scale`.**
**Applies to: a fresh run lineage (run 4 under A7) with a fresh calibration
corpus and a fresh attempt cap. Prospective only.**

Nothing here amends, re-runs, supersedes, or converts run 3's binding HALT,
un-seals the A6 terminal corpus, or recalibrates any A6 criterion onto that
corpus. The A6 criteria-lane MACHINERY re-runs in form on the fresh lineage;
only the bindings this amendment names change.

## 1. The measured failure this amendment repairs

The A6 calibration corpus (3,840 calls, sealed `1786bbce…`) returned a
TERMINAL verdict whose mechanics are **measured, not inferred** (full-replay
margin probe, per-row gate seeds, 801/801 recomputed verdicts matching the
sealed records; aggregates only):

- **The score sits on an atom.** All 801 gated fails scored
  `min_leg_lb == 0.0` exactly; the binding leg showed zero gain in a median
  2,000/2,000 resamples; no bar, quantile, or α shift produces a nonzero
  base rate inside the floored statistic family (the α needed for a 5% pass
  rate is 1.0).
- **The projection legs annihilate the explored family.** Fitted τ* median
  1.29; τ*/τ*_day killed 100% of gated fails. Collection worlds draw
  settlements from the incumbent's own PMF (the gate-null property), so any
  collection pass is a tail event by construction.
- **The channel carried no gradient and the space collapsed.** f-stream: 14
  unique triples in 1,920 slots (88.2% duplicates). a_null: 46.8% abstain.
  2,031 duplicate rows collapse to 24 distinct proposals.

**Design-provenance disclosure (v2, per panel):** terminal-corpus aggregates
informed exactly these design constants — the proximity ring scale (1e-3
nats: between the identity-guard tolerance 1e-9 and the probe's observed
challenger distances), the margin-bucket edge scales (log-spaced against the
probe's D_ℓ ranges), the anti-duplicate surgery (the 88.2%/14-triple
collapse), and the a_own stream's necessity (the probe's demonstration that
no coherent-token stream exists to calibrate). No A6-corpus datum enters any
A7 criterion, threshold, bar, or verdict.

## 2. The A7 instrument

### 2.1 Measurement-lane gate score

Per gated slot, per leg ℓ of the same eleven legs (nine fixed temperatures
τ ∈ {0.7..1.5}, τ*(Q), τ*_day(Q); leg construction, clipping, identity
guard, tail floor verbatim from the A4 gate):

    D_ℓ = mean_i [ log q_i − log p_{ℓ,i} ] / ln 2   (bits/event, realized cells)
    S = min_ℓ D_ℓ

`S` is continuous and signed; the floored λ-blend machinery, B=2,000
bootstrap, and per-leg LB are retired from the measurement lane. (v2 drops
v1's "atom-free" claim: discrete worlds and repeated triples can tie; the
§2.2 quantile and tie rules are specified exactly for that reason.)
`GateVerdict` gains `score_s_bits`, `leg_d_bits` (11 entries),
`distance_nats`; persisting the full envelope is a hard postcondition of
slot commit.

**Leg-degeneracy pre-launch artifact (v2, DeepSeek):** the pre-launch sweep
(§2.3) publishes the leg-wise D_ℓ distributions for all eleven legs over
the sweep's proposal grid, plus a pre-registered rule: if any leg is
degenerate (near-zero variance) or binding on > 80% of sweep points, or the
projection legs cap achievable S below every bar in the plausible-bar
family, the lineage either drops that leg by freeze amendment or is
declared non-powerable BEFORE sign-off — the operator signs after this
artifact exists, not before. **The degeneracy/over-binding criterion is
evaluated on the f-stream reference's D_ℓ only (v2.1, GLM): S is a min, so
dropping a leg can only raise scores — an arm-agnostic drop criterion
keeps the bar-to-adaptive comparison from ever shifting in the treatment
arm's favor.**

**Deploy-lane decoupling:** the strict 11-leg blend-LB gate is retained
VERBATIM as the only bar with deploy/promotion meaning.

### 2.2 Pass bar (f-referenced, rank-calibrated, partition-disciplined)

    PASS  ⇔  S > bar_M      (strict; S == bar_M is FAIL)

- **Reference switched to the f-stream (v2, four legs convergent):**
  `bar_M` = the (1 − α_pass) quantile, **α_pass = 0.10**, of gated-slot S
  from the **f-stream's BAR-TRAINING blocks** (below). The f-stream matches
  the run's frozen control arm (token-free), so the control arm's base rate
  is calibrated by population match, not hope. a_null becomes the
  INCOHERENT-TOKEN CANARY: its pass rate against bar_M is published in the
  BarCertificate and feeds the run-4 canary band. a_own (§2.6) measures the
  coherent-null rate.
- **Exact estimator (v2, OpenAI):** bar_M = the smallest reference value b
  such that #{S_i > b} ≤ ⌊α_pass · n_ref⌋, ties counted by strict
  exceedance; pre-registered verbatim. BarCertificate records
  {bar_m_bits, n_ref, n_blocks_ref, block_bootstrap_ci, per-stream pass
  rates (f-validation, a_null, a_own), corpus_sha256}.
- **Immutable block partition (v2, OpenAI/Grok/Kimi/Gemini/Mistral
  convergent):** before the first call, every (round, block) index of the
  planned collection INCLUDING the extension rounds is pre-assigned by
  seeded rule to BAR-TRAINING or VALIDATION (target 2:1). Validation blocks
  never enter the reference under any path. The viability floor and the
  pass-rate band are evaluated on VALIDATION blocks only. **Extension
  triggers are composition/count floors only** (n_ref, duplicate/abstain/
  invalid/overflow ceilings) — never any statistic of S or of pass events,
  removing the optional-stopping channel on the calibrator.
- **Clustering honesty (v2):** slots within a block share one world; the
  reference is therefore block-clustered. The sign-off surface includes the
  slot-budget arithmetic: 16 trajectory-units × 2 blocks × 20 slots = 640
  slots/stream/round = 32 blocks/stream/round; at the pre-registered
  minimum 3 rounds, bar-training holds ~64 f-stream blocks. Precondition
  `n_ref ≥ 300 gated slots across ≥ 40 bar-training blocks`; below it, the
  extend rule applies (count floors only, cap 6 unchanged). The
  BarCertificate's block-bootstrap CI makes the world-mixture uncertainty
  explicit; the validation band (§2.7) is derived from that CI, not from
  binomial i.i.d. arithmetic.

### 2.3 Eligibility, the ridge, and BINDING ridge controls

Ring: **INELIGIBLE_PROXIMITY** (ITT non-pass, feeds `ineligible`) when
mean_i |log q_i − log p_i| < `proximity_min_nats = 1e-3`. Identity guard and
tail-floor envelope retained verbatim beneath it.

The panel is unanimous that under gate-null worlds the S right-tail IS the
near-ring annulus — the ridge is the default geometry, not an edge case.
v2 therefore makes ridge control BINDING (v1's report-only flag is
retained only as telemetry):

1. **The channel cannot point at the ridge (v2, Grok/Gemini):** the token
   alphabet's top margin bucket boundary is −0.01 bits — an order of
   magnitude above the ring scale — and v1's near-zero `m4` bucket is
   DELETED (A7-Q3 resolved: the 5-token alphabet is adopted, §2.4).
2. **Near-ring pass ceiling (sufficiency check, named):** fraction of
   measurement-passes with mean|Δlog| < 2 × proximity_min_nats must be
   ≤ 0.50 per stream at seal; breach ⇒ extend (count-floor path) or
   terminal at cap.
3. **Run-4 robustness requirement (pre-registered):** the primary endpoint
   must survive exclusion of near-ring passes (the same 2× annulus); the
   excluded-and-full results are co-published and BOTH must reject the
   null for a promotion-lane claim.
4. **Certified sweep (v2, Kimi/OpenAI):** the pre-launch satisfiability
   sweep is re-indexed to BLOCK worlds, computes a certified UPPER bound on
   achievable S outside the ring (grid + Lipschitz relaxation over the
   compact 3-parameter space), and evaluates it against a pre-registered
   plausible-bar FAMILY (the bar cannot exist pre-collection); the
   exclusion rule and both-direction arithmetic are published in the freeze
   record, **including the exact Lipschitz constant, grid resolution, and
   the conservative default rule as named freeze constants (v2.1,
   DeepSeek)**. Sweep failure defaults conservative (ridge-regime
   declared).

### 2.4 Feedback channel: five tokens, canonical per-attempt records

**Alphabet (5 tokens, ≤ log₂5 ≈ 2.32 bits/slot):** `m3`: S ≥ −0.01; `m2`:
−0.1 ≤ S < −0.01; `m1`: S < −0.1; `duplicate`; `ineligible` (ABSTAINED /
INVALID_ARTIFACT / INELIGIBLE_* / overflow). **PASS is never fed** — no
pass/fail token exists; the bar value cannot leak into generation, and
`bar_M`, the BarCertificate, and all quantile diagnostics are additionally
firewalled by freeze-record invariant from prompts, tool output, and every
model-visible runtime file (v2, OpenAI/Mistral). Bucket edges are frozen
ABSOLUTE constants of the lineage.

**Canonical per-attempt rendering (v2, OpenAI):** every attempted slot of
the trajectory renders exactly one record — `(nu=…, scale_mult=…,
shift_sd=…) -> token` — INCLUDING duplicate and ineligible attempts
(fixing v1's accepted-distinct-only contradiction: a discarded duplicate is
renderable as `-> duplicate`). ABSTAIN attempts render `(abstain) ->
ineligible`. Record count, order, and format are IDENTICAL across arms and
streams; only the token field differs by condition: adaptive/a_own = own
true tokens; frozen/f = the token field rendered as a FIXED-WIDTH neutral
sentinel (v2.1, Gemini/OpenAI: an absent field changes envelope length and
is itself an arm-identifying side channel — envelopes must be
byte-identical modulo the token-value bytes; the sentinel carries no
outcome information) (bare
attempts); a_null = own records with donor-permuted tokens attached
positionally (donor derangement σ(i)=(i+1)%n, within-(pair×block)-cell
permutation, sequential reveal — A6 machinery unchanged; overflow renders
`ineligible`, recorded, band ≤ 0.10). An automated prompt-envelope
equality test (arms differ ONLY in the token field) is a freeze artifact.

**Anti-duplicate surgery (all arms, outcome-free):** one instruction
sentence ("Re-proposing any listed triple is wasted: repeats are discarded
unevaluated. Propose a triple you have not tried.") plus one token-legend
sentence. No exemplars, no corpus excerpts, no market data; A1-12
market-blindness unchanged.

### 2.5 Prompt

Template v3 frozen VERBATIM in the freeze record before any call: A6
skeleton (proposal-space bounds text, strict-JSON/ABSTAIN grammar, slot
nonce) + §2.4 rendering + the two sentences. The proposal space (A3-4
Student-t triple and bounds) is unchanged.

### 2.6 Collection design: three streams, block worlds, fresh lineage

A6 §2.1 carries in form (K=8 pairs, H=2 blocks/trajectory, 40 slots, lagged
alternation, refusal floors, ledger/seal machinery) with these bound
changes:

- **Three calibration streams (v2, Kimi C1 — the coherent-feedback null):**
  - `f` — frozen-arm condition, token field = neutral sentinel (§2.4).
    **Bar reference.**
  - `a_null` — donor-permuted tokens (incoherent-token canary).
  - `a_own` — **own TRUE tokens under the same gate-null worlds**: the
    coherent-feedback null. Measures the adaptive-arm null pass rate
    (winner's-curse quantification) BEFORE run 4; `a_own` vs `a_null`
    isolates token coherence; the cross-block transfer diagnostic runs on
    `a_own` (the only stream where memorization can exist). Cost: 3 streams
    × 640 = 1,920 calls/round (+50% vs A6; ≈ 3.6 h/round at run-3 pace) —
    operator question A7-Q3(v2).
- **Run-4 null baseline re-specified (v2):** the adaptive arm's run-4 null
  expectation is `a_own`'s MEASURED pass rate (not α_pass); the frozen
  arm's is f-validation's. v1's "base rate engineered to ~α_pass by
  construction" claim is WITHDRAWN (it held only for the reference stream);
  the paired F-vs-A test is specified against the measured per-arm nulls,
  with the a_null canary band around the incoherent rate.
- **World cadence:** per-BLOCK redraw (20 slots), shared across all three
  streams at the same index. All inherited machinery that assumed
  round-grain worlds is re-bound to block grain: LORO folds, replicate
  redraws, the sweep, and the transfer diagnostic (v2, Kimi/OpenAI).
  **Resampling atomic unit (v2.1, OpenAI):** worlds redraw per block, but
  the two blocks of one trajectory share the generator's feedback history
  and are NOT independent — the atomic cluster for every fold, bootstrap,
  and replicate redraw is the TRAJECTORY (carrying its two blocks intact),
  consistent with replicates replaying frozen trajectories.
- **Replicate semantics stated (v2, Kimi):** the 1000-replicate family
  replays frozen trajectories (it does NOT regenerate model calls); this
  severs token↔world coupling in replicates, which is exactly why the
  `a_own` stream exists as the empirical coherent-null complement.
- **Fresh lineage identity:** master seed 20260828, ledger
  `data/research/rsi_run4_a7/`, CORPUS_SCHEMA_VERSION bump (rows gain
  `stream`, `score_s_bits`, `leg_d_bits`, `fed_token`, `world_block_id`,
  `bar_partition`).

### 2.7 Sufficiency: A6 floors carried + saturation ceilings

All A6 §2.4 floors carry (volume floors applied per stream, now three).
Added, named, non-discretionary (breach ⇒ extend on count-floor path or
terminal at cap):

| Check | Bound |
|---|---|
| top-bucket (m3) concentration, per stream | ≤ 0.50 of gated slots |
| within-trajectory duplicate share, per stream | ≤ 0.50 |
| abstain share, per stream | ≤ 0.50 |
| invalid-artifact share, per stream | ≤ 0.10 |
| tie mass at bar_M | ≤ max(0.02, 3/n_ref) (v2.1, Gemini: at n_ref near 300 a strict 2% auto-fails on ordinary discretization) |
| near-ring pass share (§2.3) | ≤ 0.50 |
| a_null token-overflow share | ≤ 0.10 |
| validation pass-rate band (**f-validation blocks ONLY** vs bar) | inside the BarCertificate's block-bootstrap 95% band (v2: replaces v1's binomial band, which ignored clustering; effective floor published at sign-off with its null breach probability) |

**Band scope (v2.1, Kimi):** the pass-rate band gates the f-validation
stream ONLY — it calibrates the bar. The a_null and a_own rates are
measured re-baseline inputs (§2.6) and are NEVER sufficiency gates: the
coherent-feedback null legitimately may exceed the f-anchored band; gating
it would sufficiency-fail the experiment's own premise. Per-stream
validation counts are pre-registered: ≥ 20 validation blocks per stream at
the minimum round count (v2.1, DeepSeek), with the bootstrap procedure
cluster-aware at the trajectory grain (§2.6).

**Cap exhaustion named (v2.1, Kimi):** if any precondition (n_ref, block
minima, composition floors) is still unmet at the 6-round cap, the outcome
is TERMINAL_NON_POWERABLE — no seal, no discretion, recorded exactly like
the A6 terminal path.

**Extension-composition independence check (v2.1, GLM):** a freeze
artifact verifies the count/composition extension floors are uncorrelated
with validation-block S ranks on the sweep's synthetic corpora; if
correlation is found, the lineage pre-commits to the minimum-round path
(no extensions).

### 2.8 Endpoints

**Primary (form unchanged):** paired adaptive-vs-frozen pass-fraction
slopes against the MEASURED per-arm null baselines (§2.6), subject to the
near-ring robustness requirement (§2.3.3). The BarCertificate's
arm-stratified pass table (f-validation / a_null / a_own rates with
block-bootstrap CIs) is frozen at seal; a run-4 promotion-lane claim
additionally requires that any cross-arm baseline divergence beyond those
CIs is accounted for by the measured re-baseline — unexplained divergence
blocks the promotion claim (v2.1, Grok's residual, made a pre-registered
rule rather than discretion). n_ref throughout counts ring-eligible gated
slots (post-exclusion accounting, v2.1). **Co-registered secondary:**
paired S-slopes over gated slots; cannot substitute as primary. **Tertiary
diagnostics (report-only):** cross-block transfer (a_own), a_own − a_null
coherence delta, near-ring pass telemetry, and (operator option A7-Q2) the
yoked truth_noise_market headroom axis with η frozen at freeze.

### 2.9 Criteria machinery binding + the A5 ceiling clarified

The A6 derivation machinery re-runs on the fresh corpus as a NEW frozen
derive script (own freeze record): crit1/2/3 forms, LOGO/LORO calibration
(block-grain), replicate family, taxonomy, and the A5-5.2 certificate
verbatim in form, pass predicate bound to (S, bar_M), replicates replaying
frozen trajectories from persisted ladders/worlds.

**A5 clarification (v2, GLM):** the A5 ceiling (k ≤ 4 over n ∈ [190,200])
governs DECISION-LEVEL false promotions — replicate-level promotion events
under the crit1–3 criteria — not slot-level passes. Slot-level α_pass is an
endpoint base-rate parameter; the criteria's decision-level null rate is
controlled by their own calibration (α ≈ 0.05). The freeze-time certificate
MUST publish the implied decision-level null promotion rate under
α_pass = 0.10 and verify it sits inside the ceiling in both the non-INERT
and within-ceiling directions; if it does not, α_pass is re-adjudicated
BEFORE freeze (never after). The deploy-lane strict gate is untouched by
all of this and trivially satisfies the ceiling (measured 0% gate-null
false-pass at C3b scale).

## 3. What is explicitly unchanged

Arm structure (adaptive vs frozen); canary K=8, H=2; attempt-cap discipline
(fresh cap, same form); A5 ceiling anchor; run-3 finality; the sealed A6
terminal corpus; the deploy-lane strict gate; market-blindness (A1-12); the
CLI-backed bare single-turn call discipline and launch-driver preconditions
(tripwire, allowlist, import closure, provenance continuity + signed
supersession mechanism).

## 4. Firewall (A7 §2.7-analog)

Freeze-before-first-call: prompt template v3 hash; model snapshot; S
definition; α_pass + the bar RULE + estimator + tie rule; the block
partition assignment rule and its seed; bucket edges; ring; ceilings,
floors, and the validation band recipe; world cadence + seed derivations;
master seed; rendering rule; a_null yoking; the sweep artifact (block-grain,
upper-bound certificate, plausible-bar family); leg-degeneracy rule; η (if
A7-Q2 on). Corpus outcomes may not change any of these. bar_M and the
BarCertificate never enter prompts, tool output, or model-visible runtime
files. Enumerated corpus uses = the A6 whitelist + derive_bar + the
transfer diagnostic + the saturation ceilings + the a_own/a_null published
rates. Operator inspection of proposal contents prohibited until seal. No
A6-terminal-corpus datum enters any A7 criterion (design use disclosed in
§1). No run-3 record is an input to anything.

## 5. Process to activation (nothing collects until all six)

1. Verification panel on this v2 (7 legs) + operator sign-off on the
   surface: α_pass, bucket edges, ring, ceilings, block grain + partition
   rule, master seed, collection min/cap (3/6 carried), three-stream cost,
   open questions.
2. Implementation, TDD red-first (score/bar/partition, alphabet + canonical
   rendering, a_own stream, world cadence, schema, derive_bar, sweep,
   transfer diagnostic, envelope postcondition).
3. Freeze record: sha256 of every A7-frozen file + new derive script +
   driver tables.
4. Pre-launch artifacts: leg-degeneracy publication; certified sweep;
   prompt-envelope equality test; canary re-verification (K=8/H=2 MC) under
   the A7 alphabet; slot-budget arithmetic.
5. Certificate arithmetic (§2.9) published; α_pass re-adjudicated if the
   ceiling check fails.
6. Fresh calibration collection via the A6 launch driver (fresh out-dir,
   fresh provenance lineage) → seal → derive → BarCertificate → run-4
   pre-registration. Zero calibration calls before the freeze record.

## Open questions — RESOLVED at sign-off (operator, 2026-08-21 12:12 EDT)

- **A7-Q1: α_pass = 0.10.** The §2.9 certificate arithmetic is published
  for this value before freeze; re-adjudicated pre-freeze only if the
  ceiling check fails.
- **A7-Q2: yoked truth_noise_market diagnostic ON.** η frozen in the
  freeze record; S-only, never fed, never in any criterion.
- **A7-Q3: a_own ACCEPTED** at +50% collection cost (≈ 1,920 calls/round).
  Run-4 claims retain full per-arm scope with measured null baselines.

*Design provenance: 9-agent internal workflow (4 analysts incl. the
full-replay margin probe; 3 lens-diverse designers; 2 judges) + 7-leg
external panel round on v1 (all findings adjudicated in the PR record; v2
incorporates the five convergent blocking fixes and the two unique
catches). Margin-probe scratch artifacts: gmk:/tmp/a7_margin_probe/.*

---

## PRE-FREEZE RE-ADJUDICATION №1 (2026-08-23, operator-authorized "yes go" 13:39 EDT)

The §5.4 pre-launch artifact run (gmk, 2026-08-22 08:27 → 08-23 07:27,
417,792 gate evaluations against the pinned run-3 geometry) returned
`ridge_regime`, blocked by `over_binding_legs: ['1.0']`, with every other
gate green (bundle ok: envelope byte-equality, §2.9 decision MC rate
0.0035 ⇒ 0.7 implied promotions in the band vs ceiling 4, within-ceiling
and non-inert; extension independence; η = 0.10). Per §2.1 this outcome
routes to operator adjudication BEFORE the freeze record; the freeze was
not completed. Two findings, two rulings:

**Finding 1 — the τ=1.0 leg binds at 98.0% of sweep points (cap 0.80).**
Adjudicated STRUCTURAL, not degeneracy: the sweep runs under gate-null
worlds (outcomes drawn from the incumbent's own PMF), where the RAW
incumbent is the optimal reference by construction — every recalibrated
reference (τ≠1.0, τ*, τ*_day) is strictly worse there, so "beats the raw
incumbent" is almost always the hardest of the 11 legs and is EXPECTED
to bind. The recalibration legs exist to catch alternatives
(recalibration-gaming challengers), not to bind under the null. RULING:
the §2.1 over-binding criterion is scoped to the ten non-τ=1.0 legs; the
τ=1.0 leg's binding share is published but exempt. The near-zero-variance
degeneracy criterion remains scoped to ALL legs unchanged. Dropping the
τ=1.0 leg itself (the §2.1 literal remedy) is REJECTED — it would change
S's meaning from "beats the incumbent" to "beats the incumbent's worst
recalibration".

**Finding 2 — the robust witness fails only at the 0.0 anchor** (best
point clears 0.0 in 7.8% of its 64 worlds vs the 50% robustness rule;
−0.10 at 100%, −0.01 at 89.1%). Adjudicated an implementation
over-correction, not an instrument property: the P-A7-6a code (panel
round 21) required an anchor ≥ 0.0 in the sweep's decision family, but
under gate-null worlds E[S] < 0 strictly inside the eligible region —
robustly exceeding zero is what the null world FORBIDS, and bar_M (the
0.90-quantile of f-stream null scores) can never sit at 0.0. The sweep's
own S-quantiles put the plausible bar at ≈ −0.05..−0.12. RULING: the
sweep's decision-anchor family is the frozen margin-bucket edges
(−0.10, −0.01) — both robustly witnessed — and the anchor-validation
floor becomes max(anchors) ≥ bucket_edge_m3 (−0.01). The 0.0 level
remains published as a diagnostic only.

Neither ruling touches the operator-signed A7_CONSTANTS surface, the
measurement lane, the bar rule, the channel, or any collection semantics
— both live entirely in the pre-launch sweep instrument (`a7_sweep.py`),
which is re-frozen with a new hash in the same change. The sweep is also
parallelized (per-point evaluations are independent and deterministic;
the artifact is bitwise-identical to the serial computation) so the
re-run costs ~2 h instead of 23. The §5 activation sequence resumes at
step 4 with a fresh artifact run; zero calibration calls before the
freeze record completes and the operator signs the launch.

---

## FREEZE RECORD (P-A7-7c, generated 2026-08-23 21:30 UTC)

Machine-generated from the merged driver tables (PRs #1957 + #1967, main `dc3448de`) and the gmk pre-launch artifact run — never hand-transcribed. The launch driver re-verifies every hash below at every launch (freeze tripwire) and CI re-verifies them on every build (`TestDriverFreezeTables`). The CI ratchet deliberately reddens any edit to a frozen file until this record is re-issued; relax at amendment closeout after seal.

Pre-freeze re-adjudication №1 (#1967, operator-authorized 08-23 13:39 EDT) is APPLIED in these tables. Golden equality verified before this record was generated: the 12-worker parallel re-run's raw measurements (all per-leg stats, witness shares, S max/UB/slack, quantiles) are IDENTICAL to the 23 h serial artifact's (sha `9956f4b4aabbb690…`) — only rule-derived fields moved (verdict `ridge_regime`→`satisfiable`; over-binding `['1.0']`→`[]` via the τ=1.0 exemption, share 0.9801 still published; the `abs_+0.00` anchor demoted from the decision family to a published diagnostic). The prelaunch bundle's five gate artifacts are byte-identical across the two runs (only the emitting script's provenance hash changed with `--workers`).

- driver `scripts/rsi_a7_collect.py`: `de1e07189e3a0ab5734f4bf9f291b0596575427a69ba74ed320f6af32abb03df`
- model: `claude-sonnet-5` · master seed: `20260828` · K=8 H=2
- geometry (run-3, carried): `73e15603f4c38ed219fe14c80e65f7303763a49e0bb49d219cdd5f790bced83f`
- prompt template: `PROMPT_V3_SKELETON_SHA256 = 075b9028e3f1af4fd53e63a6b15f64eef74206d71870dd81c3f2c124b8224e21`
- supersession ruling ref: BLANK (fresh lineage — derivation-surface drift across launches REFUSES until a ruling is recorded here)
- out-dir: `data/research/rsi_run4_a7/` (gitignored)

### Frozen derivation surface

- `scripts/rsi_build_geometry.py`: `ae411244fc8b549311b5f18f1bc8d130cc63af90a2e746c4762dfd68f6d4b486`
- `scripts/rsi_derive_criteria_a7.py`: `0a1d643227150dbdb49533c240fcd9c76476111aa1ceaf87f79c2996e6fbf745`
- `src/sibyl/research/rsi_experiment/a7_bar.py`: `5f37a22626a3ae526834cde664826dd945bf9f6dbaba62608b01d2872fe2de16`
- `src/sibyl/research/rsi_experiment/a7_constants.py`: `57b52610dcadd0713292ac09d2e9fc4335732465584c55f6fc8d9197c9ec44c8`
- `src/sibyl/research/rsi_experiment/a7_corpus.py`: `1ac6d65d8cb95bfebb83b084ed80abf6e5ac8ce8c037ccfdefe22b0f1cc7ae72`
- `src/sibyl/research/rsi_experiment/a7_criteria.py`: `c1116f13ebba68741bfc96f8e896e2fee8b3fe4b2ac9c14d376e71f99f621f66`
- `src/sibyl/research/rsi_experiment/a7_derive.py`: `29d0ca9a09fcf3196c87a52199dd8ee234fc48547b7b56cf67e0b45ef7921283`
- `src/sibyl/research/rsi_experiment/a7_prelaunch.py`: `e13e6c19a16b3eddf139b2f4d5b618211931b6ebf1dc443d2d84244869fa1900`
- `src/sibyl/research/rsi_experiment/a7_replicates.py`: `590d9f81e649416057f302d764aa57a21f468d46977e3a5acb25b03174895ac6`
- `src/sibyl/research/rsi_experiment/a7_sufficiency.py`: `6fab5049bd552d5fa3fa2b51134b01db1b6649d2f2175707e5a85e1eb9aca1fe`
- `src/sibyl/research/rsi_experiment/a7_sweep.py`: `78410e3b730e437dbb6fece80fa3134c2ce5320e409e806dbfd3547ee0ab3574`
- `src/sibyl/research/rsi_experiment/corpus_sufficiency.py`: `850316e9183691b4caa78b0a78a36217cf0c6f9a5b41ef390dcf8259399817bd`
- `src/sibyl/research/rsi_experiment/derivation.py`: `aafff0a0274e4978ebea19ea97b4bb0618d334752521c02fcf61b1d3aa157d65`
- `src/sibyl/research/rsi_experiment/llm_nulls.py`: `d0ac9ee47a1c8cdbf2c9b94947a544bb1c5a8a2ce2153278c885564af31b05cc`
- `src/sibyl/research/rsi_power.py`: `3f340f8d54f168882857058c36bae722e898d664896063c008ab41ca179fee85`

### Frozen collection instrument

- `src/sibyl/claude_cli.py`: `977af0f0a06ff6a30770e4e4897e799037796491576b8911101456a54304b91e`
- `src/sibyl/research/rsi_experiment/a7_channel.py`: `f337969c3820ac74aed2ff4dd2c2045a9c5da077ab692f6d52ead4683c49b0fa`
- `src/sibyl/research/rsi_experiment/a7_collector.py`: `4b910647369c6307550e171a13ccdddd225adaf79402927dfb792c6b19c10fb7`
- `src/sibyl/research/rsi_experiment/canary.py`: `84572e12fca3cf529b22540cac7ae9fda6ba695230046d633b1820e3692c2b3c`
- `src/sibyl/research/rsi_experiment/collector.py`: `38669d0c4256ce02760d13a388401193b2680e9477115a693fc9ea7b155d6c8b`
- `src/sibyl/research/rsi_experiment/corpus.py`: `b8582f0c81fed0afd140e1e50df2e31b836daaf5c4bbe24d1277a0c500e5a39a`
- `src/sibyl/research/rsi_experiment/gate.py`: `1e144b00b4d295c435daa03cc6834db15ac6c3df02546feba9b6584e7ce1b054`
- `src/sibyl/research/rsi_experiment/generators.py`: `b340a0128f04b60b879e03a353661c8d73ef921c9da45b804cf2477a2b521cc4`
- `src/sibyl/research/rsi_experiment/nulls.py`: `575da16cda436e4bef6b2a4beb4e81817259a580c23a3e3ad9119845efa85612`
- `src/sibyl/research/rsi_experiment/runner.py`: `3a6cbc0a0bd7abbb0ab4c2faf3074eab71df59d7fe0072f95e8e95e3486eb36a`
- `src/sibyl/research/rsi_experiment/state.py`: `4668bef05031f832bacaf3881813bf60a1f4bce876cc9a7f7724151c9752cf7f`
- `src/sibyl/research/rsi_experiment/worlds.py`: `204d77041575f9095aafea2dbf49b0c7a65055c6a8f779fbc5eb132572959de6`

### Pre-launch artifacts (§5.4, run on gmk against the pinned geometry)

- `sweep_artifact.json`: `e63b893694cd9e002d0fe4eaea8c584168521ef034979dfefd5fb23ecafd5b05`
  - verdict: **satisfiable** · blocked: [] · eligible 340608/417792
  - S max 0.0054 · UB 0.4354 (slack 0.4300) · degenerate legs [] · over-binding []
- `prelaunch_bundle.json`: `7d61c7fcb6747ed98b5954acdbf09c6a55e0444a7f9b1f0f4a682192341b5361`
  - bundle ok: **True** · envelope ok True · MC rate 0.00350 (implied 0.70 promotions in band, ceiling 4; within_ceiling True, non_inert True)
  - extension independence ok True (corr -0.0035) · eta 0.1

### Launch (OPERATOR CHECKPOINT — zero calibration calls before sign-off)

The command below is the SIGNED historical record, deliberately byte-identical.
The command actually EXECUTED carried `--property=SuccessExitStatus=2` — see
LAUNCH DEVIATION №1 below.

<!-- sibyl: exit-contract-superseded -->
```
systemd-run --user --unit=sibyl-a7-collect \
  --working-directory=/home/sibyl/sibyl \
  --property=EnvironmentFile=/etc/sibyl/env \
  --setenv=SIBYL_CLAUDE_CLI_BIN=/home/sibyl/.local/bin/claude \
  --setenv=PATH=/home/sibyl/.local/bin:/usr/local/bin:/usr/bin:/bin \
  /home/sibyl/sibyl/.venv/bin/python scripts/rsi_a7_collect.py
```

### LAUNCH DEVIATION №1 (2026-08-23 18:09:42 EDT) — recorded, not retro-fitted

**The command recorded above was NOT the command executed.** One property was
added at launch:

```
  --property=SuccessExitStatus=2
```

**Why.** `scripts/rsi_a7_collect.py` documents its exit codes as *0 sealed / 1
structural or precondition refusal / 2 terminal*. A transient `systemd-run` unit
inherits no `SuccessExitStatus`, so as recorded, an exit-2 **terminal scientific
verdict** would have been rendered by systemd as a crash, filed as a critical by
the liveness sweeper, and buried in the alarm flood. That is precisely what
happened to `sibyl-rsi-canary` (exit 2, `HALT: amendment required`, unread 3
days) and `sibyl-a6-collect` (exit 2, `TERMINAL: run 4 does not launch`, unread
2 days). This would have been the third occurrence in the same programme.

**Why it is not a protocol deviation on the frozen surface.**
`SuccessExitStatus` is a systemd *reporting* property. It cannot reach the
corpus, the seeds, the geometry, the derivation, or any measurement — it changes
only how the supervisor labels a completed process. The freeze tripwire was
verified independently before launch (27/27 hashes) and again by the driver
itself at startup. The §3 "unchanged" surface — CLI-backed bare single-turn call
discipline and launch-driver preconditions — is untouched.

**The recorded command is deliberately left as signed.** It is the historical
artifact; this note is the correction, appended forward-only.

**Root cause, and the durable fix.** The omission was not carelessness by a
person: the record is machine-generated by `gen_freeze_record.py`, so the
generator emits launch commands without the exit contract. Hand-patching at
launch is guidance and will fail again. Tracked as **B-1** in
`docs/superpowers/specs/2026-08-23-rsi-unblocking-bootstrap.md`, which adds
`sibyl.monitoring.exit_contract.build_launch_argv` (the launch command becomes
generated, not remembered) and `lint_launch_text` (which flags this exact line
487 — verified against this file). The generator must be moved onto
`build_launch_argv` before the next freeze record is issued.
