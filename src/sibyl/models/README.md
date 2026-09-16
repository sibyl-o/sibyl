# Model Registry

Tracks every trained model (identity, status, metrics, feature importance, tags)
with a pluggable JSON-or-PostgreSQL backend. Also ships the per-model feature
schema contract and the JSON↔PG drift / revalidation tooling.

## Components

| Module | Purpose |
|--------|---------|
| `registry.py` | `ModelRegistry` (register/get/list/promote/deprecate, `get_production`, `get_shadow_production`, `compare`) + `ModelEntry` dataclass + `VALID_STATUSES`. JSON or PG backend; includes `scan_models_dir` rebuild and per-domain scanners. |
| `feature_schema.py` | `FeatureSchema` / `FeatureSpec` dataclasses + writer/reader for the per-model `feature_schema.json` (ordered feature names, dtype, nullable). Lets `predict()` validate inputs against the trained contract. |
| `registry_diff.py` | Diffs the JSON file against the `model_registry` PG table to surface stale-registry drift (e.g. a model deprecated in one but live in the other). |
| `revalidations.py` | Persists model revalidation verdicts (`PASS`/`WARN`/`HALT`) to the PG-only `model_revalidations` table (migration 018) — the audit trail of revalidation runs. |

## Notes

- Backend is selected by `SIBYL_REGISTRY_BACKEND` (default `json`); passing an
  explicit `path=` forces JSON. Per ADR-011, gmk prod runs `pg` — PostgreSQL is
  the source of truth and `models/registry.json` is gitignored/regenerated.
- Initial backfill is one-shot via `scripts/migrate_json_to_pg.py`; no continuous
  JSON↔PG sync runs afterward (hence `registry_diff.py`).
- The `dl_expert` tag on `ModelEntry` is load-bearing: ADR-005 §5 counts
  tagged entries to gate the DirichletStacker re-enable / deep-hedger NN / PPO RL.
- `revalidations.py` is PG-only (no JSON branch).

`runtime_artifacts.py` provides bounded daemon-load attestation. The NFL adapter
snapshots only its enumerated XGBoost, feature, calibration, schema and PSI inputs,
records their exact-byte SHA256 values (including optional-file absences), and
loads the same private snapshot. Unknown files/classes, implicit fallback paths,
previously loaded objects and failed optional loads refuse complete evidence.
The real DomainRegistry lazy load owns the snapshot until unload. Registry labels
are recorded as requested identity; they do not substitute for artifact contents.
