# CI Gate Inventory

> Single source of truth for **which gate runs where** (DRY-7 / DRY-8, audit
> 2026-05-29). When you add a gate, add a row here and wire it into the same
> three layers below so local (`pre-commit` + `just pre-push`) stays at parity
> with CI. `just pre-push` is the local mirror — it should run every gate CI
> does (OCaml is skipped locally only when `dune` isn't installed).

Layers:
- **pre-commit** — `.pre-commit-config.yaml`, sub-second, blocks `git commit`.
- **pre-push** — `just pre-push`, ~2 min, mirrors CI before you push.
- **CI** — `.github/workflows/{ci,test}.yml`, the authoritative gate.

| Gate | What it catches | pre-commit | pre-push | CI job |
|---|---|:--:|:--:|---|
| `ruff check` / `ruff format` | lint + format | ✅ | ✅ | test.yml `lint` |
| `bandit` (SAST, baselined) | new Python security findings (GAP-7) | ✅ | ✅ | test.yml `lint` |
| `mypy` | type errors | — | ✅ (changed) | ci.yml `typecheck` |
| `pytest` unit | unit regressions | — | ✅ (changed) | ci.yml `test` (2 shards) |
| `pytest` integration | DB/schema/migration (postgres + alembic + NFL seed) | — | — | reusable `integration.yml` — ci.yml on PR (fork-gated) + nightly.yml on main tip (COR-9) |
| OCaml `dune build && dune test` | OCaml DX engine (GAP-4) | — | ✅ (if `dune`) | test.yml `ocaml` |
| `gitleaks detect` (v8.30.1 binary) | committed secrets | ✅ | — | ci.yml `secret-scan` |
| `check-cache-keys.sh` | actions/cache prefix-match bug | ✅ | ✅ | ci.yml `workflow-lint` |
| `check-action-pins.sh` | unpinned GitHub Actions | ✅ | ✅ | ci.yml `workflow-lint` |
| `check_restart_policy.py` | `Restart=on-failure` on daemon units | — | — | ci.yml `workflow-lint` |
| `check_deselect_ttl.py` | expired integration-test deselect TTLs | — | — | ci.yml `workflow-lint` |
| `check_smoke_paths.sh` | deploy smoke-test path rot (DEP-2) | ✅ | ✅ | ci.yml `workflow-lint` |
| `check_portal_api_drift.py` | OpenAPI spec ↔ FastAPI route drift | — | ✅ | test.yml `lint` |
| `check_observability_pairs.py` | write-path-only observability tables | ✅ | ✅ | test.yml `lint` |
| `check_test_api_drift.py` | stale `monkeypatch.setattr` targets | ✅ | ✅ | test.yml `lint` |
| `check_innerhtml_escapes.py` | unescaped `${...}` → innerHTML XSS | — | ✅ | test.yml `lint` |
| `check_panes_against_routes.py` | portal `/api/...` URLs with no route | ✅ | ✅ | test.yml `lint` |
| `check_migration_safety.py` | destructive alembic ops w/o `# SAFETY:` | — | ✅ | test.yml `lint` |
| `sibyl config validate --strict` | TOML config schema | ✅ | ✅ | test.yml `config-validate` |
| `check-deploy-extras.sh` | deploy.conf ↔ pyproject prod extras drift | — | — | test.yml `config-validate` |
| `sibyl audit pipeline` | 36+ code/config drift checks | — | — | test.yml `config-validate` |
| candidate-backtest verdict | NO_GO/BACKTEST_FAILED model promotion (GAP-3) | — | — | candidate-backtest.yml |

Nightly-only (advisory, not a merge gate): full unit suite, coverage, integration (main tip — COR-9),
(`pytest-cov`, GAP-5), `pip-audit` (COR-8), runner roll-call, stale-TODO,
cache GC (`gh_cache_gc.sh`, PERF-1).

## Baselines (retrofit lints — gate only *new* findings)
- bandit: the 60 pre-existing src/ findings fall into 7 pervasively-false-
  positive rule classes, suppressed via `skips` in `[tool.bandit]` (pyproject)
  rather than a `-b` baseline file — the baseline matching proved
  non-deterministic across CI runners (passed one run, failed the next on
  identical src). Tighten a specific benign line later with inline `# nosec`.
- `scripts/check_innerhtml_escapes.baseline.txt` — grandfathered innerHTML sinks.
- `.gitleaks-baseline.json` — 10 pre-existing historical findings audited
  false-positive (fake API keys in test fixtures / docs / planning memos; real
  creds are env-sourced, never committed). The full-history CI scan surfaced
  them; pre-commit's staged-only mode never did. Regenerate after triage:
  `gitleaks detect --source . --config .gitleaks.toml --redact --report-path .gitleaks-baseline.json`
