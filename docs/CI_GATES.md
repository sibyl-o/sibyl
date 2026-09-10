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

## How a PR becomes mergeable under the action predicate

`scripts/_claude_action_predicates.py` (a PreToolUse(Bash) hook, wired via
`.claude/settings.json`) blocks `gh pr merge <N>` / `just safe-merge <N>` /
`safe-merge.sh <N>` from a Claude Code session unless the PR carries a
**structured verdict record for the exact bytes that will merge**. Prose
("panel says ok", "measured on `abc1234`") never counts — #2112 was merged
against a recorded do-not-merge verdict, and a text match on "panel" + a
7-char sha would have passed on this workflow's own fold comments.

The record is ONE PR comment (or review body) containing, on its own line:

```
PANEL-VERDICT: MERGEABLE head=<full 40-char sha>
```

Rules the hook applies (`panel_verdict_for_head`):

- Verdicts are `MERGEABLE` | `HOLD` | `BLOCK`; the sha must be the FULL
  40-hex `headRefOid` of the PR at merge time. A 7-char sha does not match.
- **The record's author must be in `SIBYL_PANEL_AUTHORS`** — a comma-separated
  allowlist of GitHub logins, checked against the record's `author.login`.
  **Unset ⇒ every record is refused** (fail CLOSED). Syntax is not identity:
  without this, any collaborator — or the very agent the hook is guarding —
  could post the line and then merge.
- **Exactly one marker per record**, as the record's FINAL non-blank line,
  OUTSIDE every ``` fence. A marker quoted inside a fenced example (this
  section has one) does not count, and two markers in one record void that
  record rather than letting the last one win.
- Records are ordered by `max(createdAt, updatedAt, submittedAt)`, so a record
  EDITED from `MERGEABLE` down to `HOLD` cannot lose to a newer forgery. Only
  records naming the CURRENT head are considered; among those the LATEST
  decides — a later `HOLD`/`BLOCK` retracts an earlier `MERGEABLE`. Verdicts
  for older heads are ignored, so every push needs a fresh record.
- Verdict and sha must be in the SAME record.
- The target must be an explicit PR number or `/pull/N` URL (a branch name or
  a bare `gh pr merge` is blocked: `gh` would resolve a different PR than the
  one checked). `--auto` is blocked (it merges a future head). `git push … &&
  gh pr merge …` in one command is blocked (the check would run on the
  pre-push head). Every merge in a chained command is checked.
- **The merge must carry exactly one `--match-head-commit <the current head>`**
  (`merge:missing_match_head`). The hook reads the head at check time and the
  merge runs later; without the pin a push in between moves the bytes out from
  under the verdict and `gh` merges them anyway. `safe-merge` takes it after
  `--`: `just safe-merge <N> -- --match-head-commit H`.
- `gh` missing / erroring / non-JSON ⇒ **BLOCK** (`merge:gh_unavailable`).
  The merge predicate is the one predicate that fails closed on its oracle.
- A BLOCK banner never prints a postable `PANEL-VERDICT:` line — that would
  hand the blocked agent the forgery recipe. It points here instead.

Workflow: the coordinator runs the panel round on head `H`, posts the record
from an allowlisted account, and the session merges with
`gh pr merge <N> --match-head-commit H`. Blocks are appended to
`~/.claude/projects/<slug>/hook_blocks.log`; bypass (deliberate, per-command)
is `SIBYL_ACTION_PREDICATES_DISABLE=1`.

**Residuals — stated, not closed.**

- The check→merge race is narrowed to the RECORD, not eliminated: a `HOLD`
  posted while `gh pr merge` is already in flight cannot be seen by a check
  that has already run. `--match-head-commit` pins the bytes, not the verdict;
  polling would not close it either.
- If the reviewer and the guarded agent share ONE GitHub account, author
  binding proves nothing. A separate reviewer account is the real fix;
  `SIBYL_PANEL_AUTHORS` only narrows *who can vouch*.
- `gh pr view --json comments` returns only the most recent ~100 comments; an
  older record is invisible and must be re-posted.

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
