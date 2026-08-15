# Run-3 replay-for-persistence protocol (filed 2026-08-15, before any attempt-3 artifact was read)

**The gap, stated plainly.** While attempt 3 (launched 2026-08-14 17:30:34,
in flight and untouched as of this filing) was still running, a harvest
review found that the binding pooled verdict cannot be fully read from what
the shard driver persists: `WorldSuiteResult.slope_deltas` — the input to
the sweep's §4 slope-CI criterion at the pooled design n — exists only in
shard process memory. The decision-level and mirror counters are durable
(each shard's `CANARY-NULL SHARD` stdout summary line), and the prevalence,
exposure, seed-provenance, and crit-derivation inputs are all on the
persisted `NullCalibrationArtifact`. Only the per-replicate slope series is
lost at process exit. Separately, the §9 exposure band's **98% cap** was
frozen in the sweep but implemented nowhere; the floor half lives in
`exposure_floor_failure`.

**Why this is the crash-recovery lane and not a void.** The sweep's §9
pre-registered the property this protocol relies on: shard replicates are
deterministic in `(base_seed, world, rep_index)` against a fixed geometry
file — "a crashed shard RERUNS bit-identically, so a crash costs
wall-clock, never validity, and never forces a void." A replay to
re-materialize unpersisted fields of the *same* replicates is that lane:
zero new randomness, zero criterion change, zero data-dependent choice (this
protocol is filed before any attempt-3 output exists to condition on).
A5-5.3 is untouched — no failable criterion is re-bound; the repair is
harness persistence.

**Frozen procedure.**

1. Attempt 3 completes untouched. Its 12 `*.artifact.pkl` files and 12
   `shard_*.out` summaries are read-only inputs from that point on.
2. The repaired shard driver (this commit) additionally persists
   `rsi_canary_null_{s}.result.pkl` — the full `WorldSuiteResult`
   (counters + `slope_deltas`, artifact embedded).
3. REPLAY: all 12 shards re-run with identical arguments and identical
   `base_seed`s against **attempt 3's own geometry npz** (no rebuild;
   sha256 must equal the launch-time `geometry.sha256` record), outputs to
   a separate `replay/` directory. Attempt-3 files are never overwritten.
4. IDENTITY CHECK, hard-fail: every replay artifact must equal the
   corresponding attempt-3 artifact **field-for-field, floats exact** (the
   determinism the design claims is bit-level; anything less is a
   DIVERGENCE; comparison is value-exact `!=`, so a NaN field always
   diverges — deliberately, since NaN in these fields is itself a defect). A divergence on any shard voids the replay, indicts the
   determinism premise the crash-rerun lane also relies on, and forces a
   fresh fully-persisting run — that outcome would itself be a material
   finding.
5. On identity: the replay's `slope_deltas` ARE attempt 3's, and the
   binding pooled verdict is computed by `scripts/rsi_pool_verdict.py`:
   `pool_artifacts` provenance (unchanged), then the A5-5.4 acceptance
   bands — including the exposure cap, coded here as the kernel doc froze
   it (a CLOSED band [25%, 98%]: exactly 98.0% is inside, VOID fires
   strictly above), read BEFORE any criterion
   per A5-5.4 — then `WorldSuiteResult.verdict(is_gate_null=True,
   config=…)` on the pooled result (ceiling k=4, mirror ceiling, slope CI,
   prevalence). The stdout counters from attempt 3 are cross-checked
   against the replay's persisted counters as part of the identity
   argument; any mismatch is a divergence under step 4.
6. Sequence after a PASS verdict is unchanged from A5-5.2 §10: crit-1/
   crit-3 derivation on the pooled artifact → canary (operator step) →
   block 1 no earlier than 2026-08-19.

**Operating cost, disclosed:** one additional ~21h × 12-core compute pass;
no calendar cost to the frozen 2026-08-19 look.
