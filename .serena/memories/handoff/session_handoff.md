# Session Handoff — eve of v1.0.0: digest-spiral kill + pre-GA pristine sweep + vol ADRs + dev-infra refresh (2026-06-13/14)

## TL;DR
The night before the **v1.0.0 GA cut** (ADR-006, **Mon 2026-06-15**). **C5 (30-day soak) is the only open gate — pure calendar, matures ~6/15;** all mechanical gates pass. This session: killed the service-failure-digest over-ticketing spiral, swept gmk to **pristine (digest would-ticket=0)**, shipped the options/vol-strategy ADRs, and fixed the daily git-flow friction. Nothing touched the trading path or the soak. Prior handoff archived → `mem:handoff/_archive/session_handoff_2026-06-07_12_ga-cut-prep`.

## The cut (unchanged, still landmine-free)
`release.sh v1.0.0` on Mon 6/15. Sole operator step: `git pull --ff-only origin main` first. Post-cut: `pyproject → 1.1.0-dev`, ADR-006 Accepted→Met. Measuring stick: `just release-check`.

## Shipped this session (all merged green to origin/main, HEAD ~3a0679ba)
- **Digest spiral (root cause = gmk stale code):** #917/#919/#920/#927/#933/#932/#936 (judge oneshots by `Result` not age; Result-based + cross-scope-phantom cause_hints; don't-ticket not-found phantoms); #937 closed (superseded).
- **Pre-GA pristine sweep:** **#938** (equities retrain exit-128 = it `git push origin main`'d model dirs from prod after a successful train+promote → dropped the call; + MLB `TimeoutStartSec` 30m→2h); #934 (train offseason empty-val clamp); #935 (copy-trade silent-IPC fix); straddle disabled (ADR-002 not on allowlist). gmk `--failed` = only non-Sibyl openipmi.
- **Vol-strategy ADRs:** **#939** — ADR-017 (options taxonomy amending ADR-002 §1: making + naked-long-into-events stay retired; overlays + defined-risk relative-value paper-soak-gated) + ADR-018 (vol suite roadmap) + ADR-index refresh + 3 TODOS. **#940 (DRAFT, post-cut)** earnings-aware overlay (ADR-018 P1: FMP feed v3→stable fix + covered_call earnings-block + csp event-risk widening).
- **Autodev triage:** #941/#942/#943 merged — complementary to #938/#934 (non-fatal bookkeeping / MLB heartbeat / train triage-doc+test).
- **Dev-infra refresh:** **#944** — `_claude_git_pretool.sh` resolves the git command's *effective* worktree, so **worktree commits run with NO `SIBYL_ALLOW_MAIN_GIT=` prefix** (primary still blocked); + `new-claude-session.sh` defaults to `origin/main`+fetch; + CLAUDE.md `-F`/`--body-file` conventions. Live edit: `~/.claude/hooks/block-sed.sh` relaxed to in-place-only. **Primary pulled → the fix is LIVE this machine forward.**

## Post-cut automation (armed + end-to-end verified)
Local launchd **`com.sibyl.gmk-postcut-deploy`** (cloud schedules can't reach gmk's LAN): waits hourly for the `v1.0.0` tag on origin, then ff-deploys origin/main to gmk + `uv sync` + self-removes. See `reference_gmk_postcut_deploy_job` in the Mac auto-memory. Verified: gate, dry-run, gmk reach, `uv`/`git`/post-merge-hook via the exact SSH path.

## Open / next (ALL post-cut — none gates C5)
- **#940** earnings overlay (draft) → merge after the cut.
- **GA-FU-1** `models/` untrack — 423 tracked files (the gitignore-drift behind the #938 prod→main push). Runbook: `~/.claude/plans/models-untrack-post-ga-2026-06-14.md`.
- **GA-FU-3 / ADR-018 P2–P4** vol soaks (VRP, dispersion, gamma-scalp — modules exist, benched).
- **Dev-infra bigger-bets:** de-vacuum the lookahead-leakage xfail test, torch-shard coverage gap, `gh pr merge` reflex hook, CI+Test workflow merge. Plan: `~/.claude/plans/dev-infra-refresh-2026-06-14.md`.
- The gmk-postcut-deploy job will auto-ship #941/#942 (+ all main) to gmk on the cut.

## Key references
- `mem:reference_gmk_git_runtime_state_architecture` · `mem:core/project_overview` · `mem:systems/options-platform-research`
- ADR-006/017/018 in `docs/adr/`; `docs/SESSION_LOG.md` 2026-06-13/14 entry; home auto-memory `~/.claude/projects/-Users-dro-rice-sibyl/memory/MEMORY.md`