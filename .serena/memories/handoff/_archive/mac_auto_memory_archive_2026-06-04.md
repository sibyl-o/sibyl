# Mac auto-memory archive — cold entries moved out of MEMORY.md (2026-06-04)

These 38 one-line entries were moved OUT of the Mac-local auto-memory index
(`~/.claude/projects/-Users-dro-rice-sibyl/memory/MEMORY.md`) on 2026-06-04 to
keep that index under its ~24.4 KB auto-load cap. They are historical session
closeouts / audits / one-time builds with **no open work** (anything with open
follow-ups stayed in the hot index).

- The full Mac topic file for each (named in parens) still exists locally on the
  Mac under that memory dir and is still surfaced by relevance-recall when it
  matches a task — nothing was deleted, only de-indexed.
- Many also have a **fuller Serena memory** already (noted as → `mem:...`); this
  file is the consolidated, repo-shared, searchable index of the cold set so the
  history is reachable from gmk / OpenClaw too (pull-model: `read_memory` /
  `list_memories`).

## April (foundational / superseded)
- Crypto Audit (project_crypto_audit.md) — full audit: 410 bugs fixed, stacker disabled, BS fallback removed, v16b trained. → `mem:audit/crypto_audit_2026_04_05`
- Full Codebase Audit (project_full_audit.md) — 152K LOC audited by Claude+Gemini, 410 bugs in 42 commits. → `mem:audit/full_codebase_audit_2026_04`
- Public.com Exchange (project_public_exchange.md) — primary brokerage, commission-free options, SDK-wrapped, MCP server (19 read-only). → `mem:exchanges/public_exchange`
- Enterprise Readiness (project_enterprise_readiness.md) — Apr 10-11: 80+ fixes, 9.5/10 production readiness.
- Equities v8 Alpha Push (project_v8_alpha_push.md) — 17 alpha levers (residualize, rank norm, meta-features, PBO, orthogonalizer, GP rebalancer, PEAD). NOTE: v8 levers empirically DEGRADE vs v7 — keep defaults False (see CLAUDE.md).
- Festina Loop Closure (project_festina_loop.md) — full Festina loop (signals→composite→gate→allocator→broker) closed across 5 commits 2026-04-18; paper only. Now canon in ADR-002 + CLAUDE.md.
- DX-Paper Order Flow Status (project_dx_paper_status.md) — halt.json deadlock auto-mitigated via clear_shutdown_halt.sh ExecStartPre; blocker = options BP exhaustion on 3 underwater short puts.
- 11-round audit session (project_11_round_audit.md) — 2026-04-19→23, 29 commits: halt auto-clear, fill reconciler, NHL futures, Festina cents, two-flag LIVE gate, CopyTradeExecutor, v8c shadow_production.
- OpenClaw on NucBox (project_openclaw_deploy.md) — Telegram @sibyl_gmk_bot → claude CLI (Max plan). Workspace=/home/sibyl/sibyl. Clear sessions.json after workspace changes or resume fails silently.
- Idle-compute research loop (project_research_loop.md) — closed-loop research factory live on NucBox: queue (PG) → claude routines → tournament (walk-forward IC) → digest. /promote with 4 gates.
- ChatOps × Portal Integration (project_chatops_portal.md) — 14-commit session: chat_actions substrate + 8 portal endpoints + 4-pane chatops.html + PG LISTEN/NOTIFY fan-out.
- Lessons flywheel + Mac↔gmk loop (project_lessons_flywheel.md) — anomaly→ticket→tournament auto-promote loop + PG `lessons` cross-side store + weekly synthesizer; via `sibyl_lessons()` MCP tool.
- Dashboard rebuild + Phase 5 + OpenClaw→systemd (project_dashboard_rebuild_phase5.md) — 04-29/30: 7 dashboard fixes, TaskFlow retrain orchestrator, OpenClaw cron→systemd, Docker data-root → /home, v9_20260430 auto-promoted.
- Dashboard rebuild Phase 1 — HaltContext (project_dashboard_rebuild_phase1.md) — 04-30 dashboard "functionally useless"; full rebuild plan + first endpoint (HaltContext + /api/portal/halts/active).

