# Model Registry

Tracks every trained model (identity, status, metrics, feature importance, tags)
with a pluggable JSON-or-PostgreSQL backend. Also ships the per-model feature
schema contract and the JSON↔PG drift / revalidation tooling.

## Components

| Module | Purpose |
|--------|---------|
| `registry.py` | `ModelRegistry` (register/get/list/promote/deprecate, `get_production`, `get_shadow_production`, `compare`, `register_counted`, `transition`/`transitions`) + `ModelEntry` dataclass + `VALID_STATUSES`. JSON or PG backend; includes `scan_models_dir` rebuild and per-domain scanners. `register_counted(entry, lock_key=, admit=)` (RSI PR-4 #2343) is INSERT-only: it never updates an existing id and raises `ValueError` instead. It runs read → `admit` check → insert as ONE step. On PG that step takes `pg_advisory_xact_lock` and uses `ON CONFLICT DO NOTHING`. On JSON there is no lock, and the guarantee is the single-writer systemd deployment. It is how a trial budget (the weather family's 12 θ, `research/weather_predictor.py`) is counted and written without a race. `transition(model_id, version=, expected=, to=, require_tier_empty=, by=, reason=, then=)` (RSI S3a-1 #2428) is the CONDITIONAL tier move: unlike `promote` it never touches another row, and it writes only while the row is still `expected` at `version` (and, with `require_tier_empty`, no row of the domain holds `to`), logging the move to `model_registry_transitions` in the same transaction. Migration 072's partial unique indexes hold one `paper_active` per domain and one weather `shadow_production`. Returns False when a precondition fails or a concurrent claimant wins; an outage RAISES. `then(cur)` (PG only) commits a side effect with the move or not at all; the JSON backend refuses it and is best effort. Callers: the weather flip to shadow and the single-look canary. |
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
