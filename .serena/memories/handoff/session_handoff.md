# Session Handoff — 🏛️ v1.0.0 GA SHIPPED + deployed (2026-06-13 → 06-15)

## TL;DR
**Sibyl v1.0.0 was cut and deployed on 2026-06-15.** Signed `v1.0.0` tag + GitHub release; all twelve ADR-006 C-criteria met (`just release-check` = READY); gmk is live on the release. The long session that got here: digest-spiral kill → pre-GA pristine sweep → vol-strategy ADRs → dev-infra refresh → README redesign+truth-audit → the cut. Prior eve-of-cut handoff content is folded in below.

## The cut (DONE)
- `scripts/release.sh v1.0.0` → signed+pushed `v1.0.0` tag (`4d7b9f74`), GitHub release (not draft), CHANGELOG `## [1.0.0] — 2026-06-15` + fresh `[Unreleased]`, release commit `8e85acce`.
- **Pre-cut gotcha (fixed):** release.sh refused on a dirty tree — 3 `.serena/memories/*` files (MCP writes from /sync) that were byte-identical to origin/main (committed via #945) + the primary was 7 behind. Resolved: `SIBYL_ALLOW_MAIN_GIT=1 git checkout -- <files>` + `mv` the untracked + `git pull --ff-only`.
- **Post-release housekeeping (#951, merged):** `pyproject 1.0.0 → 1.0.1-dev` (RELEASE.md §6); README `v0.4.0/GA-in-progress → v1.0.0/GA-cut` (3 sites); ADR-006 status `Accepted → Met` + close-out note.
- **gmk deploy: FIRED + SUCCEEDED + self-removed** (14:42 UTC). The local launchd job `com.sibyl.gmk-postcut-deploy` gate-tripped on the tag, ff-pulled gmk to `586032d6` (behind=0, `git describe`=`v1.0.0-1-g586032d6`), `uv sync` → `1.0.1.dev0`, restarted stale daemons, wrote sentinel, unloaded, notified. `mem:reference_gmk_postcut_deploy_job` (now COMPLETE, not armed).

## Shipped this session (origin/main, all merged green)
- **Digest spiral** (#917/#919/#920/#927/#932/#933/#936; #937 closed) — stale-gmk-code over-ticketing root cause; gmk → digest would-ticket=0.
- **Pre-GA sweep** — #938 (equities retrain prod→main push exit-128 + MLB timeout), #934 (train offseason clamp), #935 (copy-trade IPC); straddle disabled (ADR-002 allowlist); autodev triage #941/#942/#943; #947 (digest enabled-but-never-started handoff).
- **Vol ADRs** — #939 (ADR-017 options taxonomy amending ADR-002 §1 + ADR-018 vol suite + TODOS); #940 (DRAFT, earnings overlay — post-cut).
- **Dev-infra** — #944 (no-prefix worktree commits via effective-worktree resolution + block-sed in-place-only + origin/main session default).
- **README** — #948 (dangling 8th arrow), #949 (ADR-006 C1 malformed code-span), #950 (marble doc-nav badge header — "docs are the marble", fresco palette + truth audit + light tightening 767→646; CLAUDE.md reconciled 613→722/209→214/+Margin gate).

## Open / next (post-cut)
- **#940** earnings overlay (draft) → merge.
- **GA-FU-1** `models/` untrack — 423 tracked files (gitignore-drift). Runbook `~/.claude/plans/models-untrack-post-ga-2026-06-14.md`.
- **GA-FU-3 / ADR-018 P2–P4** vol soaks (VRP/dispersion/gamma-scalp, modules exist benched).
- **Dev-infra bigger-bets** (`~/.claude/plans/dev-infra-refresh-2026-06-14.md`) + **NEW #944 follow-up bug**: the Rule-1a path-checkout *allow-form* doesn't account for `-C <path>`, so `git -C <primary> checkout -- <file>` is over-blocked (use `SIBYL_ALLOW_MAIN_GIT=1` meanwhile). One-line fix to `_claude_git_pretool.sh`.
- v1.1 issues labeled: #771 (paper-ledger shadow reconcile), #131 (MEV/DEX unwired).

## Key references
- ADR-006 (Met), 017, 018 in `docs/adr/`; `docs/SESSION_LOG.md` 2026-06-15 v1.0.0 entry; `mem:reference_gmk_postcut_deploy_job`; `mem:reference_gmk_git_runtime_state_architecture`; home auto-memory `~/.claude/projects/-Users-dro-rice-sibyl/memory/MEMORY.md`.
