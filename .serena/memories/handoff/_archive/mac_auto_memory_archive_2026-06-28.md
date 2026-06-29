# Mac auto-memory archive — batch 2026-06-28 (cold project closeouts, May–mid-June)

De-indexed from MEMORY.md to keep the cross-session index lean (offload protocol:
move COLD detail to a read-on-demand store + 1-line pointer). These are SHIPPED +
SUPERSEDED project closeouts (GA v1.0.0 + the early flywheel/dashboard/CI work,
all predating the ADR-021 measurement-first arc). The per-topic memory files still
exist at `~/.claude/projects/-Users-dro-rice-sibyl/memory/<file>.md` — this just
removes their line from the always-loaded index. Evergreen FEEDBACK/REFERENCE
lessons + recent (June 19–28) project entries stayed in MEMORY.md.

- [🏛️ v1.0.0 GA SHIPPED 2026-06-15](project_v1_0_0_ga_shipped_2026-06-15.md) — all 12 ADR-006 criteria; gmk deployed `586032d6`. pyproject→1.0.1-dev.
- [gmk post-cut deploy job](reference_gmk_postcut_deploy_job.md) — local launchd auto-deployed origin/main once v1.0.0 cut, self-removed. (Cloud /schedule can't reach gmk.)
- [Pre-GA pristine sweep 2026-06-14](project_pre_ga_pristine_sweep_2026-06-14.md) — cleared unit failures pre-cut; #938 retrain prod→main push fix; models/=423 tracked files → RESOLVED next.
- [models/ drift SOLVED 2026-06-18](project_models_drift_solved_2026-06-18.md) — skip-worktree tracked drift (#960) + gitignore flywheel output (#986/#988); gmk git status = 0 dirty.
- [#866 scalar-bracket Layer 4c 2026-06-12](project_866_scalar_bracket_followups_2026-06-12.md) — risk-ladder Layer 4c (correlated-leg cap); #866 crypto + #911 weather; #916 per-event ceiling pending.
- [Merge campaign + gmk load fix 2026-06-11](project_merge_campaign_gmk_load_fix_2026-06-11.md) — 20-PR campaign; gmk load 116→2 = 50GB headless Chromium swap-thrash (NOT cpu).
- [OCaml engine extension 2026-06-11](project_ocaml_engine_extension_2026-06-11.md) — PR #905: Incremental risk, futures term-structure, perp gates (observe). Only T2c-wiring remains.
- [Dashboard audit 2026-06-09](project_dashboard_audit_2026-06-09.md) — 63 findings; PRs #821-#827 merged+deployed; IB Gateway recovered.
- [Flywheel audit → CLOSED 2026-06-16/17](project_flywheel_audit_2026-06-09.md) — loop closes end-to-end + every producer emits computable challengers (#963-#970). docs/ROADMAP.md. (Superseded by the ADR-021 measurement-first re-label: that "closed loop" earned $0 by construction.)
- [GA v1.0.0 cut scorecard 2026-06-15](project_ga_v1_cut_2026-06-09.md) — 11/12 green; `just release-check`; Sentry live.
- [WS-FLY Phase 2/3/4 2026-06-05](project_phase2_flywheel_phase3_d0_2026-06-05.md) — #793–#807: flywheel + D0 hedging (book_state, OptionIntent byte-parity, net-Greeks). dl_experts 4→5.
- [Binary tournament 0-rounds gap 2026-06-06](project_binary_tournament_gap_2026-06-06.md) — #811 equities dashboard $0 (read value-ledger); #812 settlements→validator_outcomes; #813 retired equities_alpaca recon.
- [F11 autopilot backtesters 2026-06-04](project_f11_autopilot_backtesters_2026-06-04.md) — real NHL/MLB/econ walk-forward in retrain_loop + winprob.py + Festina 0.35 wt; _load_data raises for PG domains.
- [R/OCaml follow-ups #765 2026-06-05](project_rocaml_followups_2026-06-05.md) — weather online-bayes, MLB synthetic-id guard + real-data retrain (train_mlb.R hardcoded DEV DB).
- [paper-ledger-soak drift 2026-06-05](project_paper_ledger_drift_2026-06-05.md) — LEDGER-SOAK shadow-accounting drift, NOT recon halts (#806). Don't make MESM26 the leading HALT theory.
- [Autodev PR reconcile #731 2026-06-04](project_autodev_reconcile_2026-06-04.md) — idle reconcile reruns flakes / merges cleared / escalates genuine. dispatch-listener.service needs restart on git pull.
- [CI hardening sprint 2026-06-04](project_ci_hardening_2026-06-04.md) — #743 ~524-test gating gap + SIBYL_DEVICE=cpu GPU-flake; #752 idna CVE. Integration flakes under saturation — rerun serially.
- [Dashboard deep fixes #745 2026-06-04](project_dashboard_deep_fixes_2026-06-04.md) — 12-issue batch; 12-agent pass corrected hypotheses (stale TEST FIXTURE, renv banner in R-worker JSON).
- [Auto-dev effort=max #742](project_autodev_effort_max_2026-06-04.md) — autodev runs claude `--effort max`. TRAP: listener drains run_once IN-PROCESS → unit Environment= ignored; set /etc/sibyl/env.
- [Halt/soak fix 2026-06-03 (CORRECTED 06-06)](project_halt_soak_fix_2026-06-03.md) — "constantly halts" = reconciliation_escalation false-positive (#668); auto-clear DEAD across restarts (dropped trigger_reason). Fixed #806.
- [Dashboard unified NAV #659](project_dashboard_unified_nav_2026-06-02.md) — headline NAV = paper + live broker; sibyl.positions.nav + mig 035. gmk total = $469k.
- [Dashboard audit + Wave 1 #666](project_dashboard_audit_wave1_2026-06-03.md) — defect = silent-fallback-to-benign-empty. paper-soak db.query, Festina P&L, copula Gaussian-as-t.
- [Autonomous dev loop #626](project_autonomous_dev_loop.md) — TODOS.md `(auto-dev)` → dispatch queue → claude_resilient → pre-push → PR → safe-path auto-merge. Telegram approve via OpenClaw.
- [ADR-011 registry→PG cutover 2026-06-02](project_adr011_registry_pg_cutover_2026-06-02.md) — gmk `SIBYL_REGISTRY_BACKEND=pg`; PG is SoT, registry.json gitignored. Backfill 148 models+405 research.
- [Equities gkx alpha bug 2026-06-01](project_equities_gkx_alpha_bug_2026-06-01.md) — v7 served 22 gkx_* (28% importance) as NaN at score. Shared compute_gkx_features (#548/#559/#560).
- [DL tournament loop CLOSED 2026-06-03](project_dl_tournament_loop_closed_2026-06-03.md) — stall = converter fail(retry) re-queue-spin on origin-less tickets (#663). 5 timers enabled.
- [Equities v8c soak scorer gap 2026-05-31](project_equities_v8c_soak_scorer_gap.md) — ValueScorer median-fills ~60% features so offline-IC soak can't reproduce v7's 0.139. Canary safe (#538).
- [IBKR Gateway deploy + monitor 2026-05-09](project_ibkr_gateway_2026-05-09.md) — bare-metal IB Gateway 10.45 + IBC 3.23.0 under Xvfb; 60s probe + green/yellow/red. gatewaystart.sh not twsstart.sh.
- [2026-05-10 deferred follow-ups](project_2026-05-10_deferred_followups.md) — (1) Position.domain refactor 124+ sites OPEN; (2) RESOLVED FMP quarter-period gating; (3) IBKR ledger paper verification.
- [Phase B deferred strategic](project_phase_b_deferred_strategic.md) — 3 M/L open: paper_soak_progress panel, OCaml IPC writers, per-domain tournament runners.
- [OCaml/R integration roadmap](project_ocaml_r_integration_roadmap.md) — 2026-05-29 4-thread roadmap (#565/567/569/572/576). R libs (rugarch/copula/urca) LIVE. Open: Bates/RoughHeston diff tests.
