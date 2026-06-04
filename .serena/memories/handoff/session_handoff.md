# Session Handoff — 2026-06-04 (autonomous-dev hardening + /sync)

Mac-side session. Hardened the autonomous-dev / dispatch loop, fixed a self-inflicted worktree footgun with durable guards, cleaned a stuck main checkout, and closed with a 9-layer `/sync` doc pass. Prior handoff archived at `handoff/_archive/session_handoff_2026-05-31_cicd-guards`.

> The intervening sessions (2026-06-01 → 06-03) did NOT write a Serena handoff; their per-session detail lives in the home auto-memory index `~/.claude/projects/-Users-dro-rice-sibyl/memory/MEMORY.md` (the authoritative running log). Highlights: halt/soak false-positive fix (#668/#673/#680/#683/#686), dashboard unified-NAV + audit waves (#659/#666), **ADR-009 paper-ledger cutover** + **ADR-011 registry→PG cutover** (registry.json now gitignored, PG is SoT), crypto-bracket remediation (#621/#648/#654), DL-tournament loop closed (#663), and the autonomous-dev loop standing up on gmk (#626 + Telegram-via-OpenClaw approval).

## What landed this session
- **Event-driven dispatch driver (#728, #729).** Retired the 2-min `sibyl-dispatch-worker.timer` for `sibyl-dispatch-listener.service` — a persistent daemon on PG `LISTEN dispatch_tasks_changed`, serial `run_once` drain, 300s fallback poll. GOTCHA: persistent daemon ⇒ needs `systemctl restart` on `git pull`; needs the DB password on the LISTEN conn (#729).
- **Worktree-self-removal guard + safe GC (#733).** `_claude_git_pretool.sh` Rule 0 DENIES `git worktree remove` of the cwd's/`$CLAUDE_PROJECT_DIR`'s own worktree (the `posix_spawn '/bin/sh' ENOENT` footgun = missing cwd, not missing shell). New `scripts/worktree-gc.sh` (squash-merge-aware, skips current).
- **Native pre-push ruff gate + two-layer push discipline (#737).** `scripts/_session-prepush-gate.sh` (fast ruff, fail-open); `install-session-hook.sh` now installs BOTH pre-commit + pre-push; CLAUDE.md "Before pushing" documents guidance-vs-hook. See `mem:feedback_dev_workflow_guards_2026-06-04` (auto-memory).
- **Stale-daemon restart (#736)** (parallel session): post-`git pull` hook restarts running `sibyl-*` daemons staggered.
- **Doc /sync (#746).** Refreshed stats + fixed stale class names in KEY_CLASSES (Supervisor*/ModelServing*/ServingManifest/validate_candidate; PositionsLedger migration 014) + registry-PG-backed in models/README + per-category research list + SESSION_LOG entry + `core/project_overview` memory. **Stat trap:** naive `find .` 10×-inflates R/SQL/Stan because **9 nested worktrees live under `.claude/worktrees/`** — exclude them. Canonical: 1058 src / 42 R / 7 SQL / 6 Stan / 223 OCaml / 396 deploy / ~342K LOC / 36 migrations / 1290 test files / 408 research items / 57 model dirs.

## Open / deferred
- **Layer-9 file-org (not auto-fixed):** 2 stray root `*.jsonl` (`critical_alerts.jsonl`, `failed_alerts.jsonl`) — gitignored; a relative-path alert writer emits to CWD. Fix the writer's output path.
- **Worktree cleanup:** the `sibyl-prepush-gate` / `sibyl-docs-sync` worktrees (this session's) are disposable once merged — sweep from the main checkout with `scripts/worktree-gc.sh --apply`.
- **gc-liveness (#3 deferred):** `gc-claude-sessions.sh` should skip worktrees with a *live* session (cross-session reap was the original `gleaming-hopping` deletion).

## Operator action items
1. The Mac main checkout was stuck at #480 + dirty (abandoned in-main WIP) — cleaned this session (stash@{0} holds it, recoverable; drop once confirmed junk). Hooks re-pointed at main.
2. Confirm gmk is on `main` + has pulled before relying on the new dispatch-listener / daemon-restart wiring.
