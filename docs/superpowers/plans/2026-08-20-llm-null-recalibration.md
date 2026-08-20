# Plan: LLM-null family recalibration (implements amendment A6)

**Status: A6 SIGNED OFF 2026-08-20 16:51 EDT. Phases C2 + C3 BUILT and
FROZEN same day (sha256s in the amendment's §4 freeze record):
`corpus.py` (schema/loader), `llm_nulls.py` (replicate engine),
`corpus_sufficiency.py`, `derivation.py`, `a6_constants.py`,
`scripts/rsi_derive_criteria_v2.py` — 32 pinned behaviors, TDD. NEXT:
the C1 collector (`scripts/rsi_collect_corpus.py`), which conforms to
the frozen schema and makes the calibration calls.**

Companion to `docs/preregistration/DRAFT-2026-08-20-criteria-lane-amendment-a6.md`.
Everything here is machinery; the amendment owns the constants (§2.8 table).
Design facts verified in source: `feedback_window=24` crosses the 20-slot
block boundary; feedback history and dedup fingerprints persist across
blocks on `PairState`; paired arms share worlds; gate verdicts are
bootstrap-seed-dependent at the `min_lb > 0` boundary (#1782 RC2) — hence
trajectory-atomic collection/resampling and the COLLECTION-vs-REPLICATE
pass-count bases named throughout A6.

## Phase C1 — Calibration corpus collector

**BUILT 2026-08-20 (operator "go on collection", 18:38 EDT):**
`src/sibyl/research/rsi_experiment/collector.py` +
`scripts/rsi_collect_corpus.py`. The driver embeds the §4 FROZEN_HASHES
tripwire (no calibration call unless the checkout matches the freeze
record), holds no criteria logic (the frozen derive script judges every
round boundary via exit codes), and the collector's fidelity oracle is
the frozen pipeline itself (every round re-verified through
assemble_pair + run_block + assert_replay_consistency against the
round's own world).
`Proposal.params` added (generators.py) so the REAL parsed triple rides
into rows — no fabrication path exists. 13 collector tests; 171 package
tests green.

- `CorpusCollector` drives bare single-turn calls through the PROVEN
  instrument (`LlmDensityGenerator` with `bare=True`, fresh-cwd,
  strict-budget, ThrottlePolicy — nothing new on the call path). Each
  round = 16 intact 40-slot (pair × arm) trajectory units per stream
  (640 calls/stream, 1,280/round); worlds drawn fresh per round per
  (pair, block, slot) index, shared across streams at the same index.
  - **F-stream**: empty feedback — the frozen arm's exact condition.
  - **A-null-stream**: yoked-donor scrambled feedback per A6 §2.1 —
    donor = the frozen cyclic-shift derangement σ(i)=i+1 (mod 16) on
    trajectory collection index (feedback sourcing ONLY); verdicts
    shown = pre-drawn within-(pair × block) permutation (fixed points
    allowed) of the donor's REALIZED verdict classes, revealed
    sequentially with slot-aligned history including prior-block donor
    history; payload = bare verdict-class token sequence (matches
    `runner.py::_feed`).
  - **Collection schedule (frozen, matches A6 §2.1 verbatim):** lagged
    alternation F₁, F₂, A₁, F₃, A₂, …, F₁₆, A₁₅, A₁₆ — every A-null
    unit launches only after its donor completed; both streams span the
    whole window; NO two-phase (all-F-then-all-A) schedule.
- Adaptive rounds per A6 §2.1: min 3 before sufficiency evaluation,
  +1 while an extendable check fails, hard cap 6 — driven mechanically
  by the collector as a frozen state machine:
  `collect round → boundary checks in A6 §2.4 order → extend | derive
  | terminal(INVIABLE per §2.5 | UNSTABLE per §2.1)`.
- Persistence = the run-3 discipline verbatim: per-call JSONL rows
  (fsync, torn-tail self-heal, resume-by-key), instrument refusal floors
  (`evaluate_instrument_refusal` reused) over the collection ledger —
  a sick instrument refuses collection rather than minting a corpus.
- Row: stream, round, trajectory unit id (pair × arm), block, slot,
  donor unit id + drawn permutation (A-null), prompt seed, fed-history
  hash + serialized feedback payload hash, proposal outcome
  (params | ABSTAIN | INVALID), **adjudicated slot status (full ITT
  class incl. DUPLICATE), verdict class, fingerprint, gate seed, gate
  verdict** (the donor-material and composition-floor fields A6
  requires — not inferable downstream), envelope metadata (num_turns,
  stop_reason, tokens), timestamps. Corpus snapshot sha256 stamped into
  every downstream artifact.

## Phase C2 — LLM-null replicate engine

New: `src/sibyl/research/rsi_experiment/llm_nulls.py`.

- `CorpusReplayGenerator(corpus, seed)` — an `RsiGenerator` that replays
  intact (round, pair, arm) trajectory UNITS: a pseudo-canary draws 8
  units with replacement uniformly from the pooled corpus; per drawn
  unit, the F-stream trajectory is the frozen arm and the A-null-stream
  trajectory of the SAME unit is the adaptive arm (pair-mates sharing
  worlds — the donor derangement plays NO role in assembly).
  Sub-trajectory splicing is structurally impossible in the API (the
  draw unit IS the trajectory).
- `run_block`/`run_world_suite` unchanged — the generator seam is the
  injection point; fresh gate-bootstrap seeds are coherent because
  A-null feedback is exogenous by construction. DUPLICATE re-computation
  runs as a consistency assertion (intact trajectories must reproduce).
- Exactly R = 1,000 replicates (A6 §2.8 — fixed, not a floor; seeds
  from the frozen master seed), shard driver mirroring
  `rsi_run3_launch.sh`; `NullCalibrationArtifact` + `corpus_sha256`.

## Phase C3 — Sufficiency checks + criteria derivation + certificate

New: `src/sibyl/research/rsi_experiment/corpus_sufficiency.py` +
`scripts/rsi_derive_criteria_v2.py` (single deterministic script
embedding the A6 §2.8 constants table verbatim, output hash-stamped,
published in the run-4 pre-registration).

- Sufficiency in the A6 §2.4 FROZEN ORDER: (a)/(b)/(f) [extendable] →
  §2.5 launch gate (corpus COLLECTION passes ≥ 5; NOT extendable —
  below it: derivation completes for the report, run 4 non-start,
  terminal "endpoint inviable", instrument-lane referral) →
  (c)/(d)/(e)/(g) [extendable]. Checks: volume floors (≥600 gated,
  ≥250/stream, ≥300 unique triples, ≥48 units/stream — zero slack at
  min is intentional); composition split-half ≤3pp over all five ITT
  classes per stream (even/odd unit index), no strictly-monotone
  per-round trend; crit1 LOGO invariance; crit3 LOGO critical-distance
  relative range ≤10% (median denominator); concentration cap (no
  triple >25% of REPLICATE passes); model snapshot constancy; crit2
  critical-value LOGO invariance (§2.4(g)). Sufficiency failures on
  extendable checks extend by one round to the cap (the collector owns
  extension; the derive script refuses AND names the failed check);
  LOGO quantities are PROVISIONAL until all checks pass.
- crit1: 95th pct (order-statistic) of max arm-block REPLICATE passes +
  the uncertainty-aware zero-pass rule publishing BOTH the ≈3/G
  per-proposal rate bound AND the canary-level 1−(1−3/G)^{n_g} flag
  probability (the two are orders of magnitude apart; never conflate).
- crit2: T_mean = |mean(δ)| and T_max = max|δ_i|/s_i (s_min = 0.025),
  plus-one empirical tails, binding statistic = bootstrap-calibrated
  max of the two rank-p's at α_crit2 = 0.05; degeneracy taxonomy
  UNMEASURABLE (observed all-zero or canary collection passes < 5;
  reported, not passed, not failed, never citable) / INERT /
  NULL-UNSTABLE (→ §2.4(g)). Report-only gate-margin trend diagnostic
  computed alongside (zero-gated cells report N/A, excluded, never
  imputed).
- crit3: raw KS distance, empirical critical value from LOGO
  full-geometry pseudo-canaries (N_pc = 400 per held-out round,
  assembled by the C2 draw rule restricted to that round; a
  conservative approximation of run 4's one-vs-corpus ratio; never
  splitting one proposal's events across folds), plus-one p at
  α_crit3 = 0.05; per-arm gated floor n_gate_floor = 30 ⇒ INCONCLUSIVE
  (consumes the attempt unless machinery failure per A6's strict
  three-item enumeration).
- §2.6 certificate: re-run the A5 false-promotion suite under LLM-nulls
  against the FROZEN ceiling — k ≤ 4 over accepted n ∈ [190, 200]
  (never re-derived; anchored to the 5% CP target; band form matters:
  4 at n=195 is INSIDE); A5-INERT (zero promotion events in every
  replicate) ⇒ block 1 closed; hash-pinned certificate sealed before
  any run-4 call.

## Phase C4 — Run-4 canary

- Launch is CONDITIONAL on the A6 §2.5 launch gate (corpus collection
  passes ≥ 5; below it run 4 never launches — pre-registered
  non-start). Existing canary code + instrument; new artifact +
  criteria constants; fresh pre-registration section with its own
  attempt cap and the standing telemetry/abort rules carried forward;
  cites the §2.6 certificate by hash. Block 1 opens strictly per A6
  §2.5.2's consolidated condition.

## Test strategy (TDD throughout)

- Collector: fake-client corpus rows; donor derangement pinned (σ has
  no fixed points over units; the within-cell verdict permutation MAY
  have fixed points — deliberately not asserted otherwise); history
  reveal crosses blocks correctly; the lagged-alternation schedule
  pinned (an A-null unit never precedes its donor; streams interleave);
  refusal-floor integration; resume; row schema carries verdict class /
  fingerprint / gate seed / payload hash.
- ReplayGenerator: determinism in seed; unit draws are pair-mate joint
  (F and A-null of the SAME unit co-sampled; donor pairing never used);
  trajectory integrity (no splice path exists); dedup consistency
  assertion pinned RED-first with a deliberately spliced fixture.
- Sufficiency: RED cases per check (skewed halves, monotone trend,
  LOGO instability, concentration breach, snapshot drift); frozen
  evaluation order pinned (viability gate refuses extension; extendable
  checks extend); the two terminal findings have disjoint triggers.
- Derivation: fixed miniature corpus → pinned constants (must equal the
  §2.8 table verbatim — a script/table mismatch test); failability
  mutation (threshold at ceiling must raise); zero-pass rule publishes
  BOTH bounds; certificate hash round-trip; A5 band test (k=4 at n=195
  passes the ceiling).

## Cost summary

3,840–7,680 LLM calls (≈7.2–14.4 h wall, subscription, resumable), CPU
replicate suite (hours, R = 1,000), implementation ~2-3 sessions with
panel reviews per PR.
