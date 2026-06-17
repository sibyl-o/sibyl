# Approach C (phase A) — formula-expression features for equity challengers

**Status:** approved by operator to build now as an experiment ("see if it's promising; if it doesn't work it doesn't work"). Path chosen: **A now (pointwise, structural-invariant, flag-gated), B (temporal) as a separate Phase-2 PR.** Grounded by the 2026-06-17 understand-phase workflow.

## Problem

Today a `{name, formula}` feature proposal can never become a winnable equity challenger — it fails **four** reinforcing gates, all keyed on "is this a real produced column?":
1. **Not registered at emission** — `hypothesis_to_tournament.py:_spec_kwargs_from_payload` calls `materialize()` with no store/df → formula items skip (`no_store_or_data`).
2. **Stripped by the #965 catalog gate** — survivors are filtered to `under_used_features` (extractor names − parent), which a formula name is not → dropped.
3. **Wrong tag at train** — the only FeatureStore→column bridge (`feature_injection.inject_adopted_features`, `trainer.py:1064`) reads only `adopted` formulas; the materializer writes `candidate` → never injected (chicken-and-egg with `feature_promotion`).
4. **NaN-at-serve** — even if a column were forced in at train, `ValueScorer.build_features` (`backtest.py:183`) calls only `efa.build_feature_row` and never evaluates formulas → `predict_features` feeds `NaN` (`backtest.py:218`). **This is the gkx present-at-train/NaN-at-serve bug (#548).** The #965 validator is *correct* to reject formula additions today.

## Approach A (this PR): structural invariant via the one shared builder

`equity_feature_assembly.build_feature_row` (`equity_feature_assembly.py:331`) is the **single builder both train and score call** (`EquitiesModelTrainer._build_feature_matrix` per-row + `ValueScorer.build_features` at `backtest.py:183`), golden-test-protected so they can't drift. The gkx-block (`:815-835`) computes gkx_* there *once* — that's why train==score for gkx. **A computes the challenger's formula columns in the same place, the same way** → train==score by construction, not a wiring promise.

**Deliberate restriction (the safety crux):** only **pointwise** functions — `ratio, sign, log, abs, clip`, arithmetic (`+ - * /`), comparisons — over a **cohort-independent** vocabulary. EXCLUDE `rolling_mean/rolling_std/pct_change/z_score`: at single-ticker score time `build_feature_row` sees a 1-row frame, so a window collapses and silently diverges from the trainer's cross-row matrix — the subtler form of the same skew. Temporal formulas are Phase B (matrix-level path) — out of scope here.

**Vocabulary:** formula identifiers must ∈ `{EquitiesFeatureExtractor.feature_names() ∪ gkx_* names}` MINUS `{sr_* , fwd_return, target, prior-injected names}` — the set present in BOTH builders and cohort-independent. (Raw `close`/`volume` are NOT columns — consumed inside the extractor — so formulas reference named features, e.g. `ratio(mom_21d, mom_252d)`.)

## Components

### 1. `parse_and_evaluate` reuse + pointwise guard — `src/sibyl/autopilot/formula_parser.py` (read-only reuse) + a new validator
- New `validate_pointwise_formula(formula, *, vocabulary) -> tuple[bool, str]` (location: `domains/equities/formula_features.py`, new): parses the formula, asserts every function ∈ the pointwise set (reject `rolling_*`/`z_score`/`pct_change`) and every identifier ∈ `vocabulary`. Returns (ok, reason). Pure, unit-testable.
- New `equities_formula_vocabulary(parent_model_dir) -> set[str]` in `domains/equities/feature_catalog.py`: `set(_extractor_names()) | gkx_names − {sr_*, fwd_return, target}`. (gkx names: derive from the gkx-block / `firm_characteristics`.)

### 2. `build_feature_row` derived-formulas block — `equity_feature_assembly.py` (the structural invariant)
- Add `derived_formulas: list[tuple[str, str]] | None = None` param. After the gkx-block (`~:835`), if present: wrap the assembled `features` dict as a 1-row DataFrame, `parse_and_evaluate` each `(name, formula)`, `features[name] = <scalar>`. Defaults `None` → v7/production/live **byte-for-byte unchanged**.
- Fail-soft per formula (a bad formula → log + skip that one, don't crash the row).

### 3. `ChallengerSpec.formula_features` — `src/sibyl/research/tournament.py`
- New field `formula_features: list[dict[str, str]] = field(default_factory=list)` (each `{"name","formula"}`). Threaded everywhere `feature_additions` is. The formula `name`s also join the trainer allowlist (so `keep_cols` keeps the column).

### 4. Emission gate opening — `scripts/hypothesis_to_tournament.py`
- In `_spec_kwargs_from_payload` (equities, proposing origins): a formula-form addition `{name, formula}` that passes `validate_pointwise_formula` → goes into `formula_features` (and its `name` into the allowlist set), instead of being dropped. Bare-name additions keep the #965 under_used path. Flag-gated (see 6) — when off, formula additions are dropped as before.

### 5. Thread formulas train + score (the same list to both)
- **Train:** `challenger_trainer.build_challenger_trainer_config` / `train_challenger_model` carry `formula_features`; `EquitiesModelTrainer._build_feature_matrix` passes them to `build_feature_row(derived_formulas=...)`; the allowlist = parent ∪ additions ∪ formula-names.
- **Score:** `tournament_registry._equities_scorer` / `score_round_for_challenger` read the challenger's `formula_features` and pass them to `ValueScorer` → `build_feature_row(derived_formulas=...)`. The materializability guard (`tournament_registry.py:160`) now PASSES (the formula name is a real column in `variant_features`).

### 6. Flag gate — `SIBYL_EQUITIES_FORMULA_CHALLENGERS`
- Off by default (mirrors the overlays-off discipline). When unset/0: formula additions are dropped at emission (status quo), nothing in the train/score path computes a derived formula. One env var, killable without deploy.

### 7. Parity golden test (THE load-bearing safety test)
- Assemble one `(ticker, as_of)` row through the **trainer per-row path** and through **`ValueScorer.build_features`** with the SAME `derived_formulas`, assert the formula column is **byte-identical** (and non-NaN) on both sides. This is what proves the invariant holds — without it, A is just a wiring promise.

## Out of scope / deferred
- **Phase B (temporal formulas)** — `rolling_*`/`z_score`/`pct_change` need the matrix-level path (re-evaluate against the full cross-row matrix at train + a symmetric cohort-score inject). Separate PR after A shows signal.
- **FeatureStore registration** — A is purely spec-threaded (the formula travels on `ChallengerSpec`), so the live `materialize()` call needs no `store=`/`historical_df=`. Untouched.
- **Production-promotion serve-parity** — a *winning* formula challenger still needs the full ADR-005 gate + `/promote_from_shadow`, and if promoted the production `EquitiesPredictionModel.predict` path (not just `ValueScorer`) must also compute the formula. Noted as a promotion-time follow-up; not built here (no formula challenger can promote without operator sign-off anyway).

## Defaulted decisions (operator can override)
- **Vocabulary:** `extractor ∪ gkx` minus `sr_*`/`fwd_return`/`target` (cohort-independent, present in both builders).
- **DSL:** pointwise-only (the A-path safety requirement).
- **Flag:** off by default.
- **Per-pass budget:** cap formula challengers per tournament pass (default small, e.g. 3) to bound train cost + PBO/multiple-comparison inflation.

## Testing
- `validate_pointwise_formula`: accepts `ratio(mom_21d, mom_252d)`; rejects `rolling_mean(mom_21d, 30)` (temporal), `ratio(close, volume)` (non-vocab), `__import__(...)` (parse error).
- `build_feature_row(derived_formulas=...)`: computes the column; defaults None → unchanged output (golden test stays green).
- **Parity test** (§7) — train-path vs score-path byte-identical.
- Emission: a pointwise formula addition (flag on) → `ChallengerSpec.formula_features` + name in allowlist; (flag off) → dropped.
- End-to-end (mocked trainer): a formula challenger's variant `feature_names` includes the formula name → materializability guard passes (no parent-baseline fallback).
- v7-unchanged regression: `build_feature_row()` with no `derived_formulas` is identical pre/post.
