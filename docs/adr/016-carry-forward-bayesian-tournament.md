# ADR-016: Carry-forward Bayesian tournament posterior

- **Status:** Accepted (2026-06-10) — phased; shipped dark behind `SIBYL_TOURNAMENT_POSTERIOR_GATE` (default off).
- **Context:** ADR-005 (autonomous learning), ADR-011 (registry/PG topology), the 2026-06-10 Bayesian-infra audit.

## Context

The autonomous flywheel (settlement → anomaly → ticket → walk-forward tournament
→ auto-promote-to-shadow) is **split-brain** on carry-forward Bayesian revision.
The per-event subscriber layer (`PerModelTracker` Beta-per-domain,
`BayesianCalibrationTracker` Beta-per-decile, the economics/weather/equities
online regime updates) genuinely carries a posterior forward — `posterior_t`
becomes `prior_{t+1}`. But the **decision layer** — the tournament leaderboard
and the auto-promote gate, the one thing the flywheel exists to drive — is
memoryless: `aggregate_rounds` recomputes a plain sample mean of per-round IC
over a rolling window every round, the leaderboard is rebuilt from scratch, and
`is_auto_promotable` thresholds that point estimate. `n_obs` grows but it is a
frequentist sample count, not a posterior pseudo-count. A challenger leading for
eight rounds has its skill re-estimated from the last 30 days only; earlier
evidence is discarded rather than folded into a prior. A lucky-window
high-variance challenger looks identical to a steady low-variance one with the
same mean.

## Decision

Add a **carry-forward Normal-Inverse-Gamma (NIG) posterior over per-round IC**,
per `(domain, challenger)`, and a **conjunctive posterior confidence floor** on
the auto-promote gate. Shipped dark behind `SIBYL_TOURNAMENT_POSTERIOR_GATE`.

### Why NIG, not Beta-on-hit-rate

The gate keys on IC *magnitude*, IR (`mean_ic/std_ic`), and DSR. Beta-on-hit-rate
models a Bernoulli win/loss and discards both the magnitude and the variance the
gate consumes. NIG over the continuous per-round IC reproduces `mean_ic = μ`,
`std_ic = √(β/α)`, `ic_ir = μ/std_ic` in the same shape `aggregate_rounds`
returns.

### Per-domain transform (all 7 domains)

Equities IC is a continuous Spearman rank IC, modelled directly. The six binary
domains' IC is `1 − Brier`, bounded and skewed in `(0, 1)`, so the Normal
likelihood is applied to `logit(ic)`. The transform is monotone, so the gate's
`P(IC > bar) == P(score > logit(bar))`.

### Decay-then-update

Geometric forgetting `λ = 0.92` per weekly round (half-life ≈ 8.3 rounds ≈ two
months) pulls the posterior toward the cold-start prior before each conjugate
update, so regime drift surfaces and the effective sample size is bounded — the
posterior never becomes infinitely confident (unlike `model_tracker`'s unbounded
Beta). Thin rounds are down-weighted (`w = max(0.25, min(1, n_obs/200))`); the
floor keeps low-settlement domains warming up.

### Reconstruct-on-demand — no new persistence

The posterior is a **pure fold over `TournamentState.rounds`** (the existing
append-only source of truth), reconstructed cold-start-forward each time it is
read, with a seen-set dedup on `round_at` (replay-safe — `tournament_round.py`
reruns CI flakes / reconciles tickets and can re-drive a round). There is **no
new table, no JSON sidecar, no cached posterior state**: a desync is impossible
and there is nothing new to drift on gmk (avoiding the `tournament_state_*.json`
drift class entirely, #856). A weekly tournament has tens of rounds per
challenger, so the fold is microseconds.

### Conjunctive gate (never looser)

The posterior **adds** a confidence floor on top of the existing point check; it
never replaces it:

```
if entry.mean_ic < baseline_ref + delta: reject       # existing point check, UNCHANGED
if posterior warm and P(IC > baseline_ref + delta) < p_eff: reject   # NEW floor
```

Because both checks share the same scalar bar (`baseline_ref + delta`) and the
posterior can only reject, the combined gate is **provably never looser than
today** — a theorem, not a hope. Using the same scalar bar (a one-sample tail
test, not a paired challenger-vs-baseline posterior) deliberately sidesteps two
pitfalls: the paired-independence assumption, and the decayed-vs-undecayed
baseline split (the streak/prune gates read the undecayed baseline; a paired
decayed-vs-decayed test would get *easier* exactly when production drifts down).
A **cold** posterior (`< 2` rounds seen) or any **error** defers to the
already-passed point check, so a posterior fault can never move the gate.

### DSR is kept — NIG does NOT subsume PSR

A correction to the initial synthesis (caught by adversarial review): the NIG
pseudo-count corrects **within-challenger** finite-sample variance; the deflated
Sharpe ratio's `n_trials` corrects **cross-challenger** best-of-N selection bias.
They are orthogonal, **not substitutable**. The DSR floor stays conjunctive and
untouched. To keep the new floor's family-wise false-promote rate flat as the
roster grows, `p_eff` is **Šidák-split** across the active challengers:
`p_eff = 1 − (1 − 0.90)/n_active`, mirroring DSR's best-of-N penalty. Temporal
("peeking" each week) multiplicity remains defended by `STREAK_REQUIRED = 4`.

### ADR-005 asymmetry preserved

The change is confined to `Tournament.is_auto_promotable` and the shadow path.
The autonomous path is hard-capped at `to_status="shadow_production"` (live is
unreachable); the operator `promote_from_shadow` gate keys only on
`PaperSoakProgress` and never reads the tournament. The posterior is never wired
into the soak verdict, so paper→shadow (autonomous) / shadow→live (operator
sign-off) stays structurally intact. The posterior is read **only** inside
`is_auto_promotable`, not `compute_leaderboard`, so `stacker_gate` and
`prune_underperformers` (which construct/consume tournaments directly) stay on
the unchanged frequentist `mean_ic`.

## Consequences

- The promotion decision becomes a sequential Bayesian test: accumulated evidence
  with calibrated uncertainty, not a windowed point estimate. A lucky 1-round IC
  spike produces a wide posterior (`P ≈ 0.5`) and fails the floor.
- Ships **dark**: with the flag off the gate is byte-identical to today; the
  posterior is pure and computed only on demand, so nothing accumulates and there
  is nothing to migrate or back-fill. Cutover is a measured A/B — run with the
  flag off, compare posterior-gate vs point-gate decisions offline on live
  challengers, then flip `SIBYL_TOURNAMENT_POSTERIOR_GATE` on gmk.
- **Deferred:** per-regime posteriors (a `cohort_label` regime stamp would let
  the gate read the current-regime posterior and directly detect "led only in a
  stale regime"). `cohort_label` is not stamped with a regime by any scorer
  today, so until that ships, drift detection is the streak gate + decayed
  magnitude only.

## Files

- `src/sibyl/research/tournament_posteriors.py` — pure NIG core: transforms,
  decay-then-update, round weighting, tail probability, `reconstruct` (fold),
  `posterior_confidence` (the conjunctive decision).
- `src/sibyl/research/tournament.py` — `_posterior_gate_enabled()` flag,
  `AUTO_PROMOTE_P_THRESHOLD`, the conjunctive floor + `_posterior_floor` in
  `is_auto_promotable`, `n_active` threaded from `auto_promote_eligible`.
- Tests: `tests/unit/research/test_tournament_posteriors.py` (NIG math, decay,
  reconstruct, Šidák), `test_tournament_posterior_gate.py` (flag-off
  byte-identical, warm reject/pass, cold/error defer, live-ceiling).
