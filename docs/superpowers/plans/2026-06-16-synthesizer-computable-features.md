# Synthesizer emits computable features (A + B) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:subagent-driven-development. Steps use checkbox syntax.

**Goal:** Make the equities autonomous research arm emit COMPUTABLE feature proposals (so live `hyp-*` challengers exercise the slice-2/3 train-on-demand path instead of scoring the byte-identical parent), via (A) a catalog-grounded synthesizer prompt + emission-time validator and (B) a deterministic under-used-feature proposer.

**Architecture:** A shared catalog oracle (`feature_catalog.py`) exposes the computable universe. The synthesizer prompt is grounded in it; the hypothesis→tournament bridge validates against it at emission; a deterministic proposer sweeps under-used features into well-formed HYPOTHESIS tickets. Spec: `docs/superpowers/specs/2026-06-16-synthesizer-computable-features-design.md`.

**Verified facts (2026-06-16):** `EquitiesFeatureExtractor().feature_names()` → 325 names, 0.16s, no data needed. v7 `feature_names.json` → 97. **Union = 351** (26 v7-only `gkx_*`/composites absent from the extractor literal → union required). **under_used = extractor − v7 = 254** (addition-eligible). Import: `from sibyl.domains.equities.extractor import EquitiesFeatureExtractor`.

**Tech Stack:** Python, pytest. No new deps.

---

## File Structure
- **Create:** `src/sibyl/domains/equities/feature_catalog.py` — the oracle (T1).
- **Modify:** `scripts/hypothesis_to_tournament.py` — emission-time validator in `_spec_kwargs_from_payload` + no-op skip in `materialize_one` (T2).
- **Modify:** `scripts/weekly_lessons_synthesis.py` — catalog-grounded prompt in `_build_synthesis_prompt` (T3).
- **Create:** `scripts/propose_underused_equities_features.py` — deterministic proposer (T4).
- **Create:** `tests/unit/domains/equities/test_feature_catalog.py`, `tests/unit/scripts/test_hyp_to_tour_validator.py`, `tests/unit/scripts/test_weekly_synthesis_catalog.py`, `tests/unit/scripts/test_propose_underused.py`.
- **Create:** `docs/runbooks/propose-underused-equities-features.md`. **Modify:** `CHANGELOG.md`, `docs/ROADMAP.md`.

---

### Task 1: Catalog oracle

**Files:** Create `src/sibyl/domains/equities/feature_catalog.py`; Test `tests/unit/domains/equities/test_feature_catalog.py`.

- [ ] **Step 1: Read** `src/sibyl/domains/equities/challenger_trainer.py:65-91` (`_read_parent_features` + `challenger_feature_allowlist`) to reuse the parent-json read and match style.

- [ ] **Step 2: Write the failing test** `tests/unit/domains/equities/test_feature_catalog.py`:

```python
"""Equities computable-feature catalog oracle."""
from __future__ import annotations

import json

from sibyl.domains.equities.feature_catalog import (
    equities_feature_catalog,
    parent_features,
    under_used_features,
)


def test_catalog_is_union_of_extractor_and_parent(tmp_path):
    parent = tmp_path / "equities_v7"
    parent.mkdir()
    (parent / "feature_names.json").write_text(json.dumps(["momentum_252d", "gkx_beta", "made_up_v7_only"]))
    cat = equities_feature_catalog(parent_model_dir=str(parent))
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor
    ext = set(EquitiesFeatureExtractor().feature_names())
    assert cat == ext | {"momentum_252d", "gkx_beta", "made_up_v7_only"}
    assert "made_up_v7_only" in cat          # v7-only names are included (the gkx_* case)
    assert len(cat) > 300                      # real extractor catalog is ~325


def test_parent_features_is_the_v7_json(tmp_path):
    parent = tmp_path / "equities_v7"
    parent.mkdir()
    (parent / "feature_names.json").write_text(json.dumps(["a", "b", "c"]))
    assert parent_features(parent_model_dir=str(parent)) == ["a", "b", "c"]


def test_under_used_excludes_parent_and_is_extractor_only(tmp_path):
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor
    ext = list(EquitiesFeatureExtractor().feature_names())
    parent = tmp_path / "equities_v7"
    parent.mkdir()
    # parent = first 5 extractor features + one v7-only name
    (parent / "feature_names.json").write_text(json.dumps(ext[:5] + ["gkx_only_in_v7"]))
    uu = under_used_features(parent_model_dir=str(parent))
    assert set(uu) == set(ext) - set(ext[:5])   # extractor minus parent
    assert "gkx_only_in_v7" not in uu            # v7-only is not "addable"
    assert all(f not in ext[:5] for f in uu)     # excludes parent features
    assert uu == sorted(uu)                      # deterministic order
```

