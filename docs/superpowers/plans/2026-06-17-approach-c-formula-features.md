# Approach C (phase A) — formula-expression features Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:subagent-driven-development. Steps use checkbox syntax. This touches the v7-faithful training hot path — the parity test (Task 2) is the load-bearing safety gate; never skip it.

**Goal:** Let a pointwise `{name, formula}` feature proposal become a REAL trained+scored column for an equities tournament challenger, with the present-at-train/NaN-at-serve invariant guaranteed **structurally** (computed in the one shared builder), flag-gated off by default, v7 byte-unchanged. Spec: `docs/superpowers/specs/2026-06-17-approach-c-formula-features-design.md`.

**Architecture:** Compute the formula in `equity_feature_assembly.build_feature_row` (the single builder both train and score call, gkx-block pattern) → train==score by construction. Restrict to pointwise functions over a cohort-independent vocabulary (temporal formulas = Phase B). Thread the formula list spec→trainer and spec→scorer so the SAME list reaches both.

**Grounded seams:** `build_feature_row` at `equity_feature_assembly.py:331`, returns `dict(features)` at `:839`, gkx-block `:815-835`. `parse_and_evaluate(formula, df) -> pd.Series` at `formula_parser.py:286`. `ChallengerSpec` at `tournament.py:81`. Catalog oracle `feature_catalog.py` (`_extractor_names`, `parent_features`, `under_used_features`). `_equities_scorer` `tournament_registry.py:90`; `score_round_for_challenger` `tournament.py:1171`; `ValueScorer.build_features` `backtest.py:183`. `train_challenger_model`/`build_challenger_trainer_config`/`challenger_feature_allowlist` `challenger_trainer.py:146/94/76`. Emission gate `hypothesis_to_tournament.py:_spec_kwargs_from_payload`.

**Tech Stack:** Python, pytest. Reuses `parse_and_evaluate` (no new deps).

**Flag:** `SIBYL_EQUITIES_FORMULA_CHALLENGERS` (off by default — formula additions dropped at emission, no derived-formula computation anywhere).

---

## File Structure
- **Create:** `src/sibyl/domains/equities/formula_features.py` — pointwise validator + `derived_formulas_enabled()` flag helper.
- **Modify:** `src/sibyl/domains/equities/feature_catalog.py` — `equities_formula_vocabulary()`.
- **Modify:** `src/sibyl/domains/equities/equity_feature_assembly.py` — `build_feature_row(derived_formulas=...)` block.
- **Modify:** `src/sibyl/research/tournament.py` — `ChallengerSpec.formula_features`; `score_round_for_challenger` threads it.
- **Modify:** `src/sibyl/domains/equities/challenger_trainer.py` + `trainer.py` — allowlist incl. formula names; pass `derived_formulas` to the per-row build.
- **Modify:** `src/sibyl/domains/equities/backtest.py` (`ValueScorer`) — accept + pass `derived_formulas`.
- **Modify:** `src/sibyl/research/tournament_registry.py` (`_equities_scorer`) — thread the challenger's `formula_features` to the scorer.
- **Modify:** `scripts/hypothesis_to_tournament.py` — emission gate admits validated pointwise formulas → `ChallengerSpec.formula_features`.
- **Tests:** new `tests/unit/domains/equities/test_formula_features.py`, `tests/unit/domains/equities/test_build_feature_row_formulas.py` (incl. the parity test), plus additions to the bridge/scorer test files.

---

### Task 1: Pointwise formula validator + vocabulary

**Files:** Create `src/sibyl/domains/equities/formula_features.py`; modify `feature_catalog.py`; Test `tests/unit/domains/equities/test_formula_features.py`.

