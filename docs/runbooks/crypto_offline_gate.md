# Crypto Offline Fail-Fast Gate (Phase 2)

**Status:** shipped 2026-07-05 · fail-closed, forward-only · crypto-only (v1)
**Plan:** `docs/superpowers/plans/2026-07-05-phase2-offline-gate.md`

## What it is

A standing, instant (seconds, no live wait) pre-check that rejects a distributionally-broken
crypto challenger **before** it is promoted to live shadow soak. It scores the challenger's own
**leakage-safe out-of-sample directional Brier skill** against a climatological naive baseline
and blocks promotion unless the challenger beats climatology by a margin, at min-folds, with a
one-sided CI. This is the FLOOR; the live stage-2 RPS paired gate (`live_confirmation`) remains
the final arbiter.

Motivating precedent: the S4 distributional challenger `dist_v1` lost to the naive baseline
(p≈0) on exactly this kind of leakage-safe walk-forward — but that was a manual eval. This gate
makes that check standing and automatic.

## Why directional Brier (not bracket RPS)

The crypto **paper** book trades directional `price_above`/`price_below` (`T`/`B`) contracts
(`contract_generator.py`) → the version-specific XGBoost `_predict_ml` path. Scalar-bracket
"between" contracts route to a pure-BS `_predict_between` that is **version-blind** (identical
across challenger versions given the same context), so bracket-RPS could not discriminate
challengers. Directional Brier exercises the XGBoost weights that actually differ between
versions and matches what the paper book trades.

## How it works

| Piece | Location |
|---|---|
| OOS predictions artifact | `<model_dir>/walkforward/directional_oos.parquet` — written by the crypto trainer (`trainer.py::_write_directional_oos_artifact`), **outcome mode only** (`_should_write_oos_artifact`). Columns: `as_of, asset, strike, expiry_days, spot, p_above, label`. |
| Pristine source | `val_cal_prune` split — out of booster-fit, early-stopping, AND calibrator-fit. Raw booster proba (pre-calibration = slightly conservative floor). |
| Scorer | `crypto/offline_gate.py::evaluate_crypto_offline_gate(model_dir)` → `OfflineGateVerdict`. Partitions the tail into ≥4 chronological folds; per fold `delta = naive_brier − challenger_brier`; verdict via `evaluate_delta_brier` (margin=0.01, min_folds=4, ci_low>margin). |
| Naive baseline | `naive_base_rate_prob` — climatological P(S>K) from trailing-30d realized returns strictly before each `as_of`; per-fold base-rate fallback uses only prior folds. |
| Auto wiring | `retrain_loop.py::_apply_offline_gate` — fail-closed pre-check between `decide()` and `registry.promote(cand_id, "shadow_production")`; flips the mutable `decision.promote`. |
| Manual break-glass | `offline_gate.py::enforce_offline_gate_or_bypass` — wired into `model_promote_impl` + `queue_promote_impl` (`--force` path). Gates crypto UPGRADES to shadow/production only. |

## Operating behavior

- **Fail-closed:** missing/unreadable/bad-schema artifact, `<4` usable folds, or any exception → BLOCK + loud log.
- **Forward-only:** models trained before this shipped have no artifact → blocked until a fresh (~6-hourly) retrain produces one. Intended.
- **Break-glass:** `sibyl model promote <id> <status> --bypass-offline-gate` (and `sibyl research promote ... --bypass-offline-gate`) allow a manual crypto promote WITHOUT the gate, emitting an ERROR-level `OFFLINE_GATE SKIPPED_MANUAL` audit log. No silent bypass.
- **Inspect a verdict:** `sibyl research offline-gate <model_dir>` prints the verdict (admitted, reason, folds, mean Δ-brier, ci_low) and exits 0 (admitted) / 1 (blocked). Use this when a promote was REFUSED to see why.

## Documented follow-ups (out of v1 scope)

1. **CryptoDistModel challengers** already emit `walkforward/predictions.parquet` (RPS-native) — a sibling scorer could gate them via `event_rps` / an `evaluate_delta_rps`.
2. **Weekly-tournament path** (`_backtest_gate_confirms` → `binary_gate`) could call the same gate for defense-in-depth (today only the retrain-loop path is gated).
3. **Richer directional-RPS-ladder metric** (isotonic-projected P(S>Kᵢ) → PMF, event-RPS) for stage-2 metric-family consistency.
4. **Full-coverage OOF**: extend `CPCVSplitter.evaluate` to retain per-sample predictions instead of scoring only the single temporal `val_cal_prune` tail.
5. **Calibrated (serve-fidelity) predictions** instead of raw booster proba (v1 raw = conservative floor).
6. **Vectorize** the per-row fold loop (`.iterrows`) if `directional_oos.parquet` grows large.
7. **ChatActions-approval path** in `queue_promote_impl` (non-`--force`) is not gated — it's a human-approval flow; gate the downstream consumer if desired.
8. **`model_promote_from_shadow_impl`** (shadow→production `/promote_from_shadow`) is not gated.
9. **Real-data trailing-returns path** (`CryptoDataStore`) is unit-tested only via monkeypatch — worth a smoke check once real price history is present.
10. **No auto-path env kill-switch** by design (fail-closed integrity); emergency = code revert or manual break-glass promote.

## See also
- `docs/adr/023-*.md` (ADR for the fast-domain flywheel — Phase 2 is one piece)
- `src/sibyl/research/backtest_gate.py::evaluate_delta_brier`
- Phase-1 shadow forecaster + stage-2 `live_confirmation` (the live RPS arbiter this floor precedes)
