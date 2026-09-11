# CI/CD hardening — 13 items across 5 PRs

## Context

The 2026-05-15/16 audit cycle exposed a recurring pattern of avoidable CI failures:
4 PRs (#74, #88, #118, #120) all chased variations of the same cache-prefix-match
bug; 2 PRs (#88, #120) chased the same `ocaml-base-compiler.5.1.1` yank; ~5 sessions
re-ran failed shards waiting for flake settling; the `/deploy` skill silently
stripped `mcp` + `psycopg2-binary` and broke `openclaw-healthcheck` +
`sibyl-daily-digest` (recovered in this session).

The `ci-cd-pipeline-agent` produced a punch-list audit; user picked all 10
quick wins **plus** the 3 tier-2 items (C1 integration in CI, B2 nfl_trainer
flake fix, F4 nightly catch-up). Goal: ship in 4–5 medium PRs grouped by
surface area, so each is reviewable in one sitting.

Reconnaissance findings (from 2 Explore agents):

- **Cache audit refresh**: The 3 venv caches (ci.yml:70, :96, :175) lack the
  `--` separator but ARE safe because `-dev-` (or `-dev-dashboard-`) sits
  between `runner.name-` and the rest, differing from `-2-` at the first byte.
  Fixing for style/consistency only. Mypy / opam / dune-build already have
  `--`. **No cache step has `id:`** — needed for D3 cache-hit guards.
- **F1 branch protection**: Repo is private at GitHub Free → `gh api` returns
  403 on protection rules. F1 has to be manual UI verification, not scripted.
- **B2 nfl_trainer flake**: Tests ARE already seeded
  (`RandomState(7)` / `RandomState(123)`) AND have forced class balance
  (lines 164-165, 229-230). Flake source is deeper: XGBoost's `_check_data`
  is called on a downstream slice (CV fold or feature transform) that drops
  below 2 classes despite fixture work. **Investigation required before fix.**
- **B3 weekly_lessons flake**: Does NOT use `anthropic` SDK — uses
  `subprocess.run(["claude", "--print", ...])`. Fix is mocking the subprocess
  call, not blocking network. `pytest-socket` still useful as a guard for
  other tests.
- **Pre-commit config**: already has ruff + gitleaks + custom `validate-config`
  hook — A1 + A2 lints fit the same pattern cleanly.
- **Integration tests**: 615 collected across 33 files marked
  `@pytest.mark.integration`, default-deselected in `pyproject.toml:135`.
  11 need postgres, **0 need OCaml**. `tests/integration/cross_runtime/`
  doesn't exist (so C2 would require scaffolding — deferred).
- **`scripts/check-deploy-extras.sh`** exists and is the correct shape to
  reuse for F7 wiring into `config-validate`.
- **Post-receive hook** (`deploy/post-receive`) does NOT check CI green before
  deploying — confirms F5.

User decisions on scope:
- **5 medium PRs** by surface (not micro-PRs, not mega-PRs)
- **C1 sysadmin step**: operator gave sudo password — I'll `ssh gmk` and run
  the `usermod -aG docker sibyl` myself on all 8 runners as part of PR 4.

## Approach

Five PRs in dependency order (each independently mergeable, but execution
order minimizes rebases):

```
        ┌────────────────────────────────────────────────────────┐
        │  PR 1: Workflow housekeeping (D4 D5 F2 G7)             │
        │  - Top-of-file edits, ~30 min                          │
        └────────────────────────────────────────────────────────┘
                              │
                              ▼
        ┌────────────────────────────────────────────────────────┐
        │  PR 2: CI defense lints + runtime hardening            │
        │       (A1 A2 A3 A4 A5 D3)                              │
        │  - Biggest PR; new scripts + composite action +        │
        │    every cache step gets id: + cache-hit guard         │
        └────────────────────────────────────────────────────────┘
                              │
                              ▼
        ┌────────────────────────────────────────────────────────┐
        │  PR 3: Anti-flake (B2 B3)                              │
        │  - Test-side fixes; investigation needed for B2        │
        └────────────────────────────────────────────────────────┘
                              │
                              ▼
        ┌────────────────────────────────────────────────────────┐
        │  PR 4: Integration tests in CI (C1)                    │
        │  - Sysadmin (usermod) + new integration job            │
        └────────────────────────────────────────────────────────┘
                              │
                              ▼
        ┌────────────────────────────────────────────────────────┐
        │  PR 5: Nightly + operational hygiene (F4 F5 F7 E1-E6)  │
        │  - Largest scope; runner-health timers + nightly       │
        │    workflow + deploy-hook CI gate                      │
        └────────────────────────────────────────────────────────┘
```

---

## PR 1 — Workflow housekeeping

### Items

- **D4** Add `concurrency: { group: <workflow>-${{ github.ref }}, cancel-in-progress: true }` at the top of both workflows. Kills duplicate runs on push-storm.
- **D5** Delete the duplicate `lint:` job. `ci.yml:61-85` runs `src/` only; `test.yml:10-27` runs `src/ tests/` — keep the broader one in `test.yml`, delete from `ci.yml`.
- **F2** Add `paths-ignore: ['docs/**', '**/*.md', 'data/audit_findings_*.md']` to both `on: push` and `on: pull_request` triggers. Saves ~6 runs/week of doc-only changes.
- **G7** Add top-level `permissions: contents: read` to both workflows. `secret-scan` already elevates per-job; everything else stays least-privilege.

### Critical files

- `/Users/dro/rice/sibyl/.github/workflows/ci.yml` (lines 1-7 top; lines 61-85 delete)
- `/Users/dro/rice/sibyl/.github/workflows/test.yml` (lines 1-7 top)

### Verification

1. Push a doc-only commit → CI should NOT trigger.
2. Push twice in quick succession → second run cancels first.
3. Lint still runs (now once, from `test.yml`) and catches a deliberate format violation.

### Effort

**Small** — ~30 min. All edits are top-of-file or single-block deletions.

---

## PR 2 — CI defense lints + runtime hardening

### Items

- **A1** `scripts/check-cache-keys.sh` — fails CI on any `restore-keys:` entry containing `${{ runner.name }}-` not followed by `--` (or end-of-line preceded by an unambiguous suffix like `-dev-` / `-{hash}-`). Wired as pre-commit hook + new `workflow-lint:` CI job.
- **A2** `scripts/check-action-pins.sh` — fails CI on any `uses:` line lacking a SHA pin comment (`# v<N>` after the SHA). Also pins Python version: add `python-version: "3.13"` to every `setup-uv` use.
- **A3** New composite action `.github/actions/clean-runner-tmp/action.yml`:
  ```
  rm -f /tmp/gitleaks*.tmp /tmp/uv-*.lock /tmp/pytest-of-sibyl-* /tmp/sibyl-dx/* /var/tmp/sibyl-* 2>/dev/null || true
  ```
  Invoked at the top of every job (right after `actions/checkout`).
- **A4** Per-runner `UV_CACHE_DIR` (mirror the OPAMROOT fix in test.yml:64-65): every job using `setup-uv` exports `UV_CACHE_DIR=${{ runner.temp }}/uv-cache-${{ runner.name }}` via `$GITHUB_ENV`.
- **A5** `echo "" > "$GITHUB_ENV"` as part of `clean-runner-tmp` composite — prevents env-var bleed between jobs on the same runner.
- **D3** Add `id: <name>-cache` to every `actions/cache@v4` step; wrap each follow-on `uv sync` in `if: steps.<id>.outputs.cache-hit != 'true'`. Same for `opam install ... --deps-only` (test.yml).
- **Cache style consistency**: bring the 3 venv caches (ci.yml:70, :96, :175) into line with mypy/opam/dune by adding `--` separator. Style-only since they're already safe due to interposed suffix, but locks the rule.

### Critical files

- New: `/Users/dro/rice/sibyl/scripts/check-cache-keys.sh`
- New: `/Users/dro/rice/sibyl/scripts/check-action-pins.sh`
- New: `/Users/dro/rice/sibyl/.github/actions/clean-runner-tmp/action.yml`
- Modified: `/Users/dro/rice/sibyl/.github/workflows/ci.yml` (every job + new `workflow-lint:` job)
- Modified: `/Users/dro/rice/sibyl/.github/workflows/test.yml` (every job)
- Modified: `/Users/dro/rice/sibyl/.pre-commit-config.yaml` (2 new hook entries — mirror the existing `validate-config` local hook pattern)

### Reuse

- Pre-commit local-hook pattern from `validate-config` (already there) — exact template for A1 + A2.
- Composite action shape from any GitHub examples; no Sibyl-internal precedent yet.
- The `--` separator convention from `ocaml/sibyl_dx.opam` cache work (PR #118).

### Verification

1. `./scripts/check-cache-keys.sh` against current main → exit 0.
2. Reintroduce a bad pattern in a throwaway branch → exit 1 with clear error.
3. `./scripts/check-action-pins.sh` against current main → exit 0.
4. Re-introduce `uses: actions/checkout@v4` without SHA pin → exit 1.
5. Push a no-op commit → cache-hit on every step → `uv sync` skipped → CI wall-clock drops ~30s per job.
6. `gh pr view <new-PR>` → all checks pass including new `workflow-lint:`.

### Effort

**Medium-Big** — ~1.5-2 hours. Touches every cache step in both workflows (~10 sites). Risk of typo in the `if:` guards.

---

## PR 3 — Anti-flake (B2 + B3)

### Items

- **B2** `tests/unit/domains/nfl/test_trainer.py::TestTrainPipeline::test_train_returns_metrics` + `test_train_produces_5_artifacts` flake: investigate WHY XGBoost `_check_data` complains despite seeded fixtures + forced class-balance at lines 164-165 / 229-230. Likely a CV split inside `trainer._fit_with_early_stopping` (`src/sibyl/domains/nfl/trainer.py:744-758`) producing single-class folds. Two-part fix:
  1. Add an informative pre-fit guard in `_fit_with_early_stopping` that raises `RuntimeError("Training requires >=2 classes; got {classes}")` BEFORE XGBoost throws its vague error. Catches the prod-risk class too.
  2. Widen the fixture's class-balance forcing — force balance on the CV folds, not just the val set.
- **B3** `tests/unit/scripts/test_weekly_lessons_synthesis.py` flake: the script uses `subprocess.run(["claude", "--print", ...])` (NOT the anthropic SDK). The flake is the Claude CLI hanging in CI. Fix: mock `subprocess.run` for the `_call_llm` path in a fixture; never invoke the real CLI from unit tests.
- **Add `pytest-socket>=0.7` + `pytest-rerunfailures>=14`** to `[project.optional-dependencies] dev` in `pyproject.toml`. Add `--disable-socket --allow-unix-socket` to `[tool.pytest.ini_options] addopts` so any other unit test that tries network gets a clear error.

### Critical files

- `/Users/dro/rice/sibyl/tests/unit/domains/nfl/test_trainer.py` (lines 153-175, 222-241 — fixture work)
- `/Users/dro/rice/sibyl/src/sibyl/domains/nfl/trainer.py` (lines 744-758 — pre-fit guard)
- `/Users/dro/rice/sibyl/tests/unit/scripts/test_weekly_lessons_synthesis.py` (lines 209-236 — mock subprocess)
- `/Users/dro/rice/sibyl/pyproject.toml` (`[project.optional-dependencies] dev`, line 102-120; `[tool.pytest.ini_options] addopts`, line 135)

### Verification

1. `for i in {1..50}; do uv run pytest tests/unit/domains/nfl/test_trainer.py::TestTrainPipeline -q -p no:randomly --seed=$i; done` → all 50 pass (no flake).
2. `uv run pytest tests/unit/scripts/test_weekly_lessons_synthesis.py -q` with no `claude` binary on `PATH` → still passes.
3. Run a deliberately-network-touching unit test → fails with `pytest-socket: forbidden network call`.
4. Existing tests that legitimately need network (none in unit suite, but integration does) → skip via `@pytest.mark.enable_socket` if needed.

### Effort

**Medium** — ~1-2 hours, depending on how deep the nfl_trainer investigation goes.

---

## PR 4 — Integration tests in CI (C1)

### Sysadmin prerequisite

- `ssh gmk` and run `echo ' ' | sudo -S usermod -aG docker sibyl` (operator gave password).
- Restart all 8 runner services: `for n in '' -2 -3 -4 -5 -6 -7 -8; do systemctl --user restart "gh-runner${n}.service" 2>/dev/null; done` (or system-scope equivalent depending on how they're enrolled).
- Verify: `ssh gmk 'id sibyl | grep docker && docker ps >/dev/null && echo OK'`.

### Items

- **C1** new `integration:` job in `ci.yml`:
  - `runs-on: self-hosted`
  - `services: postgres:15` block (or alternative: `--network host` + use the existing `sibyl-db-1` container; decide at impl time based on docker-group propagation latency).
  - `if: github.event_name == 'pull_request'` AND `!contains(github.event.head_commit.message, '[skip-int]')` to gate
  - Runs `uv run pytest tests/integration -m integration -n 2 --maxfail=5`
  - Reuses cache patterns from PR 2 (per-runner UV_CACHE_DIR etc.)
- Document the docker-group requirement in `deploy/README.md` so future runner enrollments don't regress.

### Critical files

- `/Users/dro/rice/sibyl/.github/workflows/ci.yml` (new job after `test:`)
- `/Users/dro/rice/sibyl/deploy/README.md` (new "Runner prerequisites" section)
- `/Users/dro/rice/sibyl/pyproject.toml` (line 135 — `addopts` keeps `-m 'not integration'` for unit shards but integration job overrides via `-m integration`)

### Verification

1. Open a draft PR → integration job runs, postgres service container comes up, 615 integration tests collect and execute.
2. Add `[skip-int]` to commit message → integration job skips with clear "skipped" annotation.
3. On main push → integration job DOES NOT run (PR-only gate).
4. Force a failing integration test → CI red, dashboard panel surfaces it (post-PR #118 the Failed Units widget catches systemd failures too).

### Effort

**Medium** — ~1 hour for the workflow + 15 min sysadmin. Risk: docker-group propagation requires runner restart; if the user-scope vs system-scope of the runner service is unclear, may need to log out / log back in.

---

## PR 5 — Nightly + operational hygiene (F4 F5 F7 E1-E6)

### Items

- **F4** New `.github/workflows/nightly.yml`:
  - `schedule: cron: '0 7 * * *'` (07:00 UTC = 3 AM ET)
  - `workflow_dispatch:` for manual trigger
  - Jobs:
    - `full-suite`: `pytest tests/ -m 'not integration' --cov=src/sibyl --cov-report=xml`
    - `integration`: `pytest tests/integration -m integration` (depends on PR 4's docker-group fix)
    - `pip-audit`: `uv run pip-audit --strict --requirement uv.lock` (add `pip-audit` to dev extra)
    - `report`: combines coverage, posts results to sticky GitHub Issue (open/close cycle)
- **F5** Edit `deploy/post-receive` to gate restart on CI green:
  ```bash
  conclusion=$(gh run list --branch=main --commit="$(git rev-parse HEAD)" --json conclusion -L 1 --jq '.[0].conclusion')
  if [ "$conclusion" != "success" ]; then
      echo "REFUSING TO DEPLOY: CI conclusion=$conclusion. Override with FORCE_DEPLOY=1"
      [ "${FORCE_DEPLOY:-}" = "1" ] || exit 1
  fi
  ```
- **F7** Wire `scripts/check-deploy-extras.sh` into the `config-validate:` job in `test.yml`. One-line addition.
- **E1** Disk monitor — new `deploy/systemd-user/runner-health.{service,timer}`:
  - Script: `df -h / /tmp /home && du -sh /home/sibyl/.opam-* /home/sibyl/.cache/uv-*`
  - Timer: weekly
  - Webhook on >80% utilization (reuse existing webhook lib `scripts/lib/telegram_notify.sh`)
- **E2** Zombie sweep — `scripts/zombie_check.sh` (exists) wrapped as `runner-zombie-check.{service,timer}`, fires every 6h.
- **E3** Opam doctor — new `opam-maintenance.{service,timer}`: weekly `opam admin check && opam clean --all-switches --unused`.
- **E4** Pool capacity probe — new `runner-roll-call:` job in nightly workflow that runs `echo $RUNNER_NAME` on `runs-on: self-hosted`; output shows which of 8 runners responded.
- **E5** Auto-cleanup `_work/` — add `with: { clean: true }` to all `actions/checkout` (already default but explicit). Plus periodic `find /home/sibyl/gh-runner-*/_work -mindepth 2 -maxdepth 2 -type d -mtime +14 -exec rm -rf {} +` in a cleanup timer.
- **E6** (skip for now — needs dashboard endpoint work, defer to follow-up).

### Critical files

- New: `/Users/dro/rice/sibyl/.github/workflows/nightly.yml`
- Modified: `/Users/dro/rice/sibyl/deploy/post-receive`
- Modified: `/Users/dro/rice/sibyl/.github/workflows/test.yml` (config-validate job — wire check-deploy-extras.sh)
- New: `/Users/dro/rice/sibyl/deploy/systemd-user/runner-health.{service,timer}`
- New: `/Users/dro/rice/sibyl/deploy/systemd-user/runner-zombie-check.{service,timer}`
- New: `/Users/dro/rice/sibyl/deploy/systemd-user/opam-maintenance.{service,timer}`
- New: `/Users/dro/rice/sibyl/scripts/runner_disk_check.sh`
- Modified: `/Users/dro/rice/sibyl/pyproject.toml` (add `pip-audit` to dev extra)

### Reuse

- `scripts/zombie_check.sh` already exists.
- `scripts/lib/telegram_notify.sh` already exists (used by `openclaw_healthcheck.sh`).
- Sticky-issue pattern: GitHub Actions has well-known recipes (use `gh issue list --label nightly-report --state open` + `gh issue close/create`).

### Verification

1. Wait for next 07:00 UTC OR `gh workflow run nightly.yml --ref main`. Sticky issue updates with results.
2. Force a red push to main and trigger post-receive → restart blocked; export `FORCE_DEPLOY=1` for override path.
3. After deploy of timer units: `systemctl --user list-timers --no-pager | grep -E 'runner-(health|zombie)|opam-maintenance'` shows all three armed.
4. `runner-roll-call:` job in nightly returns 8 distinct `$RUNNER_NAME` values (or alerts on missing runners).

### Effort

**Big** — ~2-3 hours. Lots of pieces; biggest pieces are the nightly workflow report logic and the runner-health systemd units.

---

## Per-item TODO list (13 items, mapped to PRs)

| # | Item | PR | Effort | Status |
|---|---|---|---|---|
| 1 | D4 concurrency cancel-in-progress | PR 1 | Small | pending |
| 2 | D5 delete duplicate lint job | PR 1 | Small | pending |
| 3 | F2 paths-ignore for docs | PR 1 | Small | pending |
| 4 | G7 permissions: contents: read default | PR 1 | Small | pending |
| 5 | A1 check-cache-keys.sh lint | PR 2 | Small | pending |
| 6 | A2 check-action-pins.sh + Python version pin | PR 2 | Small | pending |
| 7 | A3 clean-runner-tmp composite action | PR 2 | Small | pending |
| 8 | A4 per-runner UV_CACHE_DIR | PR 2 | Small | pending |
| 9 | A5 reset $GITHUB_ENV between jobs (bundled w/ A3) | PR 2 | Small | pending |
| 10 | D3 cache-hit guards on uv sync / opam install | PR 2 | Medium | pending |
| 11 | B2 nfl_trainer flake fix + trainer guard | PR 3 | Medium | pending |
| 12 | B3 mock subprocess in weekly_lessons + pytest-socket | PR 3 | Small | pending |
| 13 | C1 integration tests in CI + docker-group sysadmin | PR 4 | Medium | pending |
| 14 | F4 nightly workflow (full + integration + coverage + pip-audit) | PR 5 | Medium | pending |
| 15 | F5 deploy hook CI-green gate | PR 5 | Small | pending |
| 16 | F7 wire check-deploy-extras.sh into config-validate | PR 5 | Small | pending |
| 17 | E1 runner disk monitor timer | PR 5 | Small | pending |
| 18 | E2 runner zombie sweep timer | PR 5 | Small | pending |
| 19 | E3 weekly opam doctor timer | PR 5 | Small | pending |
| 20 | E4 runner roll-call sentinel job | PR 5 | Small | pending |
| 21 | E5 _work/ cleanup + checkout clean | PR 5 | Small | pending |
| 22 | F1 manual branch protection UI verification | (manual) | Small | pending |

(F1 isn't in any PR — repo is Free-tier private so `gh api` returns 403; user
verifies in the GitHub UI that ocaml + config-validate + secret-scan are
listed under Settings → Branches → main → "Require status checks to pass".)

## Cross-cutting verification

After all 5 PRs ship:

1. Cache-key lint catches a deliberate regression (`scripts/check-cache-keys.sh` returns non-zero).
2. Push of doc-only commit → CI count = 0.
3. Push twice fast → only second matrix runs to completion.
4. Force-trip the nfl_trainer test 50× → all pass.
5. PR opens → integration job runs and reports against postgres.
6. 07:00 UTC nightly → sticky issue updates.
7. Red push to main → deploy hook refuses, requires `FORCE_DEPLOY=1`.
8. `journalctl --user -u runner-health.service` shows hourly probe output.

## What this plan deliberately does NOT include

- **C2 cross-runtime tests in CI**: the `tests/integration/cross_runtime/` directory doesn't exist yet. Creating it + scaffolding the first test is a separate ~2h effort. Defer to follow-up.
- **B1 alpha_decay_watcher flake**: already fixed in PR #94. Mentioned in the audit for completeness; nothing to do here.
- **G5 multi-Python matrix**: project targets 3.13 only. Skip.
- **D6 mypy explicit stubs**: a multi-day cleanup project. Defer.
- **D7 fallback to ubuntu-latest**: adds maintenance burden; skip unless self-hosted pool starts to saturate.
- **E6 runner dashboard endpoint**: depends on monitoring/ work; defer to follow-up.
