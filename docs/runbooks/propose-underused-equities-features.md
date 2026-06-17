# Runbook: propose under-used equities features (deterministic proposer)

## Purpose

v7 trains on 97 of the ~325 computable extractor features; the other ~254 are
**under-used** (the extractor produces them, but v7 pruned them). Re-including one
is a real, testable hypothesis — *does feature X add signal v7 left on the
table?* `scripts/propose_underused_equities_features.py` sweeps the under-used set
into `feature_additions` challengers, `--budget` at a time, idempotently. Each
becomes a `ChallengerSpec(feature_additions=[feature])` + a `TOURNAMENT_RUN`
ticket, so the slice-2/3 train-on-demand path trains + scores a real variant on
merit.

This is the **deterministic** complement to the catalog-grounded LLM synthesizer
(approach A). Together they feed the autonomous merit-promotion loop with
computable challengers (the byte-identical-IC failure is closed).

## Run (on gmk)

```bash
cd /home/sibyl/sibyl && export PATH=$HOME/.local/bin:$PATH
# preview the next batch (no writes):
/home/sibyl/sibyl/.venv/bin/python scripts/propose_underused_equities_features.py --dry-run --budget 10
# propose the next 5 (idempotent — skips features already carried by a challenger):
/home/sibyl/sibyl/.venv/bin/python scripts/propose_underused_equities_features.py --budget 5
```

Idempotent: `_already_proposed` collects `feature_additions` across existing
challengers, and `select_underused_batch` skips them — so successive runs **sweep**
the 254 under-used features without re-proposing. Re-running when all are proposed
prints `nothing-to-propose`.

## Observe

The weekly `sibyl-tournament-round@equities.timer` claims each `TOURNAMENT_RUN`
and (slice 2/3) trains a cheap variant carrying the added feature, scoring a
**differentiated** IC vs v7. Check `data/research/tournament_state.json` (or the
PG tournament state on gmk) for the `add-<feature>` challengers accruing rounds,
and the leaderboard / `sibyl model list` for any clearing the auto-promote gate
(ic_delta ≥ 0.02 over the 0.139 baseline, streak ≥ 4, DSR ≥ 0.6).

## Knobs

- `--budget N` — challengers per pass (default 5). The tournament has finite
  slots; keep batches small so the round runner isn't swamped.
- Ranking is the `under_used_features()` sorted order + a sweep cursor (skip
  already-proposed). A future improvement is to rank under-used features by
  historical univariate IC if that artifact lands (documented follow-up).

## Honest scope

- **Proves:** the autonomous arm can produce computable, trainable challengers
  that beat v7 *if* the re-included feature carries signal.
- Does NOT guarantee any single under-used feature wins — most were pruned for a
  reason. The value is systematic, idempotent coverage of the 254-feature space
  the tournament has data for.

## See also

- `scripts/seed_equities_challenger.py` — the feature-*subset* seed precedent (#963).
- `src/sibyl/domains/equities/feature_catalog.py` — the catalog oracle.
- `scripts/weekly_lessons_synthesis.py` — the LLM (approach A) producer.
- `docs/superpowers/specs/2026-06-16-synthesizer-computable-features-design.md`.
