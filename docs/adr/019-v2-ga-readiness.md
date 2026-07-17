# ADR-019: v2.0 GA Readiness — the model-trust gate

- **Status:** Proposed (2026-06-15)
- **Context:** post-v1.0.0 (GA-grade operations). Roadmap: `docs/ROADMAP.md`.
- **Pattern:** mirrors ADR-006 (the v1.0 12-criteria scorecard + `just release-check`)
  — an *executable* finish line defined before the work starts, so the major cut is
  an observation, not an argument.
- **Supersedes:** the `docs/RELEASE.md` "major = GA milestone" semantics (spent on v1.0.0).

## Decision

v2.0.0 means **model-trust**: the DL/RL brain is the trusted live *decision-maker*
on the primary surface, while real-capital allocation remains behind ADR-005's
`/promote_from_shadow` operator gate. (Capital-trust is v3.0.0, gated separately on
demonstrated shadow PnL — see `docs/ROADMAP.md` §"The v3 gate".)

A new major is cut only when an operational-trust contract is crossed. v2 crosses
the "we trust the learned models' *decisions*" contract — not the "we trust them
with *money*" contract.

## Exit criteria (the v2 scorecard)

Each criterion must be an executable check (extend `scripts/verify_release_criteria.sh`
with a `--v2` mode). Draft set:

| # | Criterion | How it's executed |
|---|---|---|
| **V1** | Trustworthy evaluation (v1.1) | survivorship treatment explicitly bounded; purge gap ≥ horizon at every effective WF seam; uniqueness weighting live; tournament DSR + Šidák use #1142's capped concurrent-active `n_trials` semantics |
| **V2** | §5 gate diversity-enforced (v1.2) | the new prediction-decorrelation metric ≥ threshold; `count_dl_experts() ≥ 5` of *diverse* experts on prod |
| **V3** | Learned hedge active (v1.3) | `hedger_gate` passes **and** NN weights present **and** `greeks_stress` stress-gate green; soak shows the CVaR-reduction target |
| **V4** | Ensemble alpha brain engaged (v1.4) | `stacker_gate` returns `passed` in shadow + Brier-skill ≥ baseline; calibration verified |
| **V5** | Learned execution live (v1.5) | PPO is the execution decision-maker; shadow shortfall < Almgren-Chriss baseline |
| **V6** | The learned brain is the *default* decision-maker | config assertion: learned path primary on the primary surface, analytical path demoted to fallback |
| **V7** | Soak | ≥30-day soak window on the learned path with no P0/P1 incident (resets on any postmortem, per `docs/RELEASE.md`) |
| **V8** | v3 instrumentation live | the shadow-PnL series the v3 gate depends on is recording and reporting (so v3's go/no-go has data the moment v2 ships) |
| **V9** | Capital asymmetry intact | no learned component can route live capital without `/promote_from_shadow`; ADR-005 sign-off path verified |

## Governing rule (carried from the roadmap)

Every technique that reaches a production default did so by **beating the incumbent
as a tournament challenger** on a deflated, leakage-purged, multiple-testing-aware
metric — never by adoption-on-elegance. V1 (trustworthy evaluation) is what makes
that gate honest, which is why it leads v1.1 and is criterion #1 here.

For the tournament promotion gate, "multiple-testing-aware" means the number of
comparisons active at the decision point, clamped to `[1, 500]` for both DSR and
the posterior Šidák split. The retained monotonic `cumulative_trials` field is
telemetry, not a gate input. #1142 deliberately replaced lifetime accumulation:
an all-time count only rises, so the promotion hurdle eventually becomes
unreachable regardless of a new challenger's merit. This finite correction is
appropriate while the gate is advisory and data-starved; a richer
history-aware correction must be calibrated before a future binding/live-capital
flip. This does not change the strategy-sleeve global DSR, which is separately
reported and not a tournament promotion gate.

## Consequences

- The v1.x minors each map to one criterion (V1→v1.1 … V5→v1.5), so the roadmap is
  visibly walking toward this gate.
- The integrity block (V1) is load-bearing for *every* downstream criterion: a DL
  expert promoted on a leaky scorer cannot be trusted, so V1 is a hard prerequisite,
  not a parallel nicety.
- v2 deliberately does **not** scale real capital. That keeps the blast radius of
  "trust the learned brain" bounded and defers the scariest decision (real money) to
  v3, where it becomes arithmetic (a pinned PnL threshold + operational preconditions).

## Open

- Pin the V3 CVaR-reduction target and V4 Brier-skill threshold during v1.3/v1.4.
- Decide whether V6's "primary surface" is equities-only or equities+futures at v2.