- [ ] **Step 3: Run → FAIL** (`unset VIRTUAL_ENV && uv sync --extra dev >/dev/null 2>&1; .venv/bin/python -m pytest tests/unit/domains/equities/test_feature_catalog.py -v`).

- [ ] **Step 4: Implement** `src/sibyl/domains/equities/feature_catalog.py`:

```python
"""Computable-feature catalog oracle for equities tournament challengers.

A feature is "computable" for an equities challenger iff it is a NAMED extractor
column (not a formula-DSL expression, not a FeatureStore entry — that registry is
disjoint from the trainer's assembled matrix). The authoritative set has no single
enumeration, so it is the UNION of the extractor's declared names and the parent
model's trained feature_names.json (which carries the gkx_*/composite names the
extractor literal omits). Used to ground the synthesizer prompt, validate
hypotheses at emission, and seed the deterministic proposer. Pure + memoized; no
data fetch (verified: extractor.feature_names() is ~0.16s).
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

_DEFAULT_PARENT = "models/equities_v7"


def parent_features(parent_model_dir: str = _DEFAULT_PARENT) -> list[str]:
    """The parent model's trained feature names (feature_subset-eligible)."""
    path = Path(parent_model_dir) / "feature_names.json"
    return list(json.loads(path.read_text()))


@lru_cache(maxsize=8)
def _extractor_names() -> tuple[str, ...]:
    from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

    return tuple(EquitiesFeatureExtractor().feature_names())


def equities_feature_catalog(parent_model_dir: str = _DEFAULT_PARENT) -> set[str]:
    """The computable universe: extractor names UNION the parent's trained names."""
    return set(_extractor_names()) | set(parent_features(parent_model_dir))


def under_used_features(parent_model_dir: str = _DEFAULT_PARENT) -> list[str]:
    """Extractor columns the parent did NOT train on (feature_additions-eligible).

    Deterministically ordered so the proposer's sweep is reproducible.
    """
    parent = set(parent_features(parent_model_dir))
    return sorted(f for f in _extractor_names() if f not in parent)
```

- [ ] **Step 5: Run → PASS. Commit** (controller commits — subagent commit is hook-blocked):
```bash
git add src/sibyl/domains/equities/feature_catalog.py tests/unit/domains/equities/test_feature_catalog.py
git commit -m "feat(equities): computable-feature catalog oracle (extractor ∪ v7)"
```

---

### Task 2: Emission-time validator (the materialization-leak fix)

**Files:** Modify `scripts/hypothesis_to_tournament.py`; Test `tests/unit/scripts/test_hyp_to_tour_validator.py`.

