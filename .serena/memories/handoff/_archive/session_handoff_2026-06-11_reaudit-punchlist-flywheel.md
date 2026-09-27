# Session Handoff — 2026-06-10/11 (re-audit → punch-list → flywheel polish + worktree teardown)

Mac-side session. Reviewed operator feedback on the 2026-06-09 dashboard/flywheel PR wave, ran a 7-agent adversarial **re-audit** that caught a live production bug I'd shipped, fixed it + the punch-list, triaged the deferred items, and closed with a full worktree teardown. Per-PR detail in the home auto-memory `~/.claude/projects/-Users-dro-rice-sibyl/memory/project_flywheel_audit_2026-06-09.md` (running log). Full re-audit report: `docs/audits/reaudit_2026-06-10.txt`.

## What landed (8 PRs, all merged + deployed)
- **#849 settled-sidecar (PRODUCTION BUG the re-audit caught).** #838 derived the settled-contract sidecar as `<checkpoint>.parent/settled_contracts.json`; all ~20 paper books keep checkpoints in `data/` → ONE shared file, each save clobbered it → books re-settled on restart. **Live on gmk: 4 contracts settled 4–5× with dup PnL.** Fix: namespace sidecar by checkpoint STEM + seed restored set from canonical `settlements.jsonl` (self-heals). Verified on gmk: per-book sidecars created, economics sidecar holds its 4 ids, zero re-settlements post-restart.
- **#850 risk-gates panel (#828).** Roll ALL PositionLimits sub-checks up to the strip (was only `position_size`), drop phantom CorrelationGate, `no-data` status for unsourced gates (drift_gate/prediction_quality), tail-risk tiers→CVaRGate. New `POSITION_LIMIT_SUBCHECK_LAYERS` + per-layer `status` field + frontend "NO DATA".
- **#851 reclaim_stale timeout (#842).** Default now derives from `SIBYL_AUTODEV_MAX_WAIT_S`+2h (10h) so the sweep can't requeue a live worker mid rate-limit-wait (was 2h < 8h worker wall-clock; was firing on live gmk workers).
- **#852 audit-tooling (#830).** `dashboard_visual_audit.py`: poll `/health` until restart recovers (env `SIBYL_AUDIT_RESTART_WAIT_S`=150s, was one fixed 45s) + classify a mid-fetch `ERR_CONNECTION_REFUSED` (in `network_failures`, not page_errors) as `incomplete` not `error` (re-opened the phantom-regression class).
- **#853 tournament + feature_additions keystone.** Full-title-hash slug dedup (was 50-char truncation dropping distinct hypotheses) + legacy-prefix back-compat; `STATIC_BASELINE_RELIABLE` flag so prune only fires vs a measured baseline (equities) not the binary-domain 1−Brier constants; `ResearchQueue.release()` budget-free requeue for capacity-stop. PLUS keystone slice 1: `domains/equities/challenger_trainer.py` (cheap abbreviated trainer for feature_additions challengers; pure config builder + train wrapper). Design + deferred slices 2-3 in `docs/equities_challenger_training.md`.
- **#858 flywheel polish.** Domain-aware OPS dedup (`_signature` now `domain:origin:reason`); enable `[domains.crypto] evaluate_newest = true` (live on gmk, fires Sat 2026-06-13 weekly autopilot). Blocker (autopilot exit-127) was fixed by #857.
- **#860 integration flake.** `test_mcp_contract.py::test_dashboard_reachable` polls `/health` with bounded retry (on gmk runners base_url=:8271=PROD dashboard, slow under load → ReadTimeout).
- **#829 DROPPED** — futures detector non-issue (paper_spread_cents=1 → fills at exactly 50, never 49/51).

## Deferred (with reasons — verified, not lazy)
- **Keystone slices 2-3** (train-on-demand wiring + extractor-materializability guard): **0 of 25 challengers across all 7 boards carry feature_additions** → no consumer; speculative dead code until the synthesizer emits one.
- **Historical 5× dup paper-PnL on gmk**: paper-only + bounded (4 economics contracts; 56 of 409,719 `validator_outcomes` rows; ~3176¢ phantom). #838 projector prevents NEW dups; economics not near a promotion gate; live 409K-row rewrite > marginal benefit. Do via a reviewed dedup-by-(contract,model) script if economics nears promotion.
- **#843 dry-run over-report + list_tasks(200) pagination**: minor cosmetics on the OPS converter.

## Worktree teardown (this session's closeout)
- Removed **46 worktrees** (38 merged-PR + 8 clean scratch) + 39 local branches. Preserved **5** with unmerged/dirty work: `sibyl-sync-closeout`(festina-fix), `.claude/worktrees/{golden-hatching-cocke(sync-2026-06-05), pr777(refine-local-plan), moonlit-orbiting-toast, cached-foraging-falcon(dirty)}` — not this session's; left for the owner.
- Cleaned main checkout: deleted stray `scripts/dashboard_visual_audit.py.830tmp` + 8.4M `.audit-screens/` (transient dashboard-audit screenshots).

## Operator action items
1. **Local Mac main checkout is 81 commits behind origin/main** with stale staged `.serena/memories` (mostly already-on-main, an artifact of prior sessions blocked by the read-only-main guard). Recommend `git pull` to resync; the staged stale state can be discarded (`git reset --hard origin/main` after confirming nothing local-only remains beyond what this session committed).
2. Confirm the Sat 2026-06-13 `sibyl-autopilot-retrain` weekly fire actually evaluates the crypto v17 cohort (first run with both #857's exit-127 fix AND #858's `evaluate_newest=true`).
3. (Optional) reconcile the historical 5× economics dup PnL if/when desired (see Deferred).