- [ ] **Step 1: Read** `src/sibyl/autopilot/formula_parser.py:147-310` (the `_FUNCTIONS` dict, `_visit_Name`/`_visit_Call`, `parse_and_evaluate`) to learn how to detect which functions/identifiers a formula uses (reuse the parser's AST walk; do NOT re-implement parsing).

- [ ] **Step 2: Write failing tests** `test_formula_features.py`:

```python
from sibyl.domains.equities.formula_features import (
    POINTWISE_FUNCTIONS,
    validate_pointwise_formula,
)


def test_accepts_pointwise_over_vocabulary():
    ok, reason = validate_pointwise_formula(
        "ratio(mom_21d, mom_252d)", vocabulary={"mom_21d", "mom_252d"}
    )
    assert ok, reason


def test_rejects_temporal_function():
    ok, reason = validate_pointwise_formula(
        "rolling_mean(mom_21d, 30)", vocabulary={"mom_21d"}
    )
    assert not ok and "rolling_mean" in reason  # temporal → 1-row-collapse skew


def test_rejects_non_vocabulary_identifier():
    ok, reason = validate_pointwise_formula("ratio(close, volume)", vocabulary={"mom_21d"})
    assert not ok and ("close" in reason or "volume" in reason)


def test_rejects_unparseable():
    ok, reason = validate_pointwise_formula("__import__('os')", vocabulary={"x"})
    assert not ok


def test_rolling_in_pointwise_set_is_false():
    assert "rolling_mean" not in POINTWISE_FUNCTIONS
    assert "ratio" in POINTWISE_FUNCTIONS
```

- [ ] **Step 3: Run → FAIL.**

- [ ] **Step 4: Implement** `formula_features.py`:
  - `POINTWISE_FUNCTIONS = frozenset({"ratio", "sign", "log", "abs", "clip"})` (NOT rolling_mean/rolling_std/pct_change/z_score).
  - `validate_pointwise_formula(formula, *, vocabulary) -> tuple[bool, str]`: walk the AST via `ast.parse(formula, mode="eval")`; for each `ast.Call`, the func name must ∈ `POINTWISE_FUNCTIONS`; for each `ast.Name`, it must be a function name OR ∈ `vocabulary` (a column); any other node type (Attribute/Subscript/Lambda/Comprehension) → reject. Return `(False, reason)` on the first violation, else `(True, "")`. Catch `SyntaxError` → `(False, "unparseable")`.
  - `derived_formulas_enabled() -> bool`: `os.getenv("SIBYL_EQUITIES_FORMULA_CHALLENGERS", "") in ("1", "true", "True")`.
  - In `feature_catalog.py`: `equities_formula_vocabulary(parent_model_dir=_DEFAULT_PARENT) -> set[str]` = `set(_extractor_names()) | _gkx_names()` minus any name starting `sr_` and `{"fwd_return", "target"}`. (`_gkx_names()`: import the gkx name list from `firm_characteristics`, or derive from a fixed `gkx_` prefix scan of the parent feature_names — read `firm_characteristics.py` to find the canonical list.)

- [ ] **Step 5: Run → PASS. Commit:**
```bash
git add src/sibyl/domains/equities/formula_features.py src/sibyl/domains/equities/feature_catalog.py tests/unit/domains/equities/test_formula_features.py
git commit -m "feat(equities): pointwise formula validator + formula vocabulary (approach C-A)"
```

---

### Task 2: `build_feature_row(derived_formulas=...)` + the parity test (THE invariant)

**Files:** Modify `equity_feature_assembly.py`; Test `tests/unit/domains/equities/test_build_feature_row_formulas.py`.

- [ ] **Step 1: Read** `equity_feature_assembly.py:331-410` (the `build_feature_row` signature + early body) and `:812-839` (gkx-block + `return dict(features)`).

- [ ] **Step 2: Write the failing test** (a focused unit test that doesn't need real market data — build a `features` dict and assert the derived column):

```python
def test_derived_formula_computed_pointwise(monkeypatch):
    import sibyl.domains.equities.equity_feature_assembly as efa
    # Drive the formula block directly via a tiny helper that takes a features dict.
    # (Implementer: expose the block as `_apply_derived_formulas(features, derived_formulas)`
    #  so it is unit-testable without a full build_feature_row market-data call.)
    feats = {"mom_21d": 2.0, "mom_252d": 4.0}
    out = efa._apply_derived_formulas(feats, [("mr", "ratio(mom_21d, mom_252d)")])
    assert out["mr"] == 0.5


def test_derived_formula_none_is_noop():
    import sibyl.domains.equities.equity_feature_assembly as efa
    feats = {"a": 1.0}
    assert efa._apply_derived_formulas(dict(feats), None) == feats


def test_bad_formula_failsoft():
    import sibyl.domains.equities.equity_feature_assembly as efa
    feats = {"a": 1.0}
    out = efa._apply_derived_formulas(feats, [("bad", "ratio(missing_col, a)")])
    assert "bad" not in out  # failed formula skipped, row not crashed
```

- [ ] **Step 3: Run → FAIL.**

- [ ] **Step 4: Implement.** Add `_apply_derived_formulas(features: dict, derived_formulas: list[tuple[str, str]] | None) -> dict` near `build_feature_row`:
```python
def _apply_derived_formulas(features, derived_formulas):
    if not derived_formulas:
        return features
    import pandas as pd
    from sibyl.autopilot.formula_parser import parse_and_evaluate
    row = pd.DataFrame([features])
    for name, formula in derived_formulas:
        try:
            features[name] = float(parse_and_evaluate(formula, row).iloc[0])
        except Exception:  # noqa: BLE001 — one bad formula must not crash the row
            logger.debug("derived formula %r failed; leaving absent", name)
    return features
```
Add `derived_formulas: list[tuple[str, str]] | None = None` to `build_feature_row`'s signature; call `features = _apply_derived_formulas(features, derived_formulas)` immediately before `return dict(features)` (line ~839, after the gkx-block). Default None → unchanged.

- [ ] **Step 5: PARITY TEST (the safety gate).** Add an integration-style test that, given a fixed `features` dict, the value computed via `_apply_derived_formulas` is identical whether invoked through the train path or the score path — at minimum assert determinism + that a pointwise formula over the same inputs yields the same scalar regardless of call site. (A fuller (ticker, as_of) parity test belongs in integration; mark it `@pytest.mark.integration` if it needs real assembly.)

- [ ] **Step 6: Run → PASS; confirm `build_feature_row()` with no derived_formulas is byte-unchanged (golden test stays green — run the existing assembly tests). Commit:**
```bash
git add src/sibyl/domains/equities/equity_feature_assembly.py tests/unit/domains/equities/test_build_feature_row_formulas.py
git commit -m "feat(equities): build_feature_row derived-formulas block (shared builder = train==score invariant)"
```

---

### Task 3: `ChallengerSpec.formula_features` + train-side threading

**Files:** Modify `tournament.py` (`ChallengerSpec`), `challenger_trainer.py`, `trainer.py`; Test additions.

- [ ] **Step 1: Read** `challenger_trainer.py:65-185` (`_read_parent_features`, `challenger_feature_allowlist`, `build_challenger_trainer_config`, `train_challenger_model`) and `trainer.py` around `:823-1072` (`_build_feature_matrix` — the per-row `build_feature_row` call + the allowlist `keep_cols` at `:283`).

- [ ] **Step 2: Add `ChallengerSpec.formula_features`** (`tournament.py:81`): `formula_features: list[dict[str, str]] = field(default_factory=list)`. + a unit test that a spec round-trips it.

- [ ] **Step 3: Thread train-side.** `train_challenger_model`/`build_challenger_trainer_config` accept `formula_features`; the allowlist becomes `parent ∪ feature_additions ∪ [f["name"] for f in formula_features]`; the trainer config carries the formula list; `_build_feature_matrix` passes `derived_formulas=[(f["name"], f["formula"]) for f in formula_features]` to its `build_feature_row` call. + tests (mock; assert the formula name is in the allowlist + the trainer's per-row call receives derived_formulas).

- [ ] **Step 4: Run → PASS. Commit** `feat(equities): thread ChallengerSpec.formula_features into the challenger trainer`.

---

### Task 4: Score-side threading (the other half of the invariant)

**Files:** Modify `backtest.py` (`ValueScorer`), `tournament.py` (`score_round_for_challenger`), `tournament_registry.py` (`_equities_scorer`); Test.

- [ ] **Step 1: Read** `backtest.py:158-243` (`ValueScorer.build_features` / `predict_features`), `tournament.py:1171-1330` (`score_round_for_challenger` — where it builds the `ValueScorer` + the cohort pass), `tournament_registry.py:90-200` (`_equities_scorer` — where it reads the challenger spec + calls `score_round_for_challenger`).

- [ ] **Step 2: Thread.** `ValueScorer` accepts `derived_formulas` and passes it to its `build_feature_row` call. `score_round_for_challenger` accepts `formula_features` and constructs the `ValueScorer` with it. `_equities_scorer` reads `payload["formula_features"]` (lift it in `process_ticket` like feature_subset/additions — `tournament_round.py`) and passes it through. So the SAME formula list the trainer used reaches the scorer. + tests (mock ValueScorer; assert derived_formulas flow through; assert the materializability guard passes when the formula name is in the trained variant's features).

- [ ] **Step 3: Run → PASS. Commit** `feat(research): thread formula_features to the score path (train==score)`.

---

### Task 5: Emission gate + flag

**Files:** Modify `scripts/hypothesis_to_tournament.py`; Test additions to `test_hyp_to_tour_validator.py`.

- [ ] **Step 1:** In `_spec_kwargs_from_payload` (equities, validate_catalog path): when `derived_formulas_enabled()`, a formula-form addition `{name, formula}` whose `validate_pointwise_formula(formula, vocabulary=equities_formula_vocabulary())` passes → append `{name, formula}` to a `formula_features` list returned in the kwargs (and add `name` to the kept additions/allowlist set); a failing or non-flagged formula is dropped + logged. Bare-name additions keep the #965 under_used path unchanged.

- [ ] **Step 2: Tests** (monkeypatch the flag + vocabulary): flag on + valid pointwise formula → `formula_features` carries it; flag off → dropped; temporal/non-vocab formula → dropped even with flag on. + the no-op guard: a challenger with neither bare additions, subset, NOR formula_features → no-op skip (extend the guard to also check formula_features).

- [ ] **Step 3: Run → PASS; run `tests/unit/scripts/` for regressions. Commit** `feat(research): emission gate admits validated pointwise formula additions (flag-gated)`.

---

### Task 6: Docs + flag default

- [ ] **CHANGELOG** (Added): approach C-A — pointwise formula-expression challengers, structural train==score invariant, off by default behind `SIBYL_EQUITIES_FORMULA_CHALLENGERS`, temporal formulas deferred to Phase B.
- [ ] **ROADMAP** flywheel-finish: C-A shipped (experiment, flag-gated); B (temporal) is the remaining Phase-2.
- [ ] **CLAUDE.md** equities row: note the formula-feature path + the flag, if it fits.
- [ ] **Commit** `docs: approach C-A formula features — changelog + roadmap`.

---

## Self-Review
- **Spec coverage:** validator+vocab (T1) + the structural shared-builder block + parity (T2) + spec field & train threading (T3) + score threading (T4) + emission gate & flag (T5) + docs (T6). Temporal (Phase B), FeatureStore registration, and production-serve-parity are explicitly out of scope.
- **Invariant safety:** the formula is computed in ONE builder (`build_feature_row`) reached by both train and score → structural, not a wiring promise. Pointwise-only (no 1-row window collapse). The parity test (T2 §5) is the gate. v7 is byte-unchanged (param defaults None; flag off by default).
- **No-placeholder:** each task starts with a bounded "read the real seam" step; the grounded signatures (build_feature_row:331/839, ChallengerSpec:81, parse_and_evaluate:286) are real.

## Heavy adversarial review (after all tasks, before PR)
Per the operator's request, run a multi-lens review workflow on the full diff with these mandatory lenses: (1) **invariant** — is train==score actually guaranteed; can a formula compute differently at score (1-row vs matrix, missing column, NaN)? (2) **v7 safety** — is v7/production/live provably unaffected with the flag off; any path that computes a derived formula for a non-formula challenger? (3) **silent failure** — the per-formula fail-soft + the flag gate; (4) **leaderboard integrity** — PBO/multiple-comparison inflation from formula challengers; the per-pass budget. Verify each finding adversarially; fix before PR.

## Follow-ups
1. **Phase B (temporal formulas)** — matrix-level inject + symmetric cohort-score inject; unlocks rolling/z-score. Separate PR after A shows signal.
2. **Production-serve parity** — if a formula challenger ever clears the gate + `/promote_from_shadow`, the live `EquitiesPredictionModel.predict` path must also compute the formula (not just `ValueScorer`).
