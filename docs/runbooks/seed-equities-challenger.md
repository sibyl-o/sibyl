# Runbook: Seed a computable equities tournament challenger

## Purpose

The equities flywheel now emits computable challengers and trains
`feature_additions` variants on demand. This older operator helper remains useful
for a bounded smoke test: it registers a genuinely **computable**
`feature_subset` of v7's existing features, which the tournament scores with a
**differentiated IC** via score-time ablation. It proves differentiation, but is
not expected to beat v7 and does not by itself satisfy the v1.1 production exit.

## Run (on gmk)

```bash
cd /home/sibyl/sibyl && export PATH=$HOME/.local/bin:$PATH
# dry-run first (prints the spec + subset size, no writes):
/home/sibyl/sibyl/.venv/bin/python scripts/seed_equities_challenger.py --drop-bottom 20 --dry-run
# seed it:
/home/sibyl/sibyl/.venv/bin/python scripts/seed_equities_challenger.py --name v7-drop-bottom20 --drop-bottom 20 --rounds 8
```

Registers `v7-drop-bottom20` (v7 minus its 20 lowest-importance features, from
`models/equities_v7/feature_importance.json`) into
`data/research/tournament_state.json` and enqueues a `TOURNAMENT_RUN`. Idempotent:
re-running an existing name is a no-op (`already-seeded:<name>`).

## Observe

The weekly `sibyl-tournament-round@equities.timer` scores it (or run
`scripts/tournament_round.py --domain equities` manually). Then check:

- `data/research/tournament_state.json` → the challenger accrues rounds with a
  **differentiated** meanIC (not byte-identical to v7) — this is the proof the
  live scorer differentiates a real challenger.
- `sibyl model list` / the leaderboard for whether it clears the auto-promote
  gate (`ic_delta ≥ 0.02` over the 0.139 baseline, streak ≥ 4, DSR ≥ 0.6).

## Honest scope — what this proves (and doesn't)

- **Proves:** the live scorer differentiates a real challenger, and (per
  `tests/unit/research/test_loop_closes.py`) the full register → score →
  leaderboard → auto-promote → `shadow_production` path closes with **no dead
  links**.
- **Does NOT prove an on-prod auto-promotion.** A `feature_subset` (fewer
  features than v7) rarely beats v7, so it likely scores below baseline and
  will not promote. Slice 2/3 train-on-demand is now shipped; the remaining
  v1.1 requirement is a genuinely winning, non-test production challenger and
  the preserved proof checked by the ADR-026 readiness scorecard
  (`docs/adr/026-v1.1-readiness.md`, run via `just release-check-v11`).

## See also

- `scripts/seed_crypto_v17_cohort.py` — the crypto-side seed precedent
- `tests/unit/research/test_loop_closes.py` — the loop-closure proof
- `docs/ROADMAP.md` → v1.1 flywheel-finish
- `docs/superpowers/plans/2026-06-16-v1.1-prove-flywheel-loop.md` — the plan
