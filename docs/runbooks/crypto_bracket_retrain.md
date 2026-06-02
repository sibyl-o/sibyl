# Crypto bracket-aware cohort retrain (Phase B)

Phase B of the crypto bracket-mis-spec remediation. The correctness fix (PR1–5)
already makes the cohort flywheel answer the right question coherently — this
retrain is an **accuracy optimization** that removes the train/serve sequence
skew, and it is **gated on flywheel evidence** (don't retrain until `validate`
shows the live cohort under-performs).

## Why a retrain (the skew)

The event-ladder serves each challenger via its `P(S>boundary)` on a
**per-contract** sequence (`build_contract_sequence`: fixed strike, moneyness
varies across the lookback window as price moves). The v17 challengers were
**trained** on cross-sectional sliding windows where each row's strike is
spot-relative (`strike = spot_t·pct`), so moneyness is ~constant within a
window. That is a train/serve skew on the model's #1 feature. Phase B retrains
on **serve-parity** sequences (`build_training_sequences`, which calls the same
`build_contract_sequence`) so train == serve. Target stays `P(S>K)` (the
survival function the ladder composes) — NOT a native band-membership target
(sparse/imbalanced, loses ladder coherence).

## Step 0 — decide if a retrain is warranted

```
python scripts/retrain_crypto_v17_bracket.py validate \
    --as-of $(date -u +%Y-%m-%dT%H:%M:%S+00:00) \
    --outcomes data/validator_outcomes.jsonl --window-days 30
```

Reads the flywheel's settled outcomes (populated by the PR4 settlement poller),
scores each challenger's band-prediction IC (`1 - Brier`), and prints the
paper→shadow promote decision. If the cohort already scores well and beats the
`crypto_v16b_baseline` incumbent, **no retrain is needed**. Only proceed if the
challengers under-perform AND there are ≥ `min_observations` (default 100)
settled bracket outcomes.

## Step 1 — build serve-parity training sequences (gmk)

```
python scripts/retrain_crypto_v17_bracket.py prep \
    --data-dir data/crypto --interval 1h --lookback 60 --horizon-days 1.0 \
    --out-dir data/training
```

Writes `data/training/crypto_bracket_{BTC,ETH}.npz` (`X (N,lookback,F)`,
`y (N,)` = `P(S>K)`, `feature_names`). These are byte-identical in construction
to the serve sequences (verified by `test_bracket_sequences.test_parity_with_serve_builder`).

## Step 2 — train each architecture on the parity sequences (gmk, torch)

Each cohort trainer (`{tft,mamba,itransformer,kan,wavenet}_trainer.py`) currently
fuses `_build_sequences(df)` (the old cross-sectional path) with its torch loop.
Add a `train_on_sequences(X_seq, y_seq, feature_cols, lookback, **hp)` method to
each — a **behavior-preserving extraction** of the post-`_build_sequences` loop —
so `train(df)` becomes `_build_sequences` → `train_on_sequences`, and the retrain
calls `train_on_sequences` directly with the parity `X/y` from step 1. The
existing torch-gated trainer tests (`tests/unit/domains/crypto/test_*_trainer.py`)
guard the extraction; run them with `uv pip install torch` on gmk before
registering.

Register each as an **experimental** candidate (e.g. `crypto_<arch>_v18bracket`)
via `cohort_training.train_and_register` (add a `prebuilt=(X,y)` path that skips
`_build_sequences`). Never auto-route to production — ADR-005 asymmetry.

## Step 3 — soak + auto-promote (paper→shadow)

Point the cohort daemon's predictors at the candidates (or run them alongside),
let the flywheel settle their predictions, then re-run `validate`. A candidate
auto-promotes paper→shadow iff it clears the gate
(`bracket_validation.decide_promotion`): ≥ `min_observations` settled outcomes,
real IC, and beats the incumbent by ≥ `min_ic_improvement` (default 0.005).
shadow→live still requires operator `/promote_from_shadow` (ADR-005).

## Notes

- Compute: per-bar feature extraction makes `prep` heavy; cap with `--max-bars`
  / `--stride`. The cohort daemon's per-boundary serve sequences have the same
  cost characteristics (`cap_between` bounds them).
- The parity builder + validation gate are unit-tested off-LAN; the torch
  training + the actual retrain decision are gmk operations gated on flywheel
  data, by design.
