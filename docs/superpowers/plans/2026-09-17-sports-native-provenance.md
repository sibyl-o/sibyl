# Sports Native Provenance Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans for inline execution. Parent provides independent review and composed verification.

**Goal:** Bind sports native extraction implementation/configuration/resources to newly evaluated artifacts while preserving explicitly unverified legacy serving.

**Architecture:** Capture the actual loaded extraction profile before workers run, freeze resources per extractor, and carry its digest through held-out evidence and version2 manifests. Runtime verifies the actual extractor against that profile. Source-file evidence is separate from loaded callable identity.

**Tech Stack:** Python code-object inspection, SHA256/JSON, immutable mappings, existing XGBoost serializers and pytest.

**Spec:** `docs/superpowers/specs/2026-09-17-sports-native-provenance.md`

## Global constraints

No production training, DB/network, deployment or promotion. New native fixtures use temporary zero-tree artifacts. Existing hermetic synthetic-fitting regression tests remain authorized verification. Preserve legacy static serving with explicit unverified metadata. Keep bundle atomic publication open. Root handles composed full verification/publication.

## Task1: Captured loaded profile and immutable resource

Files: create `src/sibyl/domains/shared/sports_native_provenance.py`; modify MLB `features/park.py` and `features/extractor.py`; tests `tests/unit/domains/shared/test_sports_native_provenance.py`.

- [x] Add failing actual native park regression using `capture_native_profile('mlb').new_extractor()`: editing package path/cache must not change frozen features; independent snapshots must not share state.
- [x] Add failed capture/validation cases for mutated code/default/constant/helper binding, effective config and malformed resource. Assert `NativeProvenanceError`, never a successful unknown digest.
- [x] Implement `NativeProfile.contract`, `.new_extractor(db=None)`, `.assert_current()`, capture/load/save helpers and fixed inventory. Fingerprint actual code recursively, excluding only location metadata and documented dynamic data/cache state.
- [x] Run focused native tests and record red/green evidence.

## Task2: Evidence/artifact/runtime integration

Files: shared `sports_artifacts.py`, `sports_validation.py`; three domain `model.py`; `autopilot/sports_promotion.py`.

- [x] Add zero-tree version2 bundle regressions for actual factory lazy loading, compatible native features, incompatible profiles, legacy status, malformed profile, old extractor clearing.
- [x] Extend `write_sports_artifact(..., native_profile=...)` to require captured profile consistency for version2 and bundle exact resources. Without profile it writes explicitly legacy version1 for existing offline callers.
- [x] Extend validation evidence with native digest; `read_validation(..., require_native=True)` requires current-compatible candidate proof, while historical reads check integrity only.
- [x] Bind runtime model native extractor at successful load and validate before/after actual extraction; include native metadata in successful result. Any incompatible verified profile fails load or abstains.
- [x] Require native evidence for candidate promotion, preserving incumbent historical comparisons.

## Task3: Trainer boundary and full focused verification

Files: NFL/MLB/NHL `trainer.py`; native tests; audit `docs/audits/2026-09-17-sports-native-provenance.md`.

- [x] Add actual extraction tests with fixture DB/data and no fitted models: profile captured before worker creation, profile survives feature pruning, changed implementation/resources cannot be retrospectively blessed at save.
- [x] Capture profile before batch workers, create workers via `.new_extractor(self.db)`, assert unchanged after extraction/before validation/save, pass same profile into evidence and artifact writer.
- [x] Run affected native/artifact/validation/model/trainer/promotion modules, Ruff and mypy; avoid unrelated old-base Python tests.
- [x] Record scope/remaining limits and red/green results; freeze commit for parent's independent review, no push.

## Freeze checkpoint

Implementation and focused checks complete; parent independent review and composed full verification remain pending. No push. See `docs/audits/2026-09-17-sports-native-provenance.md`.
