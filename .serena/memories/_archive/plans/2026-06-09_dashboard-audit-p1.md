# Dashboard Audit P1 Execution Plan (2026-06-09)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans for the Bucket B PRs. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship all 15 P1 findings from `docs/audits/dashboard_audit_2026-06-09.md` — 7 via the auto-dev dispatch queue, 5 as direct PRs, the rest as gmk operator actions.

**Architecture:** Each finding already carries a verified root cause + file:line + self-contained TODO in `docs/audits/dashboard_audit_2026-06-09.md` (referenced below as **F#N** = "finding N" in that doc's numbering). Bucket A items go verbatim-ish into `sibyl dispatch enqueue` briefs (worker = claude_resilient → `just pre-push` → PR, PR-only, no auto-merge beyond safe paths). Bucket B items are riskier (money data, trading hot path, cross front/back contracts) and are authored directly in session worktrees. Bucket C is gmk state (systemd, PG registry, PG purge) that no PR can change.

**Tech stack:** FastAPI dashboard (`src/sibyl/monitoring/`), vanilla-JS portal (`static/portal/`), systemd units (`deploy/`), PG (chat_actions / model_registry / sibyl_events), dispatch queue (`sibyl dispatch`).

---

## Bucket A — auto-dev dispatch queue (7 tasks, enqueued 2026-06-09)

Each brief = the full root-cause + TODO text from the audit doc + "open a PR; do not merge; run `just pre-push`". Enqueued via `ssh gmk sibyl dispatch enqueue`.

| # | Finding | Brief summary | Prio |
|---|---------|---------------|------|
| A1 | F#4 + F#5 | Sports refresh: fix raw `fetch()` 401 (sports.html ~660/675 → `App.fetchJSON`) + add server-side TTL refresh loop in `_warm_opportunities_cache` (ops_dashboard.py ~2020) | 7 |
| A2 | F#6 + F#7 + F#8 | Sports T- time-awareness (client `deriveStatus` from `starts_at` + duration; sort LIVE→scheduled→DONE; demote DONE) + suppress edges/EV for `uniform_prior` placeholder MDL=50.0 (mlb.py `_score_one` + sports.html) + EV¢/EV% source consistency | 7 |
| A3 | F#14 | `/api/audit-trail/summary?window=24h\|7d` server-side counts (overrides / kill-switch / rejected / blocked-risk-checks incl. gz archives) + rewire audit.html tiles | 6 |
| A4 | F#20 | Risk surface: fold `data/equities_value_*ledger.json` holdings + nav_history into `/api/risk-report` (ops_dashboard.py:2690-2746) and `_compute_risk_series` (portal_routes.py:881-997) | 6 |
| A5 | F#22 | Risk-gates panel: snake_case→CamelCase layer mapping + KillSwitch history from PG `sibyl_events` channel='kill_switch' (portal_routes.py:3837-3914) | 6 |
| A6 | F#37 | `User=sibyl` + `Environment=HOME=/home/sibyl` + absolute uv path in `deploy/systemd/sibyl-{autopilot-retrain,retrain-mlb,retrain-nhl}.service`; PR body must flag the gmk deploy step (sudo cp + daemon-reload) | 5 |
| A7 | F#52 interim | Label the futures paper book synthetic: suppress/annotate AVG ENTRY on /portal/futures when fills are the 50¢ placeholder (futures_panel.py:131-161 + futures.html:135-137) | 4 |

- [x] Enqueue A1–A7 on gmk (`sibyl dispatch enqueue`) — record task ids below.

## Bucket B — direct PRs (this session + follow-ups, in order)

### PR-1: Portal deep links — hash sub-locator parser + PAGES drift gate (F#1, F#2, enables F#3 later)
**Files:** Modify `src/sibyl/monitoring/static/portal/js/portal.js:14,47-52,123-136,681`; Modify `src/sibyl/monitoring/portal_routes.py` worklist link builders (~6520, 6558); Create `scripts/check_portal_pages_drift.py` + `tests/unit/scripts/test_check_portal_pages_drift.py`; Modify `justfile` (pre-push recipe, next to check_portal_api_drift).
- [ ] Parser: strip leading `#`, split page from sub-locator on first `?` (canonical `#page?key=val`) AND tolerate legacy `#page#fragment` (split on first internal `#`). Route via `navigate(page, {sub})` → `bootPage(page, sub)`.
- [ ] PAGES: derive from sidebar DOM (`document.querySelectorAll('.nav-link[data-page]')` or href scrape) so index.html (20 pages, server-synced) is the single source; reconcile PAGE_KEYS/G_PAGE_KEYS.
- [ ] Worklist producers: emit `audit?ticket=N`, `live?rec=N`, `architect?lesson=N`.
- [ ] Drift gate: script asserts server `PAGES` keys == index.html nav set; wire into `just pre-push` + test.
- [ ] Manual verify on gmk after deploy: deep-link `#sports`, `#audit?ticket=1519` routes to Audit.

### PR-2: Equities books read the value ledgers everywhere (F#9, F#10, F#11, F#12)
**Files:** Modify `src/sibyl/monitoring/ops_dashboard.py` (`_parse_equities_value_ledger`, read_paper_states 2a-eq glob, `/api/strategies` paper-book section); Modify `src/sibyl/monitoring/portal_routes.py` (`/api/portal/equities-horizons`); Tests in `tests/unit/monitoring/`.
- [ ] `_parse_equities_value_ledger`: carry `ts` into pnl_history entries; set `version` from ledger `model_dir` basename; compute sharpe/sortino/max_dd via existing `_compute_metrics`; leave win_rate None when underivable (render "—").
- [ ] 252d: probe bare `data/equities_value_ledger.json` (horizon from `max_holding_days`), add `paper_equities_252d_state.json` to seen_files.
- [ ] `/api/portal/equities-horizons`: read value ledgers (or reuse `reader.read_paper_states()` rows), emit equity_cents/open_positions/pnl_history.
- [ ] `/api/strategies`: derive paper-book rows from `reader.read_paper_states()` instead of raw glob (kills the +$2.49 90D rows, the FILLS 0, and the zombie `paper_equities` row).
- [ ] Tests: residual stub + value ledger → ONE row with ledger numbers; bare-252d ledger parsed; ts present in pnl_history.

### PR-3: Stop unit tests polluting prod PG + promote idempotency (F#31 code part; unblocks C3 purge)
**Files:** Modify `src/sibyl/research/tournament.py` (~643-691); Maybe `tests/unit/research/conftest.py`; Tests.
- [ ] Gate LessonsStore().write + ChatActions().record_auto_executed on `SIBYL_TEST_MODE != "1"` (tests/conftest.py:17 sets it) — or autouse monkeypatch fixture.
- [ ] Idempotency: `auto_promote_eligible` skips promote+emit when registry status already `shadow_production`.
- [ ] Test: with SIBYL_TEST_MODE=1, auto_promote writes nothing to LessonsStore/ChatActions; double-call promotes once.

### PR-4: Weather/sports contract universe refresh + expired-contract filter (F#17, F#18)
**Files:** Modify `src/sibyl/cli/factory.py` (extract `_discover_weather_fresh` 1556-1584 into a refresher per the crypto `_make_refresher` pattern 1431-1442; same for MLB/NHL/NFL generators 1467-1524); Modify `src/sibyl/execution/live_trader.py` (`_settle_expired` removes settled ids from `contract_ids` per the 2776 pattern; pre-scan drop of contracts with event date < today-1 UTC via domain parser metadata, fail-open on unparseable); Tests reproducing settle→re-fill churn.
- [ ] This is the trading hot path: unit tests required for (a) refresher wiring fires with `contract_refresh_interval_seconds`, (b) settled contract never re-signaled, (c) past-dated contract dropped, unparseable kept.

### PR-5: IB Gateway pre-restart hardening + broker panel downtime (F#48 fix part, F#50)
**Files:** Modify `deploy/systemd-user/sibyl-ibgateway-pre-restart.service` (replace `Requires=ibgateway.service` with `ExecCondition=systemctl --user is-active --quiet ibgateway.service`; bound the restart loop; skip/defer the Saturday 03:14 UTC IB-maintenance fire); check `ibgateway.service` into `deploy/systemd-user/` with `StartLimitIntervalSec=0` on the *gateway* (currently gmk-only); Modify `src/sibyl/monitoring/ops_dashboard.py:3008-3050` (`down_duration_s`) + `static/portal/pages/live.html:340-365` (date when >24h, "down 3d (N fails)").
- [ ] PR body: gmk deploy steps (cp to ~/.config/systemd/user + daemon-reload) — user-scope, no sudo.

**Commit/PR mechanics for all Bucket B:** worktree via `scripts/new-claude-session.sh <tag>` (never main checkout); `git -C <worktree>` if the pretool guard misfires; sync-before-commit BLOCK hook → doc-sync check first, then user `!git commit` or authorized toggle; `just pre-push` before push; `just safe-merge` after green.

## Bucket C — gmk operator actions (no PR can do these)

- [x] **C1 (URGENT, before 23:14 EDT tonight):** `systemctl --user stop sibyl-ibgateway-pre-restart.timer` on gmk so tonight's fire can't re-kill the Gateway. Then (operator-present): `systemctl --user reset-failed ibgateway.service && systemctl --user start ibgateway.service`; expect FULL auth (paper DUQ819212, ≤3 login attempts, paper pw ≠ live); verify `/tmp/sibyl-ibkr-connectivity.json` green in ~2 min. Timer stays stopped until PR-5 deploys.
- [ ] **C2:** `sibyl model promote economics_bayesian_v3 --to-status production` + `sibyl model export-json` on gmk (F#34). Verify paper-soak economics leaves NOT_IN_SOAK; tomorrow page model age populates.
- [ ] **C3 (after PR-3 merges + deploys):** purge fixture pollution from prod PG — backup first (`pg_dump -t chat_actions -t ...`), then `DELETE FROM chat_actions WHERE kind='PROMOTE' AND payload::text LIKE '%m_plain%' OR ... requested_by='auto:tournament' AND payload->>'model_id' IN ('m_plain','m_dlok','m_dlby','m_p2','m_strong','m_loose','v7-orphan','equities_v7c')` + matching auto_promotion lessons rows + registry status reset for the 8 fixture ids. Operator approval before DELETE.
- [ ] **C4 (after each merge):** gmk `git pull` + `systemctl --user restart sibyl-dashboard.service` (no auto-reload); system-scope units need `sudo cp` + `daemon-reload`.
- [ ] **C5 (separate session):** tournament variants dead leaderboard (F#24/F#25) — interactive gmk diagnosis (NaN-by-prefix inside the root/system-scope env, unit-scope migration decision). Not dispatchable.

## Deferred (out of P1 scope)
- F#52 full futures price feed (L, design round of its own; A7 ships the interim label).
- All P2/P3 findings — candidates for a later TODOS.md `(auto-dev)` batch once this wave lands.
