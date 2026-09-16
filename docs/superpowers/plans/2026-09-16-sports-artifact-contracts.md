# Sports Artifact Contracts Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan task by task. The root agent owns parallel work and final review.

**Goal:** Make sports training artifacts reproduce their declared score and adopted features at serving time.

**Architecture:** A sports-only manifest and row-wise feature helper connect trainer outputs to model loaders. Saved validation evidence is separate from calibration; unsupported legacy combinations fail closed.

**Tech Stack:** Python, pandas, XGBoost, existing beta/Venn-Abers calibrators, JSON artifact files, pytest.

**Spec:** `docs/superpowers/specs/2026-09-16-sports-artifact-contracts-design.md`

## Global constraints

- Base `e8cb0456f324f2e2fb68316585c248c6c297dfcb`; isolated successor worktree only.
- No live retrain, promotion, deployment, historical rewrite, or database write.
- No edits to common FeatureStore or shared factory/execution without coordination.
- Preserve historical artifacts and promotion threshold/floor/window policy.

## Task 1: Saved score and feature contract

**Files:** New `src/sibyl/domains/shared/sports_artifacts.py`; new
`tests/unit/domains/shared/test_sports_artifacts.py`; NFL/MLB/NHL model and trainer modules.

- [x] Add red tests fitting real small classifiers/calibrators and comparing
  `venn_abers.json` scores to predictions from the saved declared members.
- [x] Add red temporary FeatureStore tests with an adopted pointwise formula,
  later catalog mutation, dependency formula, unsupported rolling formula,
  and missing trained column below the aggregate starvation threshold.
- [x] Implement immutable artifact definitions and digest validation, sharing
  row-wise evaluation across training and serving.
- [x] Wire future NFL five-member scores to calibration and loading; refuse
  ambiguous calibrated legacy ensembles without changing their saved bytes.
- [x] Wire frozen adopted features into all three domain model paths; prove
  fit → save → load → one-game inference parity with real model files.
- [x] Run the focused tests, then all sports domain tests and affected gates.

## Task 2: Honest evaluation and promotion boundary

**Files:** Three sports trainers, `autopilot/sports_promotion.py`, focused
trainer and promotion tests, audit report.

- [x] Prove the current calibration/evaluation overlap using disjoint game IDs.
- [x] Produce metrics only on a separate evaluation partition after the static
  serving transform; save exact game IDs, labels, probabilities and exclusions.
- [x] Address root review R1 at a0b337cf: calibration precedes evaluation, with
  intact NFL season/week and MLB/NHL provider game-date groups. Real-fit
  regressions verify the saved calibration scores and strictly later holdout.
- [x] Require common labeled evaluation evidence when comparing saved artifacts;
  refuse missing or incompatible evidence without lowering existing floors.
- [x] Test same-game comparisons, differing game sets/labels, tampered artifacts,
  calibration overlap, and legacy evidence refusal with temporary registries.
- [x] Record exact validation evidence and any remaining unsupported paths.

## Task 3: Reviewable delivery

- [x] Update the audit, module documentation and this tracked plan.
- [x] Run Ruff, formatting, diff checks and meaningful full affected suites.
- [x] Commit without coauthor/AI trailers; report exact SHA and clean status.
- [ ] Root reviews and publishes draft PRs; do not push or create a PR here.

## Initial evidence

2026-09-16: upstream main `87925f6dffcc4e2a32b835659f1df17f3b190095` has no
changed target model/trainer/FeatureStore/promotion paths since the audit base.
Open-PR file overlap is only the predecessor sports draft #2215. Focused baseline:
**145 passed in 2.83s**. Serena is not available in this tool session.
