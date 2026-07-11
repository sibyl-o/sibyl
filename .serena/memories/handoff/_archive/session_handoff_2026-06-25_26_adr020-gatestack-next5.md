# Session Handoff — 2026-06-25/26 (ADR-020 live-routing gate stack + NEXT-5 wiring)

Mac-side session, ultracode mode (Workflow orchestration + adversarial verification, token cost not a constraint). Hardened the ADR-020 equities live-routing path into a complete fail-closed gate stack, then started the re-ranked NEXT-5 wiring backlog (`docs/wiring_todo_ranked.md`). Per-PR running detail lives in the home auto-memories `~/.claude/projects/-Users-dro-rice-sibyl/memory/{reference_adr020_live_routing_state,project_festina_sleeve_nav_2026-06-26,project_performance_levers_2026-06-20}.md`.

## The binding constraint (unchanged)
Everything is PAPER except a ~$1k live equities ceiling (ADR-020 Phase-1, #1047) + ~$100 Kalshi. Paper-only alpha earns ≈ $0 real. So the leverage ranking is: **deployment-advancing OR loss-preventing OR silent-degradation-fixing > speculative alpha**. The live path is `sibyl festina execute --live` (Public.com).

## ADR-020 gate stack — now COMPLETE (fail-closed, in order)
1. **§7 verdict + approval provenance-bind (#1063)** — LIVE auto-admits on gates+approval+reconciled (NOT override-only; the earlier memory had read a STALE primary). Binds to a real `PROMOTION_APPROVAL` row.
2. **$1k `LIVE_CAPITAL_CEILING` + closeout (#1047, prior session)** — real §7 interlock, refuses the $100k default.
3. **kill-switch consult (Item ③) + hard live-drawdown halt (Item ②) (#1064)** — `live_hwm.py`, `--override-drawdown-halt`, KillSwitch `is_halted("festina")`.
4. **festina kill-switch AUTO-TRIP + cash_floor available-BP (#1069)** — `_festina_live_dd` (was dead/category-wrong), threshold 0.20; `cash_floor` now `get_buying_power_cents` (cash-only, not total equity); CI `--extra public` un-darks the 87-test Public suite.
5. **festina-isolated sleeve NAV (#1072, this session, NEXT-5 #2)** — see below.

Equities is still **NOT live** (no `PROMOTION_APPROVAL` row). Open: festina-isolated NAV approximates whole-account in a couple spots; Phase-2 `--auto-route` deferred.

## NEXT-5 wiring backlog — progress
1. **value_portfolio gkx/earnings serving wire → ✅ #1070 + #1071.** 3 direct-vector scorers (rank table, portfolio report, `value_portfolio.score_universe` flywheel) served `gkx_*` (~28% of v7 importance) + 4 earnings features as NaN. #1070 added `earnings_fetcher.compute_earnings_event_signals` (tz-safe `naive_dates`/`naive_ts`); #1071 extracted one shared `equities/serving_features.apply_serving_features` all four loops call. Reviews caught: earnings no-op-in-production (tz-aware-vs-naive comparison swallowed → NaN), CI field-name gap (added `--extra public`).
2. **festina-isolated sleeve NAV → ✅ #1072.** `trading/festina/sleeve_nav.py` reconstructs festina's OWN Public.com sleeve (membership = live order_ids from OrderLedger; truth = `get_fills`; accounting = `PnLTracker` FIFO replay seeded with `--capital`; marking = `EquityDataStore`). `compute_sleeve_nav` (CLI gate, fail-CLOSED, sole writer `data/festina_sleeve_pnl.json`) + `load_sleeve_nav_readonly` (auto-trip, pure-read, fail-SOFT). Separate `festina_sleeve_hwm.json` + `basis="sleeve"` avoids the stale ~$21k whole-account HWM. KEY BUG fixed: unimported `json` → saved-marks fallback silently dead (swallowed NameError). 2 adversarial reviews → fix-then-ship; parity $103,250 re-derived. gmk-deployed+verified (sleeve empty — no §7-live fills).
3. **▶ NEXT — domain silent-degradation triage** — MLB CONFIRMED scoring 0.5 every contract (no `season` key → empty context), economics macro-None, weather empty-cache; all warn-not-fail. Route critical-group-absent through `FeatureHealthChecker` (loud fail). **CAVEAT: soak-sensitive** — FeatureHealthChecker is deliberately OFF during the paper soak; wiring fail-closed could halt paper domains mid-soak. Decide: observe-only/gated vs fail-closed. See `mem:project_domain_feature_source_audit_2026-06-21`.
4. **correlation_stress** — `CorrelationShockTester` → `RiskManager`/`position_limits`.
5. **TCA / transaction_cost** — `PostTradeTCA`/`TransactionCostAnalyzer` in the executor (extends #1019).

## Standing lessons reinforced this session
- **A broad `except` on a fallback turns a hard bug into a silent one.** The `json` NameError is the textbook case. Narrow fallback excepts to data-error types so structural/programming errors propagate.
- **Adversarial review (2–3 independent lenses → synthesis) caught a real money-path bug on EVERY feature** that all-green tests missed. Standard practice now for any live-money path.
- Money is integer cents end-to-end.
- gmk deploy: clean `git pull --ff-only` (post-merge hook auto-restarts stale daemons; `.timer`-having oneshots pick up code on next fire). Primary checkout `/Users/dro/rice/sibyl` is git-read-only AND ~50 commits stale — never read it for current code; work from a worktree off `origin/main`.
- Billing-block: `workflow-lint`/`secret-scan` permanently red/skipped (GitHub-hosted, unfunded) → `just safe-merge <pr> --force` past them.

## Where to resume
The todo list is `docs/wiring_todo_ranked.md` (the ★ NEXT 5 section). Pick up at **#3 domain silent-degradation triage** (resolve the soak-sensitivity decision first), or jump to #4 correlation_stress (no soak interaction).
