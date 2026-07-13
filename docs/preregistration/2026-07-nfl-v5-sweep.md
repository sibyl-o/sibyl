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

**Train-window parity (pre-condition).** The comparison is only valid if the
incumbent was trained on the SAME window the candidates use in §2 (train
< val_season = 2025, i.e. 2021–2024 fit / 2025 holdout). The incumbent's
`val_year=2025` and the standard `sibyl train nfl` idiom indicate this, but it
is a pre-condition, not an assumption: if the incumbent's train window cannot be
confirmed to match §2, the sweep does not proceed (a different train window
would confound the pruner effect with a data-window effect).

---

## §2 The fit (fixed for every sweep point)

Every candidate is trained with the SAME data and split so the only thing that
varies across the grid is the pruner threshold:

- **CLI:** `sibyl train nfl` (the `--min-feature-importance` flag is already
  wired: `cli/__init__.py` → `train_impl` → `NFLTrainer.train`).
- **Val season:** `2025` (the latest completed NFL season as of lock;
  matches the incumbent's `val_year`, so the comparison is apples-to-apples on
  the same holdout).
- **Train seasons:** pass `--seasons 2021,2022,2023,2024,2025 --val-season 2025`
  explicitly (so a later calendar-year clamp cannot silently shift the window).
  **How the split works (not leakage):** `NFLTrainer.train` splits temporally —
  it fits on seasons **strictly < val_season** and validates on `>= val_season`
  (`trainer.py:239`, and it raises if the val season has no games,
  `trainer.py:275`). So `--seasons` MUST include the val season for the holdout
  to have data; the fit is on **2021–2024** and **2025 is the holdout**. Passing
  only 2021–2024 would leave 2025 empty and error — the full window is correct.
- **Everything else at its `sibyl train nfl` default** (hyperparameters,
  calibration on, tune off). No per-point hyperparameter tuning — tuning per
  grid point would confound the pruner effect with a tuning effect.

**Determinism (bounded — no lucky-seed shopping).** Every run uses the trainer's
fixed default seed. A grid point is trained **once**; a single verification
re-run must reproduce **win_auc, win_accuracy, AND win_brier** (all three gate
metrics) to ≤1e-3, else the point gets at most **2** further re-runs. If it has
not stabilized by then it is recorded **FAILED / non-reproducible** in §7 and is
**ineligible** for §4/§5 — it is never re-run until a favorable draw appears.

---

## §3 The grid (the only thing that varies)

`min_feature_importance ∈ {0.005, 0.002, 0.001, 0.0005, 0.0}` — five points on a
roughly-log spacing spanning the whole regime from the current default (0.005,
which over-pruned the first v5 attempt to 15 features) down to 0.0 (no pruning;
the full ~435-feature `nfl_v5a0` end). The grid is a **set** (evaluation order
is irrelevant to the result). Each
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

Let `G` be the set of grid points that are gate-passing under §4 (excluding any
FAILED/non-reproducible point per §2). If `G` is empty, selection is **NONE**
(keep incumbent). Otherwise, deterministically:

1. **`MAX_AUC` = the highest validation `win_auc` in `G`.** The **tie pool** is
   every point in `G` with `win_auc ≥ MAX_AUC − 0.002` (a fixed, pre-registered
   indifference zone defined against the maximum — not pairwise chains).
2. From the tie pool, take the point with the **fewest surviving features** (a
   parsimony prior — smaller model at ~equal discrimination is the whole reason
   a pruner exists).
3. Still tied → the **higher `min_feature_importance`** (more aggressive pruner;
   only bites when two thresholds prune to identical feature counts).
4. Still tied → the **lexicographically smallest `model_id`** (§3 pads them, so
   this is total and deterministic — the rule can never be undefined).

The single point surviving 1–4 is the **§5 winner**, subject to §5b. The winner
is the ONLY candidate eligible to be *presented* to the operator as a promotion
proposal (§6). Presenting the argmax does not promote it.

## §5b Confirmation on a selection-independent season (multiplicity control)

Selecting the best of five points on ONE holdout (2025) is a multiple-comparison
event: even the pre-existing gate thresholds are *minimum-effect* requirements,
not significance tests, so "the winner cleared the bar" is upwardly biased by the
best-of-five selection. To control this cheaply, the **§5 winner must also clear
a non-regression check on a second season that played NO role in selection:**