- [ ] **Step 1: Read** `scripts/hypothesis_to_tournament.py:187-300` (`_spec_kwargs_from_payload` AND `materialize_one` — find where the `ChallengerSpec` is built and where a skip/`MaterializeOutcome` is returned). Note `_spec_kwargs_from_payload` is loaded in tests via importlib (scripts not on suite sys.path — mirror `tests/unit/scripts/test_seed_equities_challenger.py`'s `_load_module`, and register in `sys.modules` before exec — the module defines dataclasses).

- [ ] **Step 2: Write failing tests** `tests/unit/scripts/test_hyp_to_tour_validator.py`:

```python
"""Emission-time catalog validation in the hypothesis->tournament bridge."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _load():
    root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "hypothesis_to_tournament", root / "scripts" / "hypothesis_to_tournament.py"
    )
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m


def test_equities_additions_filtered_to_under_used(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "under_used_features", lambda *a, **k: ["real_underused"], raising=True)
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["v7_feat"], raising=True)
    kw = mod._spec_kwargs_from_payload(
        {"feature_additions": ["real_underused", "HALLUCINATED"], "feature_subset": ["v7_feat", "NOT_V7"]},
        challenger_name="c", source_ticket_id=1, domain="equities", materialize_formulas=False,
    )
    assert kw["feature_additions"] == ["real_underused"]   # hallucination dropped
    assert kw["feature_subset"] == ["v7_feat"]             # non-v7 dropped


def test_non_equities_passes_through(monkeypatch):
    mod = _load()
    # crypto: no equities-catalog filtering
    kw = mod._spec_kwargs_from_payload(
        {"feature_additions": ["whatever"], "feature_subset": ["x"]},
        challenger_name="c", source_ticket_id=1, domain="crypto", materialize_formulas=False,
    )
    assert kw["feature_additions"] == ["whatever"]


def test_both_empty_after_filter_is_skippable(monkeypatch):
    """A challenger with no computable additions and no valid subset must be
    skippable as a no-op (it can only score the byte-identical parent)."""
    mod = _load()
    monkeypatch.setattr(mod, "under_used_features", lambda *a, **k: ["real_underused"], raising=True)
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["v7_feat"], raising=True)
    kw = mod._spec_kwargs_from_payload(
        {"feature_additions": ["HALLUCINATED"], "feature_subset": []},
        challenger_name="c", source_ticket_id=1, domain="equities", materialize_formulas=False,
    )
    assert kw["feature_additions"] == []
    assert not kw["feature_subset"]
    # the no-op signal: materialize_one skips when both are empty for equities (see Step 4b)
```

- [ ] **Step 3: Run → FAIL.**

- [ ] **Step 4a: Implement the filter** in `_spec_kwargs_from_payload`. Add a module-level import `from sibyl.domains.equities.feature_catalog import parent_features, under_used_features` (so tests can monkeypatch the module symbols). After the existing `materialize()` block, before the `return`:

```python
    # Emission-time catalog validation (equities only): an additions challenger
    # can only beat v7 if its features are actually computable. Filter to the
    # real catalog so hallucinated / non-materializable names never reach a
    # ChallengerSpec (cheaper than the slice-3 score-time fallback, and keeps the
    # leaderboard free of parent-clones). Other domains have no equities catalog
    # and pass through unchanged.
    if domain == "equities":
        try:
            allowed_add = set(under_used_features(parent_model_id and f"models/{parent_model_id}" or "models/equities_v7"))
            allowed_sub = set(parent_features(f"models/{parent_model_id}"))
            kept_add = [f for f in feature_additions if f in allowed_add]
            for f in feature_additions:
                if f not in allowed_add:
                    logger.info("hyp→tour: dropped non-catalog feature_addition %s", f)
            feature_additions = kept_add
            if feature_subset is not None:
                kept_sub = [f for f in feature_subset if f in allowed_sub]
                for f in feature_subset:
                    if f not in allowed_sub:
                        logger.info("hyp→tour: dropped non-v7 feature_subset %s", f)
                feature_subset = kept_sub
        except Exception as exc:  # noqa: BLE001 — validation must not crash the flow
            logger.warning("hyp→tour: catalog validation error, using unvalidated list: %s", exc)
```

(Note `parent_model_id` is set earlier in the function from `_DEFAULT_PARENT_MODEL_BY_DOMAIN`; use it for the model dir. Confirm the exact var name when you read the function.)

- [ ] **Step 4b: Implement the no-op skip** in `materialize_one`. Read how it currently builds the spec + returns a skip `MaterializeOutcome`. Add: for `domain == "equities"`, after computing `spec_kwargs`, if `not spec_kwargs["feature_additions"]` and `not spec_kwargs["feature_subset"]`, return a skip outcome (reason e.g. `"no_computable_features"`) instead of registering a parent-clone challenger. Match the existing skip-outcome construction exactly.

- [ ] **Step 5: Run → PASS; run `tests/unit/scripts/ -q`. Commit:**
```bash
git add scripts/hypothesis_to_tournament.py tests/unit/scripts/test_hyp_to_tour_validator.py
git commit -m "feat(research): emission-time catalog validation in hyp→tour bridge (drop non-computable, skip no-op clones)"
```

---

### Task 3: Catalog-grounded synthesizer prompt (the generation-leak fix)

**Files:** Modify `scripts/weekly_lessons_synthesis.py`; Test `tests/unit/scripts/test_weekly_synthesis_catalog.py`.

- [ ] **Step 1:** `_build_synthesis_prompt` is at `scripts/weekly_lessons_synthesis.py:94-184` (already read). The `feature_additions` guidance is L129-160; it currently says bare names must exist "in FeatureStore" and steers toward formula-form. The fix injects the real catalog + corrects the guidance for equities.

- [ ] **Step 2: Write failing test** `tests/unit/scripts/test_weekly_synthesis_catalog.py`:

```python
"""The synthesizer prompt is grounded in the real equities catalog."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _load():
    root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "weekly_lessons_synthesis", root / "scripts" / "weekly_lessons_synthesis.py"
    )
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m


def test_prompt_lists_real_catalog_and_constrains(monkeypatch):
    mod = _load()
    monkeypatch.setattr(mod, "parent_features", lambda *a, **k: ["v7_alpha", "v7_beta"], raising=True)
    monkeypatch.setattr(mod, "under_used_features", lambda *a, **k: ["addable_one", "addable_two"], raising=True)
    p = mod._build_synthesis_prompt([], {}, max_hypotheses=3)
    # the addable + subset-eligible names appear verbatim
    assert "addable_one" in p and "v7_alpha" in p
    # equities additions/subset are constrained to the lists (no inventing)
    assert "must be drawn from" in p.lower() or "only from" in p.lower()
```

- [ ] **Step 3: Run → FAIL.**

- [ ] **Step 4: Implement.** Add a module-level import `from sibyl.domains.equities.feature_catalog import parent_features, under_used_features`. In `_build_synthesis_prompt`, build (fail-soft) two name lists and inject a labeled EQUITIES block into the f-string, e.g. before the `Hard limits:` section:

```python
    try:
        _v7 = parent_features()
        _addable = under_used_features()
    except Exception:  # noqa: BLE001 — prompt grounding is best-effort
        _v7, _addable = [], []
    equities_catalog_block = ""
    if _v7 and _addable:
        equities_catalog_block = (
            "\nEQUITIES FEATURE CATALOG (hypotheses with domain=equities MUST draw "
            "feature_additions ONLY from the ADDABLE list and feature_subset ONLY "
            "from the V7 list — do NOT invent names, and for equities do NOT use "
            "formula-form objects, they are dropped):\n"
            f"- ADDABLE (feature_additions-eligible, {len(_addable)}): {', '.join(_addable)}\n"
            f"- V7 (feature_subset-eligible, {len(_v7)}): {', '.join(_v7)}\n"
        )
```

Insert `{equities_catalog_block}` into the returned f-string (e.g. right after the DSL/identifier guidance, before `Hard limits:`). Leave the existing DSL guidance for non-equities domains intact.

- [ ] **Step 5: Run → PASS; `tests/unit/scripts/ -q`. Commit:**
```bash
git add scripts/weekly_lessons_synthesis.py tests/unit/scripts/test_weekly_synthesis_catalog.py
git commit -m "feat(research): ground synthesizer prompt in the real equities catalog (stop hallucinated/formula additions)"
```

---

### Task 4: Deterministic under-used proposer (B)

**Files:** Create `scripts/propose_underused_equities_features.py`; Test `tests/unit/scripts/test_propose_underused.py`; Runbook.

- [ ] **Step 1: Read** `scripts/seed_equities_challenger.py` (#963) and `scripts/hypothesis_to_tournament.py` for the HYPOTHESIS-ticket enqueue pattern (the ResearchQueue enqueue + payload shape). Mirror them.

- [ ] **Step 2: Write the proposer.** It must: (a) compute `under_used_features()`; (b) take `--budget N` (default 5) features as a deterministic **sweep** — skip features already proposed (idempotent: check existing tournament challengers / a small state file or existing HYPOTHESIS tickets for the same feature), advancing through the 254; (c) for each, enqueue a HYPOTHESIS ticket `{origin: "deterministic_proposer", domain: "equities", title: f"add-{feature}", rationale: "...", feature_additions: [feature], feature_subset: None}`; (d) `--dry-run` prints the batch + writes nothing; (e) `--json` machine output. Keep ranking a documented knob (default: the `under_used_features()` sorted order + a cursor). Make the proposal logic a **pure function** `select_underused_batch(under_used, already_proposed, budget) -> list[str]` so it's unit-testable without the queue.

- [ ] **Step 3: Write the unit test** `tests/unit/scripts/test_propose_underused.py` (load via importlib): `select_underused_batch` returns ≤budget, skips already-proposed, is deterministic, and never returns a parent/used feature; `--dry-run` does not enqueue. Inject the under_used list + a fake queue; do not touch real data.

- [ ] **Step 4: Run → PASS; lint.** Runbook `docs/runbooks/propose-underused-equities-features.md` (how to run on gmk, idempotency, the honest scope: each is a real "re-include a pruned feature" hypothesis the tournament will train+score).

- [ ] **Step 5: Commit:**
```bash
git add scripts/propose_underused_equities_features.py tests/unit/scripts/test_propose_underused.py docs/runbooks/propose-underused-equities-features.md
git commit -m "feat(research): deterministic under-used-feature proposer (sweeps the 254 v7-pruned features into computable challengers)"
```

---

### Task 5: Docs

- [ ] **CHANGELOG** Unreleased/Added: the autonomous research arm now emits computable feature proposals (catalog-grounded prompt + emission-time validation + deterministic under-used proposer) — closes the byte-identical-IC failure so `hyp-*` challengers actually exercise slice-2/3 train-on-demand. Note the anomaly-router arm still emits empty additions (separate follow-up).
- [ ] **ROADMAP** flywheel-finish: mark "synthesizer emits computable features" shipped; the autonomous merit-promotion loop now closes end-to-end (synthesizer/proposer → computable challenger → train-on-demand → leaderboard → auto-promote-to-shadow). Remaining follow-up: anomaly-router arm + (deferred) approach C formula features.
- [ ] **Commit:** `git add CHANGELOG.md docs/ROADMAP.md && git commit -m "docs: synthesizer computable-features — changelog + roadmap"`.

---

## Self-Review
- **Spec coverage:** oracle (T1) + materialization-leak fix (T2) + generation-leak fix (T3) + deterministic proposer B (T4) + docs (T5). C and the anomaly-router arm are explicitly out of scope (deferred, documented).
- **No-placeholder:** every task starts with a bounded "read the real seam" step; the validator/prompt edits monkeypatch module-level symbols, so the plan imports `parent_features`/`under_used_features` at module scope in both scripts (stable patch targets). importlib loaders register in `sys.modules` before exec (scripts define dataclasses) — the slice-2/3 lesson.
- **Safety:** every new path is fail-soft (validation/prompt-grounding errors log + fall back to prior behavior, never crash the weekly synthesizer or the bridge). No production gate touched; the slice-3 score-time guard remains the backstop. Domain-gated so only equities is affected.

## Follow-ups
1. **Anomaly-router HYPOTHESIS arm** (`anomaly_router.py` drift/alpha_decay) emits empty `feature_additions` by construction → reclassify or give it a proposal path.
2. **Approach C** (formula-expression → real trained column) — only if the 254 under-used features are exhausted and net-new formula alpha is wanted; touches the v7-faithful training hot path.
3. **Proposer ranking** — replace the stable-order sweep with historical-univariate-IC ranking if/when that artifact exists.
