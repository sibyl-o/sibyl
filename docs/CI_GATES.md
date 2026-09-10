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
| `mypy` | type errors | — | ✅ (changed) | ci.yml `typecheck` |
| `pytest` unit | unit regressions | — | ✅ (changed) | ci.yml `test` (2 shards) |
| `pytest` integration | DB/schema/migration (postgres + alembic + NFL seed) | — | — | reusable `integration.yml` — ci.yml on PR (fork-gated) + nightly.yml on main tip (COR-9) |
| OCaml `dune build && dune test` | OCaml DX engine (GAP-4) | — | ✅ (if `dune`) | test.yml `ocaml` |
| `gitleaks detect` (v8.30.1 binary) | committed secrets | — | — | secret-canary.yml `gitleaks-scan` (weekly, main only, ubuntu-latest) |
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
| `gen_module_map.py --check` | `docs/MODULE_MAP.md` (generated module map) stale vs `src/sibyl/` + `deploy/systemd*/` | — | ✅ | test.yml `lint` |
| `sibyl config validate --strict` | TOML config schema | ✅ | ✅ | test.yml `config-validate` |
| `check-deploy-extras.sh` | deploy.conf ↔ pyproject prod extras drift | — | — | test.yml `config-validate` |
| `sibyl audit pipeline` | 36+ code/config drift checks | — | — | test.yml `config-validate` |
| candidate-backtest verdict | NO_GO/BACKTEST_FAILED model promotion (GAP-3) | — | — | candidate-backtest.yml |

Nightly-only (advisory, not a merge gate): full unit suite, coverage, integration (main tip — COR-9),
(`pytest-cov`, GAP-5), `pip-audit` (COR-8), runner roll-call, stale-TODO,
cache GC (`gh_cache_gc.sh`, PERF-1).

## Baselines (retrofit lints — gate only *new* findings)
- bandit: no longer a gate (see "Relaxed 2026-08-06" below). The dependency and
  `[tool.bandit]` config are retained for ad-hoc runs. The 60 pre-existing src/
  findings fall into 7 pervasively-false-positive rule classes, suppressed via
  `skips` there rather than a `-b` baseline file — baseline matching proved
  non-deterministic across CI runners (passed one run, failed the next on
  identical src).
- `scripts/check_innerhtml_escapes.baseline.txt` — grandfathered innerHTML sinks.
- `.gitleaks-baseline.json` — 10 pre-existing historical findings audited
  false-positive (fake API keys in test fixtures / docs / planning memos; real
  creds are env-sourced, never committed). The full-history CI scan surfaced
  them; pre-commit's staged-only mode never did. Regenerate after triage:
  `gitleaks detect --source . --config .gitleaks.toml --redact --report-path .gitleaks-baseline.json`

## Relaxed 2026-08-06 — single-operator private repo

Enforcement was inverted against track record. **bandit** (SAST, no recorded
catch in this repo) was the *hardest* gate — pre-commit + pre-push + a step
inside test.yml's `lint`, a REQUIRED check, so a finding blocked every merge.
**gitleaks** — the only secret control here with a real catch (the #1435
CryptoCompare key) — was advisory and gated nothing, despite a step literally
named "gates merges". Dependabot was separately producing ~35 PRs/60d, churning
`uv.lock` (a known gmk pull-blocker) for what is a *version-update* feed, not a
security control.

| Control | Was | Now | Restore by |
|---|---|---|---|
| bandit SAST | pre-commit + pre-push + test.yml `lint` (**required**) | not run | re-add the step to test.yml `lint`, plus the `.pre-commit-config.yaml` hook and the `justfile` line |
| gitleaks | pre-commit hook + ci.yml `secret-scan` on every PR | weekly, main only | re-add the `secret-scan` job to ci.yml |
| Secret Canary | daily cron + every push to main | weekly cron only — **still paged** | cadence in secret-canary.yml `schedule:` |
| Dependabot | weekly, limits 5 / 10 | monthly, limits 3 / 5 | `.github/dependabot.yml` |

Unchanged: GitHub-side secret scanning, push protection and code scanning were
already **disabled** on this repo, so nothing was turned off there. Dependabot
*security* alerts stay enabled (0 open at time of change). A genuine weekly
canary/gitleaks finding still reaches the operator via GitHub's own
scheduled-workflow-failure email.
