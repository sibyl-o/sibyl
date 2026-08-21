# A7 instrument implementation plan (post-sign-off, pre-freeze)

**Authority:** A7 amendment IN FORCE (operator, 2026-08-21 12:12 EDT;
`docs/preregistration/DRAFT-2026-08-21-instrument-lane-amendment-a7.md`).
Surface: α_pass = 0.10, yoked diagnostic ON, a_own accepted.
**Discipline:** TDD red-first per phase; panel review per PR; ZERO
calibration calls until the §5 freeze record is complete. The A6 §4 hash
tables remain the record of the A6 lineage; A7's freeze record pins the
new hashes at the end of this plan — instrument files may change freely
on main until then.

## Phases (each = one PR, sequential, shared-file edits stay in-session)

1. **P-A7-1 — constants + score.** New `a7_constants.py` (A6 table carried
   + α_pass, bucket edges {−0.01, −0.1}, proximity_min_nats=1e-3, ceilings
   table, block_slots=20, partition ratio 2:1 + seeded assignment rule,
   master seed 20260828, min 40 training / 20 validation blocks per
   stream, tie floor max(0.02, 3/n_ref), fixed-width sentinel literal,
   TERMINAL_NON_POWERABLE). `gate.py`: new `score()` method — per-leg
   D_ℓ (bits/event), S = min, distance_nats, INELIGIBLE_PROXIMITY;
   `evaluate()` (deploy lane) byte-untouched — pinned by a test asserting
   its source segment hash. `ScoreVerdict` dataclass; margin-bucket
   function (S → m1/m2/m3) with edge pins.
2. **P-A7-2 — channel.** `FeedToken` enum (m1,m2,m3,duplicate,ineligible);
   canonical per-attempt record rendering (triple → token incl. duplicate
   + `(abstain) -> ineligible`; fixed-width sentinel for token-free
   conditions); prompt template v3 (frozen verbatim string + hash
   constant); envelope-equality test (arms differ only in token-value
   bytes); generators/runner/collector `_fed_class` → `_fed_token`.
3. **P-A7-3 — streams + worlds.** a_own third stream (own true tokens, no
   donor machinery); per-BLOCK world redraw shared across three streams;
   trajectory-grain resampling pinned (folds/replicates/bootstrap);
   CORPUS_SCHEMA_VERSION bump (stream, score_s_bits, leg_d_bits,
   fed_token, world_block_id, bar_partition); envelope persistence as a
   hard slot-commit postcondition.
4. **P-A7-4 — bar + partition.** `derive_bar(corpus, α) → BarCertificate`
   (exact estimator, strict-exceedance ties, block-bootstrap CI at
   trajectory grain, per-stream pass table); seeded immutable
   (round, block) → {TRAIN, VALIDATION} assignment incl. extension
   rounds; extension-trigger predicate (count/composition floors ONLY —
   test that no S-derived quantity can reach it); OOS viability counting;
   TERMINAL_NON_POWERABLE at cap.
5. **P-A7-5 — sufficiency + derive binding.** A7 saturation ceilings
   (band gates f-validation only); A6 sufficiency carried per-stream ×3;
   new frozen derive script `rsi_derive_criteria_a7.py` (crit forms
   verbatim, pass predicate (S, bar_M), block-grain LORO, trajectory
   clusters, A5 decision-level certificate arithmetic under α_pass).
6. **P-A7-6 — pre-launch artifacts.** Certified sweep (block worlds,
   upper bound w/ named Lipschitz + grid constants, plausible-bar family,
   conservative default); leg-degeneracy artifact (f-stream D_ℓ only,
   drop-or-non-powerable rule); extension-composition independence check;
   canary re-verification (K=8/H=2 MC under the 5-token alphabet); yoked
   truth_noise_market η frozen; prompt-envelope equality artifact.
7. **P-A7-7 — driver + freeze.** New `scripts/rsi_a7_collect.py` (A6
   driver preconditions carried verbatim: tripwire w/ A7 tables, clean
   tree allowlist, import closure, provenance continuity + supersession
   ruling mechanism, O_EXCL lock, outcome.json; out-dir
   `data/research/rsi_run4_a7/`, gitignore entry); §4-analog freeze
   record appended to the A7 doc (sha256 of every frozen file + derive
   script + driver); launch env pattern documented (EnvironmentFile +
   SIBYL_CLAUDE_CLI_BIN + PATH — the 08-20 lesson).

## Gate to collection

Freeze record complete + pre-launch artifacts published + certificate
arithmetic verified (α_pass re-adjudication path if it fails) → operator
notified → launch via systemd-run with the recorded env pattern → fresh
calibration collection (3 streams × 640 = 1,920 calls/round ≈ 3.6 h;
min 3 / cap 6 rounds) → seal → BarCertificate → run-4 pre-registration.

## Standing risks / lessons carried

- Run every new control against its NULL before trusting it (the
  monotone-crash class: test the all-True path, the empty path, the
  reset path).
- The frozen-arm sentinel must be byte-width-stable across all token
  values (envelope equality is a freeze ARTIFACT, not a hope).
- Date-relative tests only (no hardcoded calendar fixtures).
- `gh pr checks --watch` races SHA registration — settle-delay before
  safe-merge.
