# Runbook: Seed a computable equities tournament challenger

## Purpose

The equities flywheel's research arm (LLM synthesizer → HYPOTHESIS → tournament)
currently emits feature ideas as **prose**, so materialized `hyp-*` challengers
carry empty `feature_additions` + null `feature_subset` and score byte-identical
to v7 (0 rounds, can never win on merit — verified on gmk 2026-06-16).
`scripts/seed_equities_challenger.py` registers a genuinely **computable**
challenger — a `feature_subset` of v7's *existing* features — which the tournament
scores with a **differentiated IC** via score-time ablation
(`tournament.py:1232`). This gives the live flywheel a real merit-candidate.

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
  features than v7) rarely *beats* v7, so it likely scores below baseline and
  won't promote. A challenger that can actually beat v7 needs `feature_additions`
  (more/better features) → **slice 2/3 train-on-demand, still unwired** (the next
  flywheel-finish piece). Seed this to prove differentiation; the real
  merit-promotion awaits slice 2/3 + a genuinely-winning challenger.

## See also

- `scripts/seed_crypto_v17_cohort.py` — the crypto-side seed precedent
- `tests/unit/research/test_loop_closes.py` — the loop-closure proof
- `docs/ROADMAP.md` → v1.1 flywheel-finish
- `docs/superpowers/plans/2026-06-16-v1.1-prove-flywheel-loop.md` — the plan
