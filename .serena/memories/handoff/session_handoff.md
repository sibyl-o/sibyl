# Session Handoff — 2026-05-22 / 2026-05-23 (dashboard 5th-pass audit + AU follow-ups + red-main fixes)

Mac-side session that consumed the remote `/ultraplan` dashboard audit (PR #356), shipped the three operator follow-ups it spawned, and then did a deep clean: red-main fixes (PR #358), AU-FOLLOWUP-4 root-cause fix (PR #360), plus a couple of latent bugs surfaced along the way. The prior handoff at 2026-05-17 is archived at `handoff/_archive/session_handoff_2026-05-17_festina_empty_scores.md`.

## PRs — what landed, what's open

| PR  | Status                  | Title |
|----:|:-----------------------:|:------|
| #356 | MERGED `8c4acff1` | XSS linter + infra-JS sink fixes + visual-audit registry drift |
| #358 | OPEN (CI green expected) | fix(red-main): lint F821/F401 + typecheck + non-domain tests |
| #360 | OPEN (depends on #358) | fix(live-trader): mirror settle_contract on paper client (AU-FOLLOWUP-4) |

Operator handles merges; #358 should land first (unblocks main CI), then #360 (AU-FOLLOWUP-4 root-cause fix).

## What got built

### Operator follow-ups from the remote `/ultraplan` audit (PR #356)

The remote session shipped the 5th-pass dashboard audit (`docs/audits/2026-05-22/00-summary.md`) and produced three operator follow-ups it could not perform itself. All three closed in this session, on top of the same PR branch.

- **AU-22-OP-1 — refresh gmk dashboard-audit baseline.** Hit two surprises: (a) the unit is **system-scope** at `/etc/systemd/system/sibyl-dashboard-audit-hourly.service`, not `--user` as the TODOS instruction said; (b) the runner script crashed every hour since PR #70918794 (the unit's first commit) with `HOME: unbound variable` because systemd doesn't propagate HOME to root system-scope services and `set -u` aborts. **No audit cycle had ever produced output.** Fixed `scripts/dashboard_audit_runner.sh` with a one-line `: "${HOME:=/home/sibyl}"` default. Baseline refreshed at `data/dashboard-audit/20260522T193906Z/` (sym-linked as `baseline`) via `sudo -u sibyl HOME=/home/sibyl bash …/runner.sh`. Only 12 PNGs landed on first run (gmk's main was pre-AU-22-3 still hardcoded at 12 pages); next hourly cycle picked up the full 17 once gmk pulled main.

- **AU-22-OP-2 — `reconciliation_auto_fix = true` in paper-crypto/nhl TOMLs.** Audit doc + `factory.py:2254` comment both say `[risk]`, but `reconciliation_auto_fix` lives on `TraderConfig` (`schema.py:765`) and `live_trader.py:1531` reads it from `self._config` which is the trader config. A `[risk]` key would have been silently dropped. Placed under `[trader]` where the code actually reads it. Operator restart of `sibyl-paper-{crypto,nhl}.service` was the post-merge step.

- **AU-22-OP-3 — wire `check_innerhtml_escapes.py` into CI.** 9-line stanza pasted into `.github/workflows/test.yml` between `Test-time API drift lint` and `Pane → FastAPI route drift lint`. Linter exits 0 against the branch (18 grandfathered in-scope sinks). GitHub App couldn't modify workflow files; that's why this was an operator follow-up in the first place.

### Red-main fixes (PR #358)

`origin/main` was failing on lint, typecheck, and the test (non-domains) shard. All six failures were merge-time artifacts that slipped through because `ruff check` exited 1 on the first two and short-circuited the rest of the lint/format/typecheck/test pipeline.

| Bug | Site | Root |
|---|---|---|
| F821 `_run_equities_walk_forward` undefined | `retrain_loop.py:534` | PR #340 wired the call; helper was never defined. Mirrored `scripts/freeze_baseline.py::_run_equities` so freeze step + autopilot canary produce identical metrics. |
| F401 `Position` unused | `cli/factory.py:30` | Dead import. |
| `compute_shadow_pnl`/`write_shadow_pnl` missing | `festina_cli.py:471` | PR #351 chose #334's class-based `shadow_pnl` API; CLI still imported #316's function-based one. Removed the broken `backfill-shadow-pnl` subcommand (had zero callers; the maturity flow at `sibyl festina mature` covers realized P&L). |
| `train_impl(horizons=…)` rejected | `cli/__init__.py:738` + 2 tests | PR #347/#351 shipped the `--horizons` CLI flag + tests but not the function signature. Added `horizons: str \| None` to `train_impl`, parse comma string → sorted-unique tuple → `multi_horizon_set` on `EquitiesTrainerConfig`, flip `multi_horizon=True` when set. |
| `paper-book` 404 | `test_each_page_fragment_returns_200[paper-book]` | PR #351 consolidation dropped `paper-book.html` for `paper-trading.html`. Parametrize entry was leftover; removed. |
| `db.transaction.call_count != 1` | `test_single_transaction_spans_run_and_shadow` | 2026-05-21 audit added `FestinaShadowPnL.seed_run` outside the I6 atomic block (intentionally best-effort — its failure must not poison the run-row write). Test now mocks `FestinaShadowPnL` so the I6 invariant assertion holds. |

Also formatted 8 unrelated files where `ruff format` drift had accumulated while `ruff check` was short-circuiting CI. Pure cosmetic reflow; without this, `ruff format --check` would have been the next CI red after the lint fixes.

### AU-FOLLOWUP-4 root-cause fix (PR #360)

`LiveTrader._settle_expired` called `pnl_tracker.settle_contract` on expiry but never the matching paper-client method. PnL dropped the position; the paper client's `_positions` dict still showed `quantity > 0`; the next hourly reconciliation flagged it as a phantom on the broker side (`local=none exchange='YES N'`) and tripped the kill switch.

Same root cause as AU-FOLLOWUP-1's symptom AND AU-FOLLOWUP-4's documented divergence ("PaperMarketClient ended up with 1 phantom position during a single paper-crypto session while PnLTracker shows 0").

Fix: `hasattr(self._client, "settle_contract")`-gated mirror call inside `_settle_expired`. Real exchanges (Kalshi/IBKR/Polymarket) don't expose a settle hook — their `get_positions()` reflects settlement venue-side — so the gate scopes the call to `PaperMarketClient`. Two regression tests (`test_paper_client_settle_mirrored_on_expiry` + `test_real_client_settle_not_called`) cover both branches.

### Audit page errors triaged

The post-merge audit run flagged three page errors. None were real bugs:

- **cicd** ok→error regression: `ERR_NETWORK_CHANGED` × 10 — Playwright/Chromium startup flake. Cleared on rerun.
- **paper-soak** + **paper-trading** 404 on `/pages/{name}`: dashboard service was running 2-day-old code (last restart May 21; PAGES dict added these in PR #351 on May 21). `systemctl --user restart sibyl-dashboard.service` fixed it. Lesson: dashboard service doesn't auto-bounce on `git pull`; the post-receive hook might be worth a follow-up audit.

### AU-FOLLOWUP-1 verification — CLEAN

Paper-nhl fired its first post-restart reconciliation cycle at 16:07:31 EDT and logged `Reconciliation CLEAN — all state matches exchange (0 discrepancies)`. Auto_fix had nothing to heal; the divergence pattern simply wasn't present this cycle. Combined with PR #360 (settle_contract mirror, prevents the divergence at its root), the audit thread is fully closed: AU-FOLLOWUP-1 self-heals if it ever fires, and AU-FOLLOWUP-4 stops it from arising in the first place.

## gmk deploy state (live as of session end, 2026-05-23 ~16:10 EDT)

- `git pull` brought `8c4acff1` onto main; ran into a non-fast-forward conflict from a local `sibyl-bot` cleanup_models commit + three untracked `data/backtests/*_production_baseline.json` files (identical to the rebased-in tracked versions; backed up + discarded).
- `sibyl-dashboard.service` restarted; 17/17 pages audit ok, 0 errors, 0 regressions after restart.
- `sibyl-paper-crypto.service` + `sibyl-paper-nhl.service` restarted with `reconciliation_auto_fix = true`. NHL ran its first reconciliation cycle CLEAN. Paper-crypto was bounced again at 15:45 EDT by something else (not me); first cycle now lands ~16:45 EDT but the trader was healthy at cycle 50 with no kill switch.
- `sibyl-dashboard-audit-hourly.timer` will start producing audit output for the first time since installation (was crashing on `HOME: unbound variable` every hour).

## Open follow-ups created this session

- **`[risk]` vs `[trader]` config doc cleanup.** The audit doc at `docs/audits/2026-05-22/01-tier1-runtime-verification.md §1.5` and the comment at `src/sibyl/cli/factory.py:2254` both say `reconciliation_auto_fix` lives under `[risk]`. They don't. Should be `[trader]`. A `[risk]` placement would silently no-op. Tracked inline in `TODOS.md` under AU-22-OP-2.
- **`compute_shadow_pnl`/`write_shadow_pnl` reconstruction.** Removed the broken `sibyl festina backfill-shadow-pnl` subcommand because its module-level functions don't exist post-#351 consolidation. The class-based `FestinaShadowPnL.seed_run` + `.mature` flow lives on (covers realized P&L via the maturity sweep), but if anyone needs the top-half-by-composite NAV roll-up across a window, that's a fresh implementation. Inlined the rationale into a comment block where the subcommand used to be.
- **Old SESSION_LOG.md backlog.** Last entry was 2026-05-10 (crypto trader unblock). 13 days of work uncatalogued in that file specifically — not worth backfilling speculatively. Today's entry is appended; future operators should add their own as work lands.

## Reading order for next session

1. `.serena/memories/handoff/session_handoff.md` — this file
2. `TODOS.md` — open items, especially the 4 unfinished items from 2026-05-19 backlog (Tier 1: E1, O1, F1; Tier 4: B1, O3)
3. `docs/audits/2026-05-22/00-summary.md` — 5th-pass audit findings (all shipped, retained for the pattern catalog)
4. PR #358 + #360 — likely landing while you're reading

## Branch hygiene

This session created two short-lived branches off main:
- `claude/red-main-fixes-2026-05-23` (PR #358)
- `claude/fill-divergence-fix-2026-05-23` (PR #360)

Both will be auto-deleted on merge by GitHub (repo has `delete_branch_on_merge = true`). The merged PR #356 branch `claude/dashboard-audit-rtyYK` was deleted at merge time.

## Auto-memories worth carrying forward

Added or updated under `~/.claude/projects/-Users-dro-rice-sibyl/memory/` this session:
- `feedback_settle_contract_mirror_pattern.md` — paper-mode-only client extensions need hasattr-gating so real-exchange paths stay clean; the `_settle_expired` pattern is the canonical example
- `feedback_systemd_root_no_home.md` — system-scope services run as root don't get HOME set by systemd; scripts using `$HOME` with `set -u` will crash
- `feedback_dashboard_no_auto_reload.md` — `sibyl-dashboard.service` doesn't restart on `git pull` post-receive; manual `systemctl --user restart` required for portal_routes / PAGES changes to take effect
- `project_2026-05-22_audit_closeout.md` — PRs #356/#358/#360 + the three open follow-ups
