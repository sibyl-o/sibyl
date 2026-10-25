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
| `pytest` unit | unit regressions | — | ✅ (changed) | ci.yml `test` (2 shards, `TZ=America/New_York` — pinned 2026-09-11 to DECLARE the clock they already inherited from gmk) |
| `pytest` (time-basis selection) under `TZ=UTC` | a civil day that is right on one calendar and wrong on the other. The self-hosted runners inherit gmk's `America/New_York` (re-verified 2026-09-16 — `timedatectl` reports `America/New_York (EDT, -0400)`; the live process environment of all eight **user-scope** `gh-runner*` services carries no `TZ`; and, decisively, neither does the environment of a job step caught mid-run, where `date +%Z` is `EDT` and `time.tzname` is `('EST','EDT')`. Same-named units in **system** scope exist and are dead — read the scope that owns the PID), so CI, production and the operator's Mac are all Eastern — an **Eastern**-basis day that keeps its instant but resolves it through the *ambient* zone agrees with every machine here and is invisible to both required shards. Demonstrated 2026-09-16: with `KillSwitch._day_key` resolving only its `KALSHI_ET` branch through `.astimezone()`, `test (domains)` and `test (non-domains)` are 9797/0 and 24638/0 green under Eastern while this leg reds 7 under UTC. (The blunter `_date.today()` regression is NOT invisible — it reds 12 tests on the Eastern shards, because it throws away the instant too.) ADR-029 | — | — (this host is already ET, so a local run IS the `test` clock, not this one) | ci.yml `tz-utc` — ⚠️ **runs but does NOT gate yet**, see below |
| `select_tz_sensitive_tests.py --check` | the `tz-utc` file selection collapsing (it is grep-derived, so it rots by SHRINKING) or dropping an anchor file | — | ✅ | ci.yml `workflow-lint` |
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
| `check_civil_day_basis.py` | civil days derived without naming a calendar (ADR-029); ratchet over `scripts/civil_baseline.txt` | — | ✅ | test.yml `lint` |
| `check_spread_sign_convention.py` | NFL code grading nflverse `games.spread_close` (positive = home favored) with the sportsbook cover rule, `margin + line`: until 2026-10-25 the NFL backtest did, and graded v2's 2025 regular season 73.9% ATS instead of 48.3%. Eleven rules: six port nfl-analytics' hook, five cover Sibyl's own names (the three shapes it shipped, plus the same rule with operands reversed or written as a comparison); scoped to NFL code by path (`nfl` at the start of a path word); one physical line at a time, so data flow and formatter-split expressions pass it; `sign-ok: <reason>` marks a deliberate line, including the correct lines it is known to flag (the script's FALSE POSITIVES, not exhaustive) | ✅ | ✅ | test.yml `lint` |
| `check_day_basis_declared.py` | an OCaml DX book whose config declares no `risk.day_basis` (ADR-029, #2182). Resolves the config each unit's `ExecStart` ACTUALLY names and prints the path it read, so a config twin cannot pass it | — | ✅ | test.yml `lint` |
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

### ⚠️ `tz-utc` runs but is not yet a required context — OPERATOR ACTION

Branch protection on `main` requires exactly these six contexts, read again
2026-09-16 and unchanged:

```
$ gh api repos/sibyl-o/sibyl/branches/main/protection \
      --jq '.required_status_checks.contexts'
["lint","typecheck","config-validate","ocaml",
 "test (domains, tests/unit/domains)",
 "test (non-domains, tests/unit --ignore=tests/unit/domains)"]
```

`tz-utc` is not among them, so today a RED `tz-utc` does not block a merge.
Adding the job to `ci.yml` cannot change that — required contexts live in
branch-protection settings, which a PR cannot edit. Until an operator adds
`tz-utc` to that list the second clock is **advisory**: it will show its red on
the PR page and nothing will stop anyone merging past it, which is the exact
shape that gets a leg ignored and then deleted.

Deliberately left as an operator action rather than silently assumed: the job
needs a few runs of observed cost on the shared NucBox before it is made
blocking. Do not describe this leg as gating until that list contains it.

**Observed cost, so the operator has a number.** Run `34696826667` (gmk-nucbox,
2026-09-12) — the only full run of this job to date — took **4m21s** wall,
against **7m10s** and **33m25s** for the two gating `test` shards. The leg is
about a tenth of the pool time the shards already spend; the `tz` matrix
dimension it was written instead of would have doubled them. Contention on this
box is real (checks have been cancelled at ~`timeout-minutes` with no assertion
in the log), which is the argument for a scoped selection and against a second
full suite — not an argument against the leg.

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

  **Where to set it.** The hook is spawned by the Claude Code harness, not by a
  login shell, so it reads whatever environment the harness hands it. Three
  places work, and they do NOT have the same strength against the agent this
  gate exists to guard:

  1. **Export it from the shell profile that launches `claude`** — the
     high-assurance path. A child process cannot rewrite its parent's
     environment, so a guarded agent cannot widen the allowlist it is being
     judged by. Prefer this whenever the gate is load-bearing.

  2. **`.claude/settings.local.json`, under the top-level `"env"` key** — the
     operator-convenience path, and where this machine sets it. Same harness
     merge as `settings.json` below, but the file is gitignored (`.gitignore`
     line 11), so the value stays on the machine whose operator vouches and the
     repo keeps shipping the allowlist unset.

     ```json
     { "env": { "SIBYL_PANEL_AUTHORS": "<reviewer-github-login>" } }
     ```

     Gitignored means `git worktree add` cannot materialise it, so
     `scripts/new-claude-session.sh` **copies** this file into each new worktree
     (never over an existing one, and never into a worktree whose own
     `.gitignore` does not ignore the path) — without that, every
     one-worktree-per-session merge would block on an unset allowlist.

     **Residual, stated not closed:** this file is writable by the agent and
     read by no test, so an agent that edits it widens its own allowlist with no
     tracked diff and no CI signal — weaker than option 1 on exactly the property
     the allowlist is for. Option 3 is at least visible in a diff and pinned
     unset by a test. Use option 1 if that matters on your machine.

  3. `.claude/settings.json`, under the **top-level `"env"` key** — the settings
     reference describes `env` as "Set environment variables for every session
     and its subprocesses", and the env-vars page adds "Claude Code writes each
     `env` entry into the process environment, replacing the value inherited from
     the shell". Confirmed against Claude Code 2.1.265. **Committing a value here
     is the wrong move** — see the next paragraph, and note that
     `test_t11_the_repo_ships_the_allowlist_unset` fails when you do.

  **This repo ships it UNSET, deliberately** — a value committed here would vouch
  for whoever it named on every machine that checks the repo out, and the whole
  point of the allowlist is that the guarded agent cannot widen it. So the first
  merge on a fresh clone blocks until an operator sets it. That is the intended
  failure mode, not a bug; the block banner names the variable and points here.

  **The ops dashboard's merge button and the ChatOps consumer read the same
  variable from their own environment** (PR-S: both merge through
  `monitoring/merge_gate.gated_merge`, which judges the record with this same
  `panel_verdict_for_head`). None of the three places above reaches them: the
  `sibyl-dashboard` user unit gets its environment from
  `EnvironmentFile=/etc/sibyl/env`, and the consumer's cron line sources that file.
  Set it there and restart the dashboard; until then both refuse every merge,
  naming the file.
- **Exactly one marker per record**, as the record's FINAL non-blank line,
  OUTSIDE every ``` fence. A marker quoted inside a fenced example (this
  section has one) does not count, and two markers in one record void that
  record rather than letting the last one win.
- Records are ordered by **`createdAt`**. Only records naming the CURRENT head
  are considered; among those the LATEST decides — a later `HOLD`/`BLOCK`
  retracts an earlier `MERGEABLE`. Verdicts for older heads are ignored, so every
  push needs a fresh record.
- **A record `gh` reports as EDITED does not count.** This used to read
  "ordered by `max(createdAt, updatedAt, submittedAt)`, so a record EDITED from
  `MERGEABLE` down to `HOLD` cannot lose to a newer forgery". The oracle returns
  none of those extra keys — `gh pr view <N> --json comments --jq
  '.comments[0]|keys'` gives `author authorAssociation body createdAt id
  includesCreatedEdit isMinimized minimizedReason reactionGroups url
  viewerDidAuthor`, and `--json lastEditedAt` errors `Unknown JSON field:
  "lastEditedAt"`. So the ordering was `createdAt` all along and the guarantee
  was unbacked. What gh DOES return is `includesCreatedEdit`, a boolean: an
  edited record can be **distrusted** even though it cannot be **ordered**, so it
  is skipped (and the block reason counts it as `N skipped as edited`).
  Consequence for the coordinator: **do not edit a verdict record — post a new
  one.** An edit makes it stop counting, in the safe direction.
- Post the record as a **comment**, not a review. `gh` gives a review body
  `submittedAt` and no `createdAt`, so a review sorts with an empty key, i.e. as
  the earliest record. (No PR in this repo has a review to measure against, so
  that key list is unverified — which is exactly why the comment path is the
  documented one.)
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
- A `gh api` **write** to a `pulls/<N>/merge` path (`-X`/`--method`
  `PUT`/`PATCH`/`POST`) is blocked as `merge:rest_api` — the same irreversible
  action by another route, and one that carries no head to pin. A bare
  `gh api …/merge` **GET** only asks whether a PR is merged and is not blocked.
- `gh` missing / erroring / non-JSON ⇒ **BLOCK** (`merge:gh_unavailable`).
  The merge predicate is the one predicate that fails closed on its oracle.
- A BLOCK banner never prints a postable `PANEL-VERDICT:` line — that would
  hand the blocked agent the forgery recipe. It points here instead.

**Scope: this gate covers the CLI path, and says so.** The banner used to tell
the blocked agent "#2112 was merged against a recorded do-not-merge verdict;
this predicate makes that impossible" — printed at the exact moment the agent is
motivated to look for another route, and false. It now reads "blocks the CLI
path". A merge performed through an **MCP server** or the **GitHub web UI** never
reaches a PreToolUse(Bash) hook and is **not blocked**. Those surfaces are an
accepted residual, listed below with the others.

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
- **Non-`gh` merge surfaces are outside this hook.** A merge issued through an
  MCP server, or clicked in the GitHub web UI, is not a Bash tool call and no
  PreToolUse hook sees it. The predicate blocks `gh pr merge`, `just safe-merge`,
  `safe-merge.sh`, and a `gh api` write to `pulls/<N>/merge` — that is the whole
  of its reach.
- **A heredoc whose body is the program is ungated.** `ssh gmk bash <<EOF …
  systemctl stop x … EOF` blanks as data, because heredoc bodies are blanked
  before matching (a rule that exists to stop `cat <<EOF … gh pr merge …` from
  false-blocking). Terminated or not, the body is invisible to every predicate.
  Write the remote command as an argument (`ssh gmk 'systemctl …'`) to keep it
  gated.
- **The subagent fail-open is keyed on `isSidechain`, unverified against a real
  capture.** The field is real and is `false` on every main-loop transcript on
  this machine (20 of 20 files), but no sidechain transcript exists here to
  sample, so the fixture is a *reconstruction* and the detector has never fired.
  A real capture during a `Task` run is still owed. Meanwhile a transcript that
  holds no tool calls at all fails OPEN on its own (`empty_transcript`), so a
  world where the marker is absent degrades to a fail-open rather than to a hard
  block on a delegation.

### The hook telemetry log

Every hook row in `~/.claude/projects/<slug>/hook_blocks.log` is one JSON object
with the SAME five keys — `ts`, `hook`, `predicate`, `command`, `outcome` —
where `outcome` is one of `blocked` / `fail_open` / `ok`. The SessionStart
heartbeat carries those five (with `command: ""`) plus a sixth, `source`; it is
`{hook: "session_guards", predicate: "session:loaded", outcome: "ok"}` and it
fires on `startup|resume`, **not** on a compaction — a compaction is not a new
session, and the re-injection it triggers is its own evidence. It is one row per
EVENT, not per session: a session resumed five times writes five rows, so
anything counting rows as sessions over-counts. `#2170`'s harvester allowlists
`outcome == "blocked"`, so a heartbeat is classified as not-a-block.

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
