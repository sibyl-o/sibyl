# Plan: LLM-null family recalibration (implements DRAFT amendment A6)

**Status: DRAFT — panel-adjudicated 2026-08-20 (7-leg consult; adjudication
record in the A6 PR); nothing builds before operator sign-off of A6.**

Companion to `docs/preregistration/DRAFT-2026-08-20-criteria-lane-amendment-a6.md`.
Everything here is machinery; the amendment owns the constants. Design facts
verified in source: `feedback_window=24` crosses the 20-slot block boundary;
feedback history and dedup fingerprints persist across blocks on `PairState`;
paired arms share worlds — hence trajectory-atomic collection and resampling.

## Phase C1 — Calibration corpus collector

New: `src/sibyl/research/rsi_experiment/corpus.py` + `scripts/rsi_collect_corpus.py`.

- `CorpusCollector` drives bare single-turn calls through the PROVEN
  instrument (`LlmDensityGenerator` with `bare=True`, fresh-cwd,
  strict-budget, ThrottlePolicy — nothing new on the call path),
  organized as full (pair × arm) trajectories (2 blocks × 20 slots):
  - **F-stream**: empty feedback — the frozen arm's exact condition.
  - **A-null-stream**: yoked-donor scrambled feedback. Each A-null
    trajectory gets one F-stream donor by a frozen derangement; the
    verdicts shown are a pre-drawn within-(pair × block) permutation of
    the donor's REALIZED verdict classes, revealed sequentially with
    slot-aligned history (prior-block donor history included — the
    24-verdict window crosses blocks), byte-identically serialized.
    Two-phase collection per round: F trajectories first (their realized
    verdicts are the donor material), then A-null.
  - Both streams share null-world outcome draws per (pair, block, slot)
    index; collection interleaved across streams on a frozen schedule.
- Rounds of 1,280 calls (640/stream); min 3 rounds before sufficiency
  evaluation, +1 round on failure, hard cap 6 rounds — the A6 §2.1
  adaptive rule, driven mechanically by the collector.
- Persistence = the run-3 discipline verbatim: per-call JSONL rows
  (fsync, torn-tail self-heal, resume-by-key), instrument refusal floors
  (`evaluate_instrument_refusal` reused) over the collection ledger —
  a sick instrument refuses collection rather than minting a corpus.
- Row: stream, round, trajectory id (pair × arm), block, slot, donor id
  + permutation (A-null), prompt seed, fed-history hash, outcome
  (params | ABSTAIN | INVALID), envelope metadata (num_turns,
  stop_reason, tokens), timestamps. Corpus snapshot sha256 stamped into
  every downstream artifact.

## Phase C2 — LLM-null replicate engine

New: `src/sibyl/research/rsi_experiment/llm_nulls.py`.

- `CorpusReplayGenerator(corpus, seed)` — an `RsiGenerator` that replays
  **intact (pair × arm) 40-slot trajectories**, drawn with replacement
  JOINTLY per pair index (F + yoked A-null move together, preserving the
  shared-world pairing). Sub-trajectory splicing is structurally
  impossible in the API (the draw unit IS the trajectory).
- `run_block`/`run_world_suite` unchanged — the generator seam is the
  injection point; fresh gate-bootstrap seeds are coherent because
  A-null feedback is exogenous by construction. DUPLICATE re-computation
  runs as a consistency assertion (intact trajectories must reproduce).
- ≥1,000 replicates (CPU-only), shard driver mirroring
  `rsi_run3_launch.sh`; `NullCalibrationArtifact` + `corpus_sha256`.

## Phase C3 — Sufficiency checks + criteria derivation + certificate

New: `src/sibyl/research/rsi_experiment/corpus_sufficiency.py` +
`scripts/rsi_derive_criteria_v2.py` (single deterministic script, output
hash-stamped, published in the run-4 pre-registration).

- Sufficiency (A6 §2.4, all mechanical): volume floors (≥600 gated,
  ≥250/stream, ≥300 unique triples, ≥48 trajectories/stream);
  composition split-half ≤3pp/class per stream, no monotone round
  trend; crit1 leave-one-round-out invariance; crit3 LOGO
  critical-distance relative range ≤10%; concentration cap (no triple
  >25% of replicate passes); pinned model snapshot constancy. Any
  failure ⇒ REFUSE derivation.
- Viability (A6 §2.5, mechanical): zero-pass corpus ⇒ run 4 does not
  launch (pre-registered non-start, terminal "endpoint inviable"
  finding, instrument-lane referral); block 1 requires ≥5 joint
  (corpus + canary) gate passes.
- crit1: 95th pct of max arm-block passes + the uncertainty-aware
  zero-pass rule (publish the ≈3/G one-sided bound + implied worst-case
  flag probability; failability assert retained).
- crit2: T_mean = |mean(δ)| and T_max = max|δ_i|/s_i (scale floor
  s_min), plus-one empirical tails, binding statistic = bootstrap-
  calibrated max of the two rank-p's; three-status degeneracy taxonomy
  (UNMEASURABLE — observed all-zero or run-4 passes < 5, reported not
  passed not failed, never citable / INERT / NULL-UNSTABLE). Report-only
  continuous gate-margin trend diagnostic computed alongside.
- crit3: raw KS distance, empirical critical value from LOGO
  full-geometry pseudo-canaries (never splitting one proposal's events
  across folds), plus-one p; per-arm gated measurability floor ⇒
  INCONCLUSIVE (consumes the attempt unless logged machinery failure).
- §2.6 certificate: re-run the A5 false-promotion suite under LLM-nulls
  against the FROZEN ≤4/200 ceiling (never re-derived — it anchors to
  the 5% CP target); INERT decision statistic ⇒ block 1 closed;
  hash-pinned certificate sealed before any run-4 call.

## Phase C4 — Run-4 canary

- Launch is CONDITIONAL on the §2.5 viability gate (a zero-pass corpus
  means run 4 never launches — pre-registered non-start). Existing
  canary code + instrument; new artifact + criteria constants; fresh
  pre-registration section with its own attempt cap and the standing
  telemetry/abort rules carried forward; cites the §2.6 certificate by
  hash.

## Test strategy (TDD throughout)

- Collector: fake-client corpus rows; donor derangement + within-cell
  permutation pinned (a donor verdict never lands at its own slot;
  history reveal crosses blocks correctly); two-phase ordering enforced;
  refusal-floor integration; resume; interleave schedule frozen.
- ReplayGenerator: determinism in seed; joint pair draws (F and yoked
  A-null always co-sampled); trajectory integrity (no splice path
  exists); dedup consistency assertion pinned RED-first with a
  deliberately spliced fixture.
- Sufficiency: RED cases per check (skewed halves, monotone trend,
  LOGO instability, concentration breach, snapshot drift).
- Derivation: fixed miniature corpus → pinned constants; failability
  mutation (threshold at ceiling must raise); zero-pass rule publishes
  the bound; certificate hash round-trip.

## Cost summary

3,840–7,680 LLM calls (≈7.2–14.4 h wall, subscription, resumable), CPU
replicate suite (hours, ≥1,000 replicates), implementation ~2-3 sessions
with panel reviews per PR.
