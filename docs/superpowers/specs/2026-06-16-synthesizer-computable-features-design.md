# Synthesizer emits computable features — design (v1.1 flywheel-finish)

**Status:** approved approach **A + B** (catalog-grounded LLM + emission-time validation, plus a deterministic under-used-feature proposer). Approach **C** (formula-expressions → new trained columns) is explicitly **out of scope** / deferred.

## Problem

The autonomous research arm produces tournament challengers that can never win on merit, because their `feature_additions` arrive empty or non-materializable. Two independent leaks (grounded by the 2026-06-16 understand-phase workflow):

1. **Generation leak** — `scripts/weekly_lessons_synthesis.py:_build_synthesis_prompt` asks the LLM for `feature_additions` with **zero catalog grounding** (it lists the formula DSL but never tells the model which feature columns actually exist), and it *encourages* formula-form additions. So the LLM hallucinates names or emits prose.
2. **Materialization leak** — `scripts/hypothesis_to_tournament.py:_spec_kwargs_from_payload` calls `materialize()` with **no store/dataframe**, so 100% of formula-form additions hit the `no_store_or_data` guard and are dropped; bare names pass through **unvalidated**. The resulting `ChallengerSpec` carries `[]` or non-computable names → slice 2/3 (just shipped) trains a parent-clone → falls back to the parent baseline → byte-identical IC.

Slice 2/3 built the engine (train-on-demand for a challenger with computable additions); this feature supplies computable fuel.

## The catalog oracle (the load-bearing fact)

A feature is "computable" for an equities challenger iff it is a **named extractor column** — *not* a formula-DSL expression and *not* a `FeatureStore` entry (that registry is disjoint from the equities trainer's assembled matrix). The authoritative computable set has no single enumeration; it is the **union**:

```
catalog = set(EquitiesFeatureExtractor().feature_names())  ∪  set(models/equities_v7/feature_names.json)
```

Verified 2026-06-16: extractor = 325 names (0.16s, no data needed), v7 = 97, **union = 351**. The union is required because **26** v7 features (the `gkx_*` block + composites) are absent from the extractor literal, and the v7 json omits any catalog feature v7 pruned.

Two derived sets drive everything:
- **`parent_features`** = v7's 97 trained features → the **`feature_subset`-eligible** set (you can only ablate features the model has).
- **`under_used`** = `extractor.feature_names() − v7` = **254 features** → the **`feature_additions`-eligible** set (computable but v7 pruned; adding one is a real, testable hypothesis). Excludes pointless re-adds of features v7 already trains on.

> **Backstop, not sole guard.** Emission-time validation is *name membership* — cheap, catches hallucinations + no-op clones before a `ChallengerSpec` exists. The slice-3 score-time guard (`tournament_registry._equities_scorer`) remains the backstop for the rare under-used feature that the extractor declares but can't actually assemble at train time (absent data) → it falls back to baseline. Defense in depth, no gate loosened.

## Components

### 1. Catalog oracle — `src/sibyl/domains/equities/feature_catalog.py` (new)
- `equities_feature_catalog(parent_model_dir="models/equities_v7") -> set[str]` — the 351-name union.
- `parent_features(parent_model_dir="models/equities_v7") -> list[str]` — v7's trained features (subset-eligible). May reuse `challenger_trainer._read_parent_features`.
- `under_used_features(parent_model_dir="models/equities_v7") -> list[str]` — `extractor − v7`, deterministically ordered (the addition-eligible set; B's candidate pool).
- Pure (no data fetch), import-light, results memoized per `parent_model_dir`. Importable by the synthesizer script, the bridge, and the proposer.

### 2. Emission-time validator — `hypothesis_to_tournament.py:_spec_kwargs_from_payload` + `materialize_one`
- **Domain-gated** (equities only — other domains have no equities catalog and pass through unchanged).
- After the existing `materialize()` step: filter `feature_additions` to `∈ under_used`, and `feature_subset` to `∈ parent_features`. Log each drop (matches the file's "soft-fail and log" contract).
- In `materialize_one`: if domain == equities and **both** additions and subset are empty after filtering, **skip** the ticket as a no-op (don't register a parent-clone that can only score byte-identical IC and pollute the leaderboard). Surface a skip reason via `MaterializeOutcome`.

### 3. Prompt grounding — `weekly_lessons_synthesis.py:_build_synthesis_prompt`
- Inject two labeled lists for equities hypotheses: the **`feature_subset`-eligible** list (v7's 97) and the **`feature_additions`-eligible** list (the 254 under-used). ~351 names ≈ ~2K tokens — acceptable within the existing 30K-char lessons budget.
- Rewrite the `feature_additions` guidance: for **equities**, additions/subset MUST be drawn from these lists (no inventing names); **stop** steering toward formula-form additions (C isn't wired, so they're dropped). Keep the existing DSL guidance scoped to **non-equities** domains so cross-domain behavior is unchanged.
- Keep the existing `max_hypotheses` / ≤5-additions hard limits.

### 4. Deterministic under-used proposer (B) — `scripts/propose_underused_equities_features.py` (new)
- Computes `under_used` (254), takes a **budgeted** batch per pass (default small, e.g. 5), advancing a cursor + skipping already-proposed features so successive passes **sweep** the space (idempotent).
- For each, enqueues a well-formed HYPOTHESIS ticket (`origin="deterministic_proposer"`, `feature_additions=[feature]`, generated title + rationale) that flows through the **same bridge** (reusing the new validator; computable by construction) → `ChallengerSpec` → tournament.
- Ranking is a **knob** (default: deterministic stable order with a sweep cursor; future: rank under-used by historical univariate IC if that artifact lands). `--dry-run`, `--budget N`, `--json`. Mirrors `scripts/seed_equities_challenger.py` (#963).
- Runbook: `docs/runbooks/propose-underused-equities-features.md`.

### 5. Docs — CHANGELOG + ROADMAP (mark the autonomous-merit piece shipped; note anomaly-router arm still emits empty additions as a separate follow-up).

## Out of scope / deferred
- **C** (formula-expression → real trained column): touches the v7-faithful training hot path + the present-at-train/NaN-at-serve invariant the `gkx` block protects. Revisit only if A+B exhaust the 254 under-used features and there's evidence net-new formula alpha is needed.
- **Anomaly-router HYPOTHESIS arm** (`anomaly_router.py` drift/alpha_decay) emits empty `feature_additions` by construction (thin payload) → can never produce a winnable challenger. Documented follow-up (reclassify or give it a proposal path); not fixed here.

## Defaulted sub-decisions (from the workflow's open questions)
- **Token budget:** inject the full catalog (both labeled lists). ~2K tokens is cheap; full coverage beats a clustered subset.
- **LLM role:** kept for selection (A) *and* the deterministic proposer (B) runs alongside — not demoted to rationale-only. Two independent producers of computable challengers.
- **Per-pass budget/dedup:** proposer caps at N per pass (default 5), idempotent sweep cursor; ranking left as a documented knob.

## Testing
- Oracle: union size/shape, under_used non-empty + excludes v7, parent_features == v7 json, memoization (unit, no data).
- Validator: equities additions filtered to under_used + subset to v7 (drops a hallucinated name); both-empty → no-op skip; non-equities domain passes through unchanged.
- Prompt: includes the catalog names + the "draw from these lists" constraint; equities no longer steers to formula-form.
- Proposer: emits HYPOTHESIS tickets with `feature_additions ⊆ under_used`; budget respected; idempotent (re-run skips proposed); `--dry-run` writes nothing.