## Early-mid May
- Grafana metrics audit (project_grafana_audit.md) — 05-01/02: 12/23 panels "No data" → 21/21 flowing. Ground-truth /metrics on gmk; don't trust agent inventories that skip live verification.
- 6-phase flywheel stabilization (project_flywheel_stabilization.md) — 05-02, 13 commits. ANTHROPIC_API_KEY env-leak forced claude to API tier; strip from subprocess env. Ollama fallback wired. mypy 20→0.
- Dashboard audit 2026-05-02 (project_dashboard_audit_2026-05-02.md) — 8-workstream audit: 5 CRITICAL + 10 HIGH. XSS→API key exfil; settlement→WS absent; halt write non-atomic. OpenAPI spec + drift detector now exist.
- Flywheel completion + ingest hardening 2026-05-09 (project_flywheel_ingest_2026-05-09.md) — closed online-learning loop NHL/economics/FOMC; daily kill-switch reset, FRED MACRO expansion, FMP /stable, KXFEDDECISION 5-way settler. → `mem:handoff/_archive/session_handoff_2026-05-09_flywheel`
- ADR-004 fan-out + tier-1-3 wiring 2026-05-09/10 (project_adr004_wiring_2026-05-10.md) — 17-commit: 8 ingest libs (UW/FMP/SEC/Finnhub/IBKR-options/crypto) then 9 wiring. Equities catalog 445→479. IBKR options consumer = OptionsDataWriter.
- Crypto Pillar 1 findings 2026-05-10 (project_crypto_pillar1_findings.md) — paper-crypto gated 100% by PredictionQualityGate (138/214 NaN). Tournament 3-layer gap: no validator outcomes, no scorer filter, no per-challenger inference. SUPERSEDED by NaN-floor fix #654.
- Crypto session 2026-05-10 handoff (project_crypto_session_2026-05-10.md) — NaN 138→0 (lookback_bars=100 default at 1h). Tournament model_id_filter wired e2e. → `mem:handoff/_archive/session_handoff_2026-05-10_crypto-trader-unblock`
- Post-weekend closeout 2026-05-10 (project_post_weekend_closeout_2026-05-10.md) — 5 critical bugs local session missed (broken festina __init__, 275-zombie skip, 90d cutoff vs missing timer, registry trained_at glob, IBKR OPT multiplier=1).
- Session closeout 2026-05-10 (project_session_closeout_2026-05-10.md) — All 8 PRs (#15-#21+#23) merged; M5 closed (IC=0.1391); gmk had 33-commit parallel divergence. → `mem:handoff/_archive/session_handoff_2026-05-10_8stream-closeout`
- 2026-05-13 multi-domain outage (project_outage_2026-05-13.md) — kernel reboot exposed 3 fragilities: #65 broke /etc/sibyl/env perms, `claude` binary missing, ibgateway Restart=on-failure. Postmortem + 6 tests + recovery script. → `mem:handoff/_archive/session_handoff_2026-05-13_to_15`
- 2026-05-13 audit closeout #69–#79 (project_2026-05-13_audit_closeout.md) — 12 PRs: KillSwitch→sibyl_events, trace_id on SettlementEvent, wire dormant trader._audit, 8-runner gmk pool, 2 CI flake fixes. → `mem:handoff/_archive/session_handoff_2026-05-13_to_15`
- 2026-05-14 freshness chain + parallel sessions (project_2026-05-14_freshness_and_sessions.md) — 4 PRs: AAPL canary→newest-sibling (#80), .last_check sidecar (#82/#84), worktree parallel-session guard (#91). New scripts/new-claude-session.sh.
- Session closeout 2026-05-14/15 (project_session_closeout_2026-05-14.md) — 9-PR cascade: halt-panel split-brain, ibgateway daily-exit, OCaml red-on-every-PR, IBKR test rot, alpha-decay time bomb. "write-path-only-fix" recurs 3×.

## Mid-late May
- Festina empty-scores closeout 2026-05-17 (project_2026-05-17_festina_empty_scores_closeout.md) — 5-PR, Phase B #15 e2e. OPRA-gate workaround: free Alpaca lacks Greeks → BS-invert IV from mid + spot_prices.json. vrp/stress_headroom = sign-honest proxies. → `mem:handoff/_archive/session_handoff_2026-05-17_festina-empty-scores`
- CI hardening sprint 2026-05-16 (project_ci_hardening_sprint_2026-05-16.md) — 5-PR sprint (#138/#142/#145/#149/#152) closed 13 audit items. Integration tests now in CI with 10-file deselect list.
- Phase B operator-only items #27-#30 (project_phase_b_operator_only_items.md) — 4 audit items that are operator actions/strategic stances NOT code PRs. Skip on planning rounds.
- Phase B PR-E5 + PR-E6 closeout 2026-05-16/17 (project_2026-05-16_phase_b_e5_e6.md) — substrate-first: feature_schema.json (#150) + futures paper service (#153). Regenerated files need full re-lint. → `mem:handoff/_archive/session_handoff_2026-05-16_17_phase_b`
- Audit closeout 2026-05-22 (project_2026-05-22_audit_closeout.md) — PR #356 (XSS linter + AU-22-OP-1/2/3) + #358 (red-main fixes) + #360 (settle_contract mirror). Closes AU-FOLLOWUP-1/4.
- OpenClaw flywheel closure 2026-05-24 (project_openclaw_flywheel_closure_2026-05-24.md) — PR #377: migration 023 caused_by FKs + e2e + lessons_vector health probe + SIBYL_TRADE_APPROVAL_MODE=observe + ADR-005 PROMOTE asymmetry doc.
- Dashboard audit closeout 2026-05-24/25 (project_2026-05-24_dashboard_audit_closeout.md) — 9 PRs: 6 new endpoints + /portal/futures page (`g u`) + 6 widgets + 3 footers. stale_count 17→0.
- Sibyl iOS companion app (project_sibyl_ios_app.md) — native SwiftUI app at ~/rice/sibyl-ios (XcodeGen). Ops portal needs BOTH `Authorization: Bearer <TOKEN>` AND `X-API-Key: <role>` (TOKEN==ADMIN_KEY).
- GEPA prompt-optimizer harness (project_gepa_optim_harness.md) — src/sibyl/optim/: reusable evolve→gate→draft-PR harness + GEPA optimizer; 4 prompts wired. pr_writer extracted from kill_switch_investigator. Now in CLAUDE.md module map.
- PR-consolidation sweep 2026-05-29 (project_2026-05-29_pr_consolidation.md) — drained open PRs 16→0, 36 stale branches + 6 worktrees cleaned, 3 CI flakes fixed. #445 gmk deploy DONE (migration 025 + playbook-synthesis.timer).
- CI/CD audit + guard consolidation 2026-05-29/31 (project_2026-05-29_cicd_audit_guard_consolidation.md) — 72-finding CI/CD audit fixed; guard consolidation #493 (PreToolUse-only main-checkout block). Operator: clear `SIBYL_SESSION_GUARD_DISABLE` from launch env. → `mem:handoff/_archive/session_handoff_2026-05-31_cicd-guards`