- Retrain the winner's `min_feature_importance` AND the incumbent's default
  `0.005` on `--seasons 2020,2021,2022,2023,2024 --val-season 2024` (fit
  2020–2023, hold out **2024** — disjoint from the 2025 selection holdout).
- The winner threshold must post **Δwin_auc ≥ 0** vs the `0.005` default on this
  2024 confirmation (it need not clear the full +0.015 promotion bar again — the
  point is a sign check that the 2025 edge is not pure 2025-noise).
- If the winner **fails** the 2024 non-regression check, selection collapses to
  **NONE** (the 2025 win was likely a single-season artifact). The 2024 numbers
  are recorded in §7 but are NEVER used to *choose* among the five — confirmation
  only, so no selection freedom leaks in.

---

## §6 What happens after selection (operator-gated)

- The full §7 grid (all five points + gate verdicts + the §5b confirmation +
  the §5 winner or NONE) is presented to the operator **for auditability**.
  **No registry flip is performed autonomously.**
- **The operator is bound to the pre-registration.** They may promote **only the
  §5 winner** (after it clears §5b) — or promote nothing. Promoting a
  non-winner, a gate-non-passer, a §5b-failer, or relaxing any §4 threshold is
  **not permitted under this document**; it requires a new pre-registration (a
  §8 amendment with a fresh frozen incumbent). Showing the full grid is for
  transparency, not a menu.
- Promotion requires explicit operator sign-off (ADR-005), with a short written
  justification referencing the full grid, comfortably before the ~Sep 2026
  opener.
- **On multiplicity (characterized precisely, not hand-waved):** the §4
  thresholds are *minimum-effect* requirements, NOT significance tests, so they
  do not by themselves control the family-wise error of choosing the best of
  five points on the shared 2025 holdout. The controls that DO carry that weight
  are: (a) the gate demands **all three** metrics improve jointly; (b) the §5b
  confirmation on the independent 2024 season; (c) the operator's review of the
  whole grid rather than an automated argmax. A full multi-season walk-forward
  would be stronger still but is out of scope and would be its own
  pre-registration.

---

## §7 Results (append at sweep time — do not edit §§1–6)

**Primary sweep (val 2025)** — run 2026-07-13, fit 2021–2024 / holdout 2025
(272 games), all defaults per §2. Incumbent `nfl_lf4_20260711`: acc 0.6360 /
auc 0.6778 / brier 0.2254.

| model_id | min_feat_imp | n_features | win_acc | win_auc | win_brier | Δacc | ΔAUC | ΔBrier | gate |
|----------|-------------|-----------|---------|---------|-----------|------|------|--------|------|
| nfl_v5sweep_mfi0050_2025val | 0.005 | 15 | 0.6029 | 0.6720 | 0.2279 | −0.0331 | −0.0058 | +0.0025 | **HELD** |
| nfl_v5sweep_mfi0020_2025val | 0.002 | 183 | 0.5735 | 0.6036 | 0.2426 | −0.0625 | −0.0742 | +0.0172 | **HELD** |
| nfl_v5sweep_mfi0010_2025val | 0.001 | 208 | 0.5809 | 0.6249 | 0.2399 | −0.0551 | −0.0529 | +0.0145 | **HELD** |
| nfl_v5sweep_mfi0005_2025val | 0.0005 | 212 | 0.5846 | 0.6255 | 0.2374 | −0.0514 | −0.0523 | +0.0120 | **HELD** |
| nfl_v5sweep_mfi0000_2025val | 0.0 | 435 | 0.5919 | 0.6352 | 0.2374 | −0.0441 | −0.0426 | +0.0120 | **HELD** |

All five gate-fail (verdicts from `sibyl model auto-promote nfl --candidate <id>
--dry-run` vs the frozen incumbent). Every candidate is worse than `nfl_lf4` on
BOTH acc and AUC — the v5 feature families degrade the model, and heavier
pruning recovers toward but never reaches the 88-feature LF-v4 baseline (the
15-feature mfi=0.005 is closest at −0.0058 AUC, still negative). No point clears
+0.015 AUC / +0.01 acc, so the gate-passer set `G` is **empty**.

**§5b confirmation (val 2024):** NOT RUN — §5 selected NONE (empty gate-passer
set), so there is no winner to confirm.

**Selection: NONE — keep `nfl_lf4_20260711` (promote nothing).** This is the
§4 pre-committed fail-closed outcome: the v5 pruner sweep produced no candidate
that beats the incumbent at any threshold. The goalposts did not move.

---

## §8 Amendments (append-only, dated, forward-only)

_(none yet)_
