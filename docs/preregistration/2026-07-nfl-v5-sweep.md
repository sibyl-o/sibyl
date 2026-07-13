# Pre-registered Protocol — NFL v5 Feature-Pruner Sweep

**Status: LOCKED at the merge of the PR that introduces this file** (the squash
commit hash on `main` is the lock stamp; `git log --follow` on this path is the
audit trail). After the lock, this document changes **only** via dated,
forward-only amendments appended to §8 — an ordinary panel-reviewed PR that
never edits §§1–7.

**Why this exists:** the NFL v5 candidate family was built by varying the CV
importance-pruning threshold, but the threshold that decides how many features
survive is exactly the kind of knob that invites peeking-then-choosing — run
several, keep the one that looks best on the holdout, report it as if it were
the only one tried. That is p-hacking a single validation season. This document
fixes the grid, the fit, the selection rule, and the promotion bar **before the
sweep runs**, so the winner (or the honest "nothing clears the bar") is decided
by a rule written in advance, not chosen after seeing the numbers.

**Scope:** NFL only. This governs which — if any — v5 pruner-sweep candidate is
*presented to the operator* as a promotion proposal. It does **not** promote
anything: promotion beyond paper is operator-gated (ADR-005), and the 2026 NFL
season (opener ~Sep) is the live-relevance deadline, so there is comfortable
time for a human to review the full grid before any registry flip.

---

## §1 Incumbent baseline (frozen reference)

The candidate is measured against the current NFL production model, frozen here:

- **`nfl_lf4_20260711`** (ADR-024 LF-v4 rebaseline), registry `production`.
- Validation-season metrics (from its `metadata.json` / `model_registry.metrics`,
  `val_year = 2025`): **win_accuracy 0.636**, **win_auc 0.6778**,
  **win_brier 0.2254**, **88 features** (n_features_original 88, n_pruned 0),
  n_train_core 815, n_train_es 272.

These four numbers are the reference the gate (§4) compares against. They are
not re-measured during the sweep; the incumbent's row is fixed at lock time.

---

## §2 The fit (fixed for every sweep point)

Every candidate is trained with the SAME data and split so the only thing that
varies across the grid is the pruner threshold:

- **CLI:** `sibyl train nfl` (the `--min-feature-importance` flag is already
  wired: `cli/__init__.py` → `train_impl` → `NFLTrainer.train`).
- **Val season:** `2025` (the latest completed NFL season as of lock;
  matches the incumbent's `val_year`, so the comparison is apples-to-apples on
  the same holdout).
- **Train seasons:** `2021,2022,2023,2024,2025` — the trainer's default rolling
  5-season window ending at `val_season` (holds `2025` out for validation).
  Pass explicitly (`--seasons 2021,2022,2023,2024,2025 --val-season 2025`) so a
  later calendar-year clamp cannot silently shift the window.
- **Everything else at its `sibyl train nfl` default** (hyperparameters,
  calibration on, tune off). No per-point hyperparameter tuning — tuning per
  grid point would confound the pruner effect with a tuning effect.

Determinism: the trainer's own seed governs; if any grid point is re-run its
metrics must reproduce to ≤1e-3 on win_auc/win_accuracy or the run is discarded
and repeated (a non-reproducible point cannot gate a production flip).

---

## §3 The grid (the only thing that varies)

`min_feature_importance ∈ {0.005, 0.002, 0.001, 0.0005, 0.0}` — five points,
from the current default (0.005, which over-pruned the first v5 attempt to 15
features) down to 0.0 (no pruning; the full ~435-feature `nfl_v5a0` end). Each
point is trained once, under §2, and registered `experimental` with an explicit,
grid-identifying model_id:

- `nfl_v5sweep_mfi0050_2025val`  (0.005)
- `nfl_v5sweep_mfi0020_2025val`  (0.002)
- `nfl_v5sweep_mfi0010_2025val`  (0.001)
- `nfl_v5sweep_mfi0005_2025val`  (0.0005)
- `nfl_v5sweep_mfi0000_2025val`  (0.000)

All five are recorded in §7 regardless of outcome — including failures and any
point that errors. No point is silently dropped.

---

## §4 The promotion bar (the existing gate, not a new one)

A candidate is **gate-passing** iff it clears the standing `sports_promotion`
gate (`autopilot/sports_promotion.py`, evaluated via
`sibyl model auto-promote nfl --candidate <id> --dry-run`) vs the §1 incumbent,
fail-closed on all three:

- **Δ win_accuracy ≥ +0.01** (candidate acc ≥ **0.646**)
- **Δ win_auc ≥ +0.015** (candidate auc ≥ **0.6928**)
- **Δ win_brier ≤ +0.005** (candidate brier ≤ **0.2304** — calibration must not
  materially regress; Brier is lower-is-better)
- **val samples ≥ 100** (the gate's `min_val_samples`; a too-small holdout
  hasn't been measured out-of-sample).

This is deliberately a **high** bar (+0.015 AUC over a strong incumbent). It is
entirely possible that **no** grid point clears it. That outcome is a valid,
pre-committed result: **keep `nfl_lf4_20260711`, promote nothing.** The goalposts
in this section do not move if the sweep comes back empty (see §6).

---

## §5 The selection rule (fixed before the numbers exist)

Among the grid points that are gate-passing under §4:

1. **Pick the highest validation `win_auc`.** (win_auc is the gate's primary
   discrimination metric and the incumbent's headline.)
2. **Tie-break (Δwin_auc ≤ 0.002) → fewer surviving features.** A smaller model
   at equal discrimination is preferred (less overfit surface, cheaper serve,
   the whole reason a pruner exists).
3. **Second tie-break → higher `min_feature_importance`** (the more aggressive
   pruner, same preference for parsimony).

If the set of gate-passers is empty, the selection is **NONE** (keep incumbent).
The winner of this rule is the ONLY candidate presented to the operator as a
promotion proposal. Presenting the argmax does not promote it — §6.

---

## §6 What happens after selection (operator-gated)

- The full §7 grid table (all five points, gate verdicts, the §5 winner or NONE)
  is presented to the operator. **No registry flip is performed autonomously.**
- Promotion of the §5 winner to `production` requires explicit operator sign-off
  (ADR-005), comfortably before the ~Sep 2026 opener.
- **Single-holdout caveat (acknowledged, not corrected):** the sweep selects on
  one validation season (2025). Best-of-5 on a single holdout is a mild
  overfitting-to-2025 risk that the +0.015 AUC bar mitigates but does not
  eliminate; the operator reviewing the full grid — not a script reading the
  argmax — is the backstop. A future multi-season walk-forward re-check is out
  of scope here and would be its own pre-registration.

---

## §7 Results (append at sweep time — do not edit §§1–6)

| model_id | min_feat_imp | n_features | win_acc | win_auc | win_brier | Δacc | ΔAUC | ΔBrier | gate | notes |
|----------|-------------|-----------|---------|---------|-----------|------|------|--------|------|-------|
| _(pending sweep)_ | | | | | | | | | | |

**Selection:** _(pending)_ — winner model_id or **NONE (keep nfl_lf4_20260711)**.

---

## §8 Amendments (append-only, dated, forward-only)

_(none yet)_
