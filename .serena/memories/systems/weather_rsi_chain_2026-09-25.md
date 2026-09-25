# Weather RSI chain — state at 2026-09-25

The weather domain is the first RSI target: the only domain anchored to the venue (ADR-026 R1-R4). The loop is:
- a self-generated challenger family is scored against the incumbent on venue-settled events;
- a pre-registered paired gate may promote a challenger to SHADOW;
- production stays operator-gated (ADR-021, plus the canary under mandatory mode).

## Merged
| PR | What it does |
|---|---|
| #2331 (PR-2) | `weather-venue-bar-v1`, LATCHED: every weather auto-promotion is refused (`PAIRED_GATE_ABSENT`) until PR-3b. |
| #2334 (PR-3a) | Scoring by EVENT (event-weighted cell Brier), bar v2, state file `tournament_state_weather_venue_v2.json`. |
| #2343 (PR-4) | `src/sibyl/research/weather_predictor.py`: the challenger σ(a·logit p_inc + b·logit mid) with one door (`register_weather_challenger`, registry row first). The family budget counts under `pg_advisory_xact_lock`; the scoring guard does a single registry read, and `family_row_problem` runs on the pre-fetched rows. |
| #2344 (PR-5) | FAMILY_GRID_V1: 12 θ, hash-committed, with a = (1−w)s and b = ws. The door checks the commitment (`require_committed`); the generator preflights. Pruning RETIRES before it deactivates (registry `deprecated`, never deleted, still counted in K). A retired θ is never scored. `weather_max_active() = FAMILY_BUDGET+1`. |

The per-instance drop-in `deploy/systemd-user/sibyl-tournament-round@weather.service.d/rsi-weather-family.conf` adds `--register-weather-family --models-root …`.

## Decided (operator, each after a 7-leg panel)
- θ grid: the s=1 spine at w∈{0, ⅓, ½, ⅔, ¾, ⅚, 1}, plus probes (0.625,0.625), (0.1875,0.5625), (0.3125,0.9375), (0,0.75), (0,1.25).
- PR-3b gate:
  - paired delta 0.02 on event-weighted Brier, with a one-sided bootstrap-by-EVENT LB corrected for multiplicity over the durable K (a studentized max-stat over all K θ; Bonferroni fail-closed);
  - a 3-round streak on DISJOINT event sets;
  - ≥60 events on ≥7 TARGET dates, cumulative;
  - a climatology floor;
  - the scorecard's R2/weather = PASS (R2d is NOT an input);
  - REQUIRE `RoundResult.paired`;
  - at most one promotion per run.
- The family is EXEMPT from auto-prune. Registration is HELD until that exemption is deployed.

## Measured facts that shaped it
- On IC = 1−Brier the base DSR is non-discriminating (the identity θ scores 0.953).
- The base `mean_ic ≥ bar + 0.02` compares against the baseline's mean over ALL its rounds (unpaired).
- Base pruning (≥4 rounds, lead-over-all streak 0, mean_ic < unpaired bar) retires permanently, so it is unfit for a correlated family.
- Same-date event gains are uncorrelated (ICC ≤ 0); the dependence is by city (ICC ≈ 0.4-0.8).

## Blockers
- **#2345:** weather HELD positions never settle, so the evidence floor cannot fill. The fix is on branch `claude/held-capture-2026-09-25`.
- R2/weather is FAIL on R2b and R2c. It is remediable via the #2325 correction; the runbook's step 5.

Design and adjudications: `.claude/handoff/2026-09-25/rsi-pr3b/DESIGN.md`, `.claude/handoff/2026-09-24/adjudication_rsi_*.md`, `rsi_pr3b_operator_decisions.md`.
