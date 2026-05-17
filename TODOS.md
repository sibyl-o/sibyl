# TODOS

Operator-visible todo list. Update by checking off items as they ship, not by deleting (preserves the audit trail). Add new items with a date and a link to where they came from.

---

## Open — Session 2026-05-17 (Session 4 of parallel plan + audit-flagged hygiene)

Continuation of `~/.claude/plans/make-sure-we-re-on-functional-manatee.md` Session 4. Shipped items 5, 6 (already merged before session), 12, 14, 15, 16, 17 (operator-side verified). Open items below were flagged by today's gmk audit-pipeline run.

**Shipped this session**:
- [x] **Session 4 items 12 + 14** → PR #156 merged. CI gate + V1 retrain drift closeout (see `Closed` section below).
- [x] **Session 4 item 15** — gmk audit pipeline run with `SIBYL_AUDIT_ENFORCE_PROD=1`. Captured by today's run: 57 ok / 0 info / 15 warn / 2 block_deploy. Most WARNs gated on OTHER session items (1, 2, 4). New surfaced items below.
- [x] **Session 4 item 16** — borg + daily-digest re-verified. Both working end-to-end as of 2026-05-17. (Original verification was 2026-05-16; today's run confirmed.)
- [x] **Session 4 item 17** — gmk reconciliation via fast-forward. 28-commit gap closed; `sync_user_units.sh` installed 7 new timers; `uv sync --extra prod --frozen` removed 2 stale packages. gmk HEAD = `cdaf36e3` matches origin/main.

**Surfaced by today's gmk audit pipeline run (`SIBYL_AUDIT_ENFORCE_PROD=1`)**:
- [ ] **`models/registry_json_pg_consistency` block_deploy — 99 model(s) disagree across JSON/PG, 7 touch production/shadow.** This is the durable consequence of running with `SIBYL_REGISTRY_BACKEND` unset on gmk (defaults to JSON). The autopilot writes to JSON; some legacy code paths read PG. A reconciliation pass (one-shot script) + a decision on which backend is canonical (per ADR-005, PG is intended SOT, but JSON has been operational reality). Until decided, the block_deploy will recur every audit run on gmk.
- [ ] **`systemd/timer_drift` warn — `sibyl-equities-rebalance.timer` last fired 2026-05-01 (16 days ago).** Weekly cadence (Fri target) but missed last 2 cycles. Either re-cadence the timer (check unit's `OnCalendar=`), confirm the equities-rebalance routine has a working consumer, or document expected lull period.
- [ ] **`domains/ingestion_to_model_wiring` warn — `economics`: no live model in registry.** Status not in `['candidate', 'production', 'shadow_production']`. Per ADR-004 §7 promotion gate, economics needs operator `/promote_from_shadow` or an autopilot retrain to publish a candidate.
- [ ] **`flywheel/tournament_liveness` warn — `tournament:crypto` leaderboard missing.** Same root cause as Session 2 plan item 2 (Crypto v17 cohort registration). Will close when that lands.
- [ ] **`festina/source_artifacts` 9× warn.** Same root cause as Session 1 plan item 1 (OCaml IPC writers for `vol_term`/`vrp`/`stress_headroom`) + Session 2 item 2 (cohort registration). Will close when those land.

**Item 20 pre-work captured 2026-05-17** (defer actual cuts to ~2026-08 quarterly review per `project_phase_b_operator_only_items.md`):
- Lessons-ROI by routine source (last 30d): `positions-reconcile` 1684, `anomaly_subscriber` 288, `pipeline_audit` 85, `tournament` 60, `kill_switch` 38, `explain-consumer` 22, `weekly_synthesizer` 14, `pipeline_audit_probe` 12, `daily-memory-sync` 9, `recurring-detector` 5.
- Routines writing **zero lessons over 30 days**: `01-morning-health`, `02-pre-festina-check`, `03-post-execute-review`, `04-eod-pnl`, `05-weekly-meta-review`, `06-online-learning-eval`, `07-research-audit`, `08-research-hypothesis`, `09-research-tournament`, `10-research-producer` (all 3 modes), `11-research-digest`, `17-auto-deprecate-lessons`, `18-pnl-truth-daily`, `19-zombie-trader-sweep`, `21-settlement-stream-health`, `22-cross-domain-tournament-digest`. Note: "zero lessons" ≠ "zero ROI" — many emit Telegram alerts or other side-channel outputs. The August review should weight by claude-budget consumption × operator-perceived value, not just lessons count.
- Audit `routines/llm_budget` line-count metric (23 > 15 cap) over-counts: 12-chatops-consumer fires 1440×/day but is shell-only; the cap is about claude-CLI invocations per day, not crontab line count. The check's threshold semantics need a follow-up (count claude-bearing routines, not all lines).

---

## Open — Session 2026-05-16/17 (Phase B §E closeout — PR-E5 + PR-E6)

Continuation of the §E bucket from `~/.claude/plans/yes-read-everything-in-smooth-babbage.md`. Auto-memory: `project_2026-05-16_phase_b_e5_e6.md`.

**Shipped this session (2 new PRs opened, 1 lint fix)**:
- [x] **PR-E5: feature_schema.json substrate (Phase B #22, audit F3)** → PR #150 open. `src/sibyl/models/feature_schema.py` + 26 tests. Atomic write via `.tmp` + `Path.replace()`. Predict-time validate raises on missing/unknown/None-for-non-nullable; dtype validation deferred to a static CI gate. Lint fix pushed (ruff I001 import sort that local check missed after a branch-flip-and-rewrite — see auto-memory note).
- [x] **PR-E6: Futures paper service wired (Phase B #16, audit FE2 / ADR-003 Phase 1)** → PR #153 open. `FuturesStrategyConfig` + `create_strategy("futures", ...)` + `configs/paper_futures.toml` + `deploy/systemd-user/sibyl-paper-futures.service` + parquet series fetcher + 15 tests. Defaults to `series_source = "none"` boot-smoke mode so systemd unit can deploy "alive but inert" before the parquet pipeline lands.

**§E bucket status**: fully shipped. PR-E1 (#148), PR-E2 (#133), PR-E3 (#138), PR-E4 (#146), PR-E5 (#150), PR-E6 (#153). Plus prior §D verify-only batch (#126/#127/#129).

**Open follow-ups created by this session** (not blocking; each is its own PR):
- [ ] **Per-trainer `feature_schema.json` emission** — 7 follow-up PRs (equities/crypto/nfl/mlb/nhl/weather/economics). Each trainer writes the schema alongside `metadata.json`; each predictor reads + validates at `predict()` startup. Graceful for pre-PR models (read returns None → warn).
- [ ] **Parquet continuous-series builder for futures** — `scripts/build_continuous_series.py` walks IBKR `OptionsDataWriter` / historical-bar parquet → emits `data/futures/<ROOT>_continuous.parquet`. Flip `series_source = "parquet"` in `configs/paper_futures.toml` when this lands; gmk operator runs `systemctl --user enable --now sibyl-paper-futures.service`.
- [ ] **EquityIndexBetaHedge wiring** — config knob `beta_hedge_enabled` exists but no-ops today. Needs ensemble-style composition in `create_strategy("futures", ...)`: TSMOM emits long/short notional → BetaHedge subtracts SPY beta.
- [ ] **"futures" domain plugin** — separate from strategy wiring. `create_domain_plugin("futures", ...)` would route futures contract IDs to a `FuturesPredictionModel`. Not required for TSMOM (signal-generator-only); needed for downstream prediction-quality-gate symmetry.

**Deferred (per `project_phase_b_deferred_strategic.md` auto-memory)**:
- [ ] **Phase B #13** — Per-domain `paper_soak_progress` panel (M, dashboard). Needs its own design discussion (per-domain settlement count? PnL? days elapsed?).
- [x] **Phase B #15** — OCaml IPC writers for `vol_term` / `vrp` / `stress_headroom` (L). All three writers + `sibyl-dx festina-write` CLI subcommand + `sibyl-dx-festina-writer.{service,timer}` shipped. `vol_term` from PR #160; `vrp` (mean(fitted_iv − market_iv) proxy) + `stress_headroom` (`-b·(1−rho)` SVI-wing-slope proxy) + CLI + 11-case alcotest from follow-up PR. Both proxies are clearly marked in module docstrings as "PROXY ONLY" — replace `vrp` once a spot-history feed lands, replace `stress_headroom` once a Heston/Rough-Heston tail simulator is wired in. Operator sets `FESTINA_OCAML_MODE=--live` in `/etc/sibyl/env` once the new writer timer is enabled on gmk.
- [ ] **Phase B #26** — Per-domain tournament runners (strategic L, was crypto-first). Substrate exists via `tournament_registry._FACTORIES`; what's missing is per-challenger inference + baseline seeding per domain.

**Operator-only (per `project_phase_b_operator_only_items.md` auto-memory)** — skip on future planning rounds:
- [ ] #27 routine consolidation (quarterly operator review, next ~2026-08)
- [ ] #28 Mac OpenClaw pairing (`npm i -g openclaw && openclaw devices pair ...`)
- [ ] #29 gmk worktree cleanup (`scripts/end-claude-session.sh <tag>`)
- [ ] #30 PG-backed dedup state for AnomalyToTicketSubscriber (explicit strategic stance: fresh-start is a feature)

---

## Open — Session 2026-05-16 (v0.3 → v0.4 → v1.0 release prep, Phases A-D)

User asked "current release is at 0.3. what do we need to do to get to 1.0 check gh". Answer landed as a 7-PR push + the v0.4.0 release tag + ADR-006 v1.0 GA criteria.

Plan: `~/.claude/plans/vast-sniffing-hickey.md` (0.3 → 0.4 → 1.0, with 12 mechanical acceptance criteria for 1.0).
Auto-memory: `feedback_branch_switch_hook_collision.md` (recovery pattern when the harness's branch-switch hook clobbers uncommitted work, now elevated as the load-bearing discipline for parallel sessions).

**Shipped this session (7 PRs + 1 release):**
- [x] **Phase A — versioning hygiene** → PR #132. `pyproject.toml` 0.1.0→0.4.0-dev (closes the 3-month stale-version lie), new `CHANGELOG.md` (Keep-a-Changelog format, v0.2/v0.3 backfilled), new `docs/RELEASE.md` (process doc).
- [x] **Phase B1 — v0.4.0 cut** → PR #134 + signed tag `v0.4.0` + [GH release](https://github.com/raold/sibyl/releases/tag/v0.4.0). Captures 1,915 commits from v0.3.0→HEAD (~3 months, +1.7M lines): 7th domain (Equities + Festina ADR-002), 4 new exchanges, OCaml DX engine (199 files), autonomous learning ADR-005, multi-domain fanout ADR-004, futures overlay ADR-003, ChatOps × Portal, production hardening from 2026-05-13 outage.
- [x] **Phase B2 — `scripts/release.sh`** → PR #135. Idempotent automated release pipeline: validate version arg → bump pyproject → promote CHANGELOG [Unreleased]→[X.Y.Z] → commit → sign tag (Yubikey) → push → `gh release create`. Closes 1.0 criterion C9.
- [x] **Phase D — ADR-006 v1.0 GA criteria** → PR #137. 12 mechanical acceptance criteria (C1-C12) with verification commands. No vibes-based "1.0 by July" — twelve gates.
- [x] **Phase D — P1-8 ibgateway pre-restart timer** → PR #136. Daily 03:14 UTC controlled restart, 30min before IB's mandatory clean exit at 03:44 UTC.
- [x] **Phase D — OpenAPI spec drift fix (C10)** → PR #140. 12 missing routes documented + 6 signature drifts fixed + `scripts/check_portal_api_drift.py --strict-added` wired into CI lint (test.yml).
- [x] **Phase D — P0-C settings.html stored-XSS sweep (C2)** → PR #141. `StatCard.render` now escapes all caller-supplied opts; safeClassName allowlist for `valueClass`. ~50 callers protected for free.

**Wrap pass 2026-05-16 PM (operator items + bookkeeping)**:
- [x] **P1-E + P1-F closed** (above — claude CLI verified working, borg repo initialized on gmk).
- [x] **Branch hygiene confirmed clean** (no worktree-agent-* branches anywhere).
- [x] **C4 verified holding** — zero `kill_switch_trip` events on gmk since PR #123 merged 2026-05-15 02:34Z (via `journalctl --since 2026-05-15`). C4 counter is genuinely accumulating, not a leaderboard lie.
- [x] **v8c soak status** — day 23/28 (started 2026-04-23, 4-week target ends ~2026-05-21). IC=0.1115 vs v7=0.1391 (80% of baseline, still inside the "tracking" band per ADR-002 §5). Two v9 candidates (`v9_20260428` IC=0.151, `v9_20260430` IC=0.173) sit `candidate` status awaiting full 6-metric gate.
- [x] **Festina cadence healthy** — `sibyl-festina-v7-bootstrap.timer` last fired 2026-05-12 03:09, next 2026-05-18 22:03 (weekly cadence intact). Daily backfill/UW-scoring/partial-IC/cohort timers all green.
- [x] **R-ingestion port cleanup** (#5 from this wrap pass) — 14 NFL/NHL R-script + db.py defaults migrated from legacy `localhost:5544/devdb01` → `localhost:5433/sibyl` (matches Mac dev Docker container `sibyl-db-1`, `.env.example` truth). NFL/NHL READMEs updated. Hardcoded train_nhl.R + train_nfl.R now env-overridable. Cosmetic-only on gmk (env vars override on prod), but unblocks NFL R-ingestion on Mac dev without env exports.

**Remaining for v1.0** (calendar-time or operator-decision; no more code work needed for these):
- [ ] **C4 + C5 — 30-day soak window** — clock started 2026-05-16. v0.4.0 must run on gmk without P0/P1 incident through ~2026-06-15. Any P0/P1 → reset counter.
- [ ] **C8 — GitHub Pro ($4/mo)** — required for rulesets → enforce signed commits + required CI checks + force-push protection on `main`. Or operator waiver documented in this file. **Same item as the 2026-05-15 security-audit entry below.**
- [ ] **C11 — `uv run pytest tests/integration/`** must pass on devdb01. Needs devdb01 PostgreSQL access; not runnable from Mac alone. Verify before cutting v1.0.0.
- [ ] **C12 — product evidence** — ≥1 paper-trading domain promoted to `shadow_production` status (currently Equities v8c is in shadow soak since 2026-04-23; counts if status === shadow_production at v1.0 cut time).
- [ ] **Phase E — v1.0.0 cut** — after C1-C12 all pass, run `scripts/release.sh v1.0.0` per ADR-006. Bump CHANGELOG, sign tag, GH release. ETA earliest 2026-06-15.

**Deferred to v1.1 (per ADR-006 §"Out of scope for v1.0")**:
- [ ] **P1-B env split** — `/etc/sibyl/env.secrets` + `env.config`. Larger infra change; would have prevented the PR #65 permission cascade from 2026-05-13. **Postmortem P1-5.** Defer unless an incident warrants.

**Pattern observation worth one more session**:
- [ ] **Write-path-only-fix anti-pattern audit** — recurred FOUR times (PR #71/#78/#80/this-session-#123). A `scripts/check_observability_pairs.py` linter — verify every write to `sibyl_events` or `audit_trail` has a corresponding read path in `portal_routes.py` or `ops_dashboard.py` — would close this systemically. Listed in ADR-006 §"Revisit triggers" as a candidate C13 for v1.1 readiness.

---

## Open — Session 2026-05-15 PM (repo security tightening)

5-item GitHub-repo security audit prompted by "anything we need to tighten security of the repo itself on gh? im using pgp and yubikey for commits". Auto-memory: `feedback_github_security_tier_gating.md` (records the API-silent-no-op gotcha I learned the hard way).

**Shipped this sub-session** (12 PRs total across the day; 3 new this batch):
- [x] CVE dep bumps — urllib3 2.6.3→2.7.0, python-multipart 0.0.26→0.0.28, mako 1.3.11→1.3.12. All 5 HIGH dependabot alerts closed → shipped via PR #108
- [x] Actions SHA-pinned in workflow YAML — 21 `uses:` lines across `ci.yml`, `test.yml`, `ci-fail-dispatch.yml`. Blocks the tj-actions/changed-files supply-chain attack class. → shipped via PR #109
- [x] Settings flip: `delete_branch_on_merge=true` → applied directly via `gh api`
- [x] Settings flip: squash-only merging (`allow_merge_commit=false`, `allow_rebase_merge=false`) — matches the actual merge pattern, avoids accidental non-linear history → applied via `gh api`
- [x] `gitleaks` pre-commit + CI gate — replacement for GHAS-gated secret scanning push protection. Pre-commit hook (`gitleaks/gitleaks rev v8.30.1`) + CI job (`gitleaks-action SHA-pinned`) + allowlist (`.gitleaks.toml`) for the test-token + uv.lock + audit-snapshot dirs. → shipped via PR #111

**Documented gotcha (saved to auto-memory)**: GitHub API silently no-ops PATCHes to `security_and_analysis.secret_scanning_push_protection.status` and `actions/permissions/workflow.sha_pinning_required` when the plan tier doesn't support them (private + Free returns 200 OK but field stays disabled/null). Always re-read the field to verify a settings flip took effect. My earlier claim that secret scanning push protection is "free for private repos as of 2024" was wrong — that announcement was for **public** repos; private still requires GHAS ($21/mo per active dev).

**Open items from the security audit (operator decisions, $)**:
- [ ] **Consider GitHub Pro ($4/mo)** → unlocks rulesets → required signed commits on `main` + required CI checks for merge + force-push protection on `main`. Highest-ROI security upgrade for a Yubikey-signing user — your signatures are *observable* (verified badges) but not currently *enforceable*. The 2 write-access collaborators (`jtyree`, `jixo434`) can push directly to main with unsigned commits today.
- [ ] **Audit `jtyree` + `jixo434` write access** — both have direct-push to main. Downgrade to `triage`/`read` if they only review; keep `write` only if they're actively committing.
- [ ] **GitHub Advanced Security ($21/mo per active dev)** — would unlock CodeQL static analysis + full historical secret scanning + push protection at the GitHub-native layer. **Defer** unless threat model changes; `gitleaks` + `mypy` + `ruff` cover most of what GHAS would catch for now.

**Verified OK (don't re-check)**:
- Workflow default token: `read` (least privilege) ✅
- `can_approve_pull_request_reviews: false` ✅
- 0 webhooks, 0 deploy keys ✅
- 0 repo-level secrets stored ✅
- `delete_branch_on_merge: true` now ✅
- Squash-only merge ✅
- Actions SHA-pinned in workflow files ✅
- `gitleaks` pre-commit + CI gate ✅
- Dependabot alerts: 0 HIGH open (was 5 before this session) ✅

---

## Open — Session 2026-05-14/15 closeout (dashboard re-audit + 9-PR cascade)

Captured by `docs/audits/2026-05-14/` (8-workstream audit deliverable, PR #87) + this session's 9 merged PRs (#87, #89, #90, #92, #93, #94, #98, #101, #102). All audit findings, gap matrix, and prioritized P0/P1/P2 list are in `docs/audits/2026-05-14/00-summary.md`. Plan file: `~/.claude/plans/vast-sniffing-hickey.md`.

**Shipped this session** (production halt panel reading correctly, OCaml CI green again):
- [x] P0-A halt panel `sibyl_events` join → shipped via PR #89 + #92 (case fix) + #93 (reason mapping)
- [x] P0-B `ibgateway.service Restart=always` → shipped via PR #90
- [x] OCaml `maintainer`/`authors` opam metadata → shipped via PR #98 (red-on-every-PR baseline gone)
- [x] Alpha-decay time-bomb test → shipped via PR #94
- [x] P1-A integration test fixture sweep (endpoint_smoke 12/12, settlement 2/2, IBKR 11/11) → shipped via PR #101 + #102
- [x] P2-E `monitoring/README.md` `healthy` → `is_healthy` → shipped via PR #101
- [x] P2-F ADR-002 audit-trail wording (Festina uses `FestinaRunRepository` + `sibyl_events`, not AuditTrail) → shipped via PR #101
- [x] P2-G CLAUDE.md "3 of 9 audit events wired" stale claim removed (all 9 wired in PR #78) → shipped via PR #101

**Operator-only (need interactive access on gmk)**:
- [x] **P1-E claude login on gmk** — verified working 2026-05-16: `~/.local/bin/claude` (login-shell PATH), `~/.claude/.credentials.json` updated 2026-05-16 10:19, `sibyl-daily-digest.service` ran cleanly at 09:01:10 EDT (`[daily-digest] ok`). Was already closed; earlier "command not found" was non-login-shell PATH only.
- [x] **P1-F borg init on gmk** — initialized `/home/sibyl/backups/borg-repo --encryption=none` (matches `BORG_UNENCRYPTED=1` in `/etc/sibyl/borg.env`) on 2026-05-16; one-shot `systemctl start sibyl-borg-backup.service` succeeded: 51,290 files, 2.05 GB → 1.08 GB dedup in 39s. Daily 03:30 timer unblocked. Closes DR gap that was active since 2026-05-13.

**Medium follow-ups (each is a separate scoping pass)**:
- [x] **P0-C settings.html stored-XSS sweep** — escape `delta`/`title`/`value`/`subtitle` in `StatCard.render` via shared `escapeText()`, plus `safeClassName()` allowlist for `valueClass`. All ~50 StatCard callers across 13 pages protected automatically. → shipped via PR #141 (2026-05-16)
- [x] **P1-C kill-switch re-trip-on-restart loop** — NOT actually a reset-script race. Real cause: LiveTrader's reconciliation loop refreshed BALANCE but not POSITIONS, so every cycle reported N "Missing position" critical discrepancies → 3-round trip. Fix: `tracker.open_positions` property + `update_local_state(positions=...)`. → shipped via PR #123 (2026-05-15)
- [x] **P1-D ibgateway pre-IB-protocol-exit timer** — new `sibyl-ibgateway-pre-restart.service` + `.timer` @ 03:14 UTC daily. Controlled restart 30min before IB's daily clean exit. → shipped via PR #136 (2026-05-16)
- [ ] **P1-B env split** — Separate `/etc/sibyl/env.secrets` (root-only) from `/etc/sibyl/env.config` (root:sibyl readable). Larger infra change; would have prevented the PR #65 permission cascade from the 2026-05-13 outage. Postmortem P1-5. **Deferred to v1.1** per plan (LARGE — 71+ systemd EnvironmentFile= refs + boot validator + operator coord on gmk).

**Backlog (not blocking; defer)**:
- [x] **P2-A `scripts/sync_stats.py`** — keep CLAUDE.md numeric block accurate. → shipped (a parallel session added this; visible at `scripts/sync_stats.py`).
- [x] **P2-B OpenAPI spec drift** — 8 (now 12) routes live but absent from `docs/api/portal_openapi.yaml`. All 12 routes now documented + 6 signature drifts fixed; `scripts/check_portal_api_drift.py --strict-added` wired into CI lint job. → shipped via PR #140 (2026-05-16)
- [ ] **P2-C postmortem P2-9/10/11/12** — all MISSING in code. Re-prioritize after the medium follow-ups land.
- [ ] **P2-D postmortem-action integration test coverage** — add tests for P1-5/P1-6/P1-8 once those land in code.

**Pattern observations worth carrying forward** (two recurring failure modes this session surfaced):
- [ ] **`scripts/check_test_api_drift.py` linter (P3, new finding)** — compare mocked attribute names in `tests/` against the live module's symbol table; fail when `monkeypatch.setattr(mod, "x", ...)` references a name no longer exported. Would have caught all 3 layers of IBKR test rot (kwarg → `_probe` attr → `tick()` method) in CI rather than the manual integration-run that surfaced them today.
- [ ] **Write-path-only-fix anti-pattern audit** — every observability write should be verified to have a corresponding read path consume it. PR #71 (KillSwitch → sibyl_events) wrote but didn't connect the dashboard; PR #78 wired AuditTrail event types but the dashboard event-type filter UI doesn't exist; PR #80 fixed the freshness write but the panel wasn't re-pointed. Worth one fleet-wide sweep.

---

## Open — Session 2026-05-10 closeout (8-stream PR campaign)

Captured by `docs/SESSION_LOG.md` "8-Stream Closeout — 2026-05-10" + PR #26 + Serena `handoff/session_handoff.md` + auto-memory `project_session_closeout_2026-05-10.md`.

- [x] **gmk reconciliation** — verified 2026-05-17: divergence had resolved organically (gmk 0-ahead, 28-behind origin/main). Fast-forward applied: `git pull --ff-only` + `bash scripts/sync_user_units.sh` (24 unit files installed/updated incl. 7 new timers: opam-maintenance, runner-health, runner-work-cleanup, runner-zombie-check, sibyl-dispatch-worker, sibyl-ibgateway-pre-restart, sibyl-zombie-check) + `uv sync --extra prod --frozen`. Local `models/registry.json` diff (4 experimental crypto autopilot snapshots) backed up to `/tmp/registry.json.gmk-backup-20260517T164020Z` before reset — discarded because each model has its own `metadata.json` and the autopilot re-registers on next training cycle. gmk now at `cdaf36e3` (matches origin/main incl. PR #156). The `gmk-revalidations-persist-fix.patch` is no longer needed (organic resolution superseded it). → shipped via Session 4 operator-side, item 17.
- [ ] **Stream 8 go/no-go** — `Position.domain required` boundary refactor (124+ Position constructor sites + ~108 test patches). The reconciled plan called it OPTIONAL. Defer until a specific bug warrants the tightening, OR ship as a discrete day-of-work refactor.
- [x] **Branch hygiene cleanup** — verified 2026-05-16: zero `worktree-agent-*` branches remain on local OR origin (`git branch -a | grep -c worktree-agent- = 0`). Already cleaned by an intermediate session. No further action.
- [x] **V1 retrain drift audit** — root cause: FMP `/stable/` route Premium-gates `period=quarter` on cashflow / ratios / key-metrics endpoints; the 2026-05-10 v9 retrain ate silent 403s → NaN-filled fundamentals → Boruta pruned 370 features. Fix `8ab57970 fix(ingest): FMP fundamentals to period=annual` flipped the ratios + key-metrics + cashflow callers to `annual`. The fmpfix retrain (`equities_v9_20260510_fmpfix`) restored canonical metrics: rank_ic 0.207 (+49% vs v7), IR 1.44 (+36% vs v7 1.056), hit 98.65%, long_short_return 19.0%, 78/542 features kept after Boruta. **Durable answer**: `period=annual` is the right cadence for 252d-horizon value factors — quarterly noise doesn't move the ranks, and annual is free-tier-stable. Auto-promote posture preserved (`status=candidate` in registry, eligible for `shadow_production` after gmk-side metric replay). Two `_ingest_growth` sites at `ingestion.py:672` + `ingestion.py:1313` still pass `period="quarter"` but the fmpfix retrain proved they're not load-bearing — leave for a follow-up that confirms via FMP support whether `financial-growth` is free-tier-quarterly. Documented in `cashflow_fetcher.py` module docstring. → shipped via PR (item 12 of session-4 plan, 2026-05-17)

---

## Conventions

- Source of new items: every session-closeout PR adds a section here with backlinks to the SESSION_LOG entry + auto-memory note that captured the context. The next session reads TODO bullets and dives back into the source docs as needed.
- One-glance scannable: each bullet is one operator action with enough context to know "what does shipping this look like". Detail lives in the linked sources, not here.
- Preserve audit trail: when a TODO ships, mark it `[x]` and add a `→ shipped via PR #N` annotation, don't delete. Move to the bottom under `Closed` after a few sessions if the file gets long.

---

## Closed

(none yet)
