# Session Handoff — 2026-05-31 (CI/CD audit + git-guard consolidation)

Mac-side session: a full audit of the GitHub Actions CI/CD pipeline (72 findings, all fixed) followed by consolidation of the local git-discipline guard system. Closed with a 9-layer `/sync` documentation pass. Prior handoff archived at `handoff/_archive/session_handoff_2026-05-17_festina-empty-scores.md`.

> The intervening sessions (05-18 → 05-30) did not write a Serena handoff; their per-session detail lives in the home auto-memory index `~/.claude/projects/-Users-dro-rice-sibyl/memory/MEMORY.md`. Most relevant: dashboard audit closeouts (05-22/24/25), the paper-P&L SoT audit + ADR-013 (formerly ADR-009; 05-30, PR #501 NOT merged), the OCaml/R integration roadmap (05-29, ADR-007 + PR #456/#457), and the GEPA prompt-optimizer harness (`src/sibyl/optim/`).

## What landed this session

### CI/CD audit — 72 findings, all fixed
- **Composite action** `.github/actions/setup-sibyl-venv/action.yml` — collapses the repeated venv-bootstrap across jobs. Later set `enable-cache: false` + dropped the `.venv` GitHub-cache entry (PERF-1): the 10GB per-repo GitHub cache cap is a platform constant and unraisable, so venv + dune caches now live on **gmk's local 1TB disk** via `UV_CACHE_DIR` (warm `uv sync` = 0.84s).
- **SEC-1** — fork-PR + pwn-request gates on the self-hosted runners; `gitleaks` is now a hard binary gate; `bandit` switched from a non-deterministic `-b baseline` to `[tool.bandit] skips` for 7 false-positive rule classes (baseline drifted across runners).
- **Integration extracted** to a reusable `on: workflow_call` workflow — `.github/workflows/integration.yml` (PR #486), `uses:`-invoked from `ci.yml`. **COR-9 caveat (verified live):** integration runs PR-only, so it misses the squash-merge SHA on `main` — a guard-message reword (#493) slipped a regression past it; fixed in #500. A nightly integration run on `main` is the deferred follow-up.
- Test shards pinned with `-p no:randomly` where single-class-fold / reseed flakes were biting (pytest-randomly reshuffles + reseeds global np.random).

### Git-guard consolidation (PR #493 + #500)
- Retired `branch-guard` + `enter-guard` → **PreToolUse-only**, branch-agnostic model. `scripts/_claude_git_pretool.sh` Rule 1b now blocks **all** main-checkout git mutation (`add|reset|commit|merge|rebase|stash|cherry-pick`) regardless of branch — main-checkout detection via `git rev-parse --git-dir == --git-common-dir`. Escape: `SIBYL_ALLOW_MAIN_GIT=1`.
- `scripts/retire_legacy_guards.sh` (idempotent jq) removes the two legacy registrations from `~/.claude/settings.json` + archives the scripts — **operator runs this after `main` pulls #493.**
- `scripts/test-session-guards.sh` — hermetic (unsets escape vars at top), 26 cases, wired into CI workflow-lint + `just pre-push`. #500 updated `tests/integration/scripts/test_session_guard.py` to branch-agnostic wording + a hermetic autouse fixture.
- **Trap learned:** `SIBYL_SESSION_GUARD_DISABLE=1` had leaked process-wide, silently muting *all* guards for the whole session. Made the disable LOUD (`session_start_assert.sh`) + tests hermetic. It is runtime-only (no config file) — **operator must clear it from the launch env.**

### Doc sync (PR #507, merged `08d5b99c`)
9-layer `/sync`: refreshed stale stats across 15 living docs (py src 967→1037, OCaml 202→214, deploy units →400, model registry →134, crypto features 170→214, exchanges →7, equities XGBoost→LightGBM, MLB v1→v2) + a SESSION_LOG entry + `core/project_overview` memory. Docs-only → CI `paths-ignore` skips it.

## Open / deferred
- **PR #501** (paper-P&L SoT fixes + `sibyl paper reconcile`) — NOT merged; phases 2-7 + ADR-013 (formerly ADR-009) event-log cure deferred. See `project_paper_pnl_audit_2026-05-30`.
- **COR-9 nightly integration on `main`** — the structural gap that let #493's regression through; still a follow-up.
- OCaml/R roadmap remaining threads: A2 serve daemon, B1 warm R worker, Thread C R-stats, D2-D4 (ADRs 008/009 TBD).

## Operator action items (Mac → gmk)
1. After `main` pulls #493: run `scripts/retire_legacy_guards.sh` on this Mac.
2. Clear `SIBYL_SESSION_GUARD_DISABLE` from the shell/launch env (it's runtime-only).
3. gmk: `git pull` in `/home/sibyl/sibyl`; the CI cache dirs now expect `UV_CACHE_DIR` on local disk (no action if runners already export it).
