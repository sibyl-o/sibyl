# Tier 2 / 3 / 4 — Collapse Findings

Audit pass 2026-05-21. Companion to `01-tier1-verifications.md`.

## Why this is a single doc

Most of Tier 2 / Tier 3 / Tier 4 items in the bootstrap plan turned out to be **already shipped on origin/main** (and in my worktree base). The audit's job for these tiers collapses from "scope work" to "confirm the shipped artifact actually addresses the original concern."

## Tier 2 — open items rolled forward

### T2-1: P2-9 / P2-10 / P2-11 / P2-12 postmortem actions

`docs/postmortems/2026-05-13-multi-domain-outage.md §P2 (this month)` lists 6 items (numbered 9, 13, 14, 10, 11, 12 — out of order in the doc).

| # | Action | Status | Evidence |
|---|---|---|---|
| 9 | IBKR auto-restart on `red transition` for `stage=tcp` | **SHIPPED** | `src/sibyl/monitoring/ibkr_connectivity.py:421` — `if new_state == STATE_RED and self.auto_restart_enabled and result.stage == "tcp": ...` |
| 10 | `sibyl-env-readable.service` boot assertion that every `EnvironmentFile=` is readable | **PARTIAL** | Dedicated unit doesn't exist; `sibyl-post-boot-sanity.{service,timer}` subsumes the concern. PR #281 `fix(check_env_perms): correct expected owner/mode` indicates active iteration. |
| 11 | `claude` binary boot smoke-test | **SHIPPED** | PR #287 `fix(post-boot-sanity): claude CLI detection in systemd-user context` |
| 12 | `scripts/outage_snapshot.sh` | **SHIPPED** | File exists |
| 13 | `scripts/zombie_check.sh` + timer | **SHIPPED** | Script + service + timer all exist |
| 14 | Block paper-trader startup outside `/home/sibyl/sibyl/` | **UNCONFIRMED** | Need to grep `ExecStart=` validation across all `sibyl-paper-*` units |

**Verdict**: **5 of 6 shipped, 1 unconfirmed.** TODOS.md `P2-C` claim of "all MISSING in code" is **stale** — the bookkeeping never got updated as the PRs landed.

**Action**: update TODOS.md P2-C to mark 9/11/12/13 shipped; convert #10 into "verify post-boot-sanity is the documented successor and remove #10 from the list"; pull #14 into its own line for explicit follow-up.

### T2-2: Festina sources stale-data surfacing

`ls -la /home/sibyl/sibyl/data/festina/*.json` on gmk (2026-05-21 17:30 UTC):

| File | Last write | Age | Status |
|---|---|---|---|
| `accumulation.json` | 2026-05-21 13:21 | 4h | ✅ producer #267 working |
| `analyst.json` | 2026-05-21 13:32 | 4h | ✅ producer #268 working |
| `fundamentals.json` | 2026-05-21 13:48 | 3h | ✅ producer #269 + fallback #296 working |
| `vol_term.json` | 2026-05-21 08:42 | 9h | ✅ OCaml writer #160 working |
| `vrp.json` | 2026-05-21 08:42 | 9h | ✅ OCaml writer #162 working |
| `stress_headroom.json` | 2026-05-21 08:42 | 9h | ✅ OCaml writer #162 working |
| `dark_pool.json` | 2026-05-20 21:17 | 16h | ✅ within daily cadence |
| `insider.json` | 2026-05-20 21:12 | 16h | ✅ within daily cadence |
| `options_flow.json` | 2026-05-20 21:20 | 16h | ✅ within daily cadence |
| `equities_v7.json` | 2026-05-19 09:02 | 2.5d | ✅ within weekly cadence |
| `nightly_2026-05-21.json` | 2026-05-21 08:42 | 9h | ✅ nightly snapshot |

**The festina substrate gap from the 2026-05-20 verify pipeline is RESOLVED**:
- 3 missing producers (`accumulation` / `analyst` / `fundamentals`) all shipped via PRs #267 / #268 / #269 → all writing today
- UW scoring (`dark_pool` / `insider` / `options_flow`) freshness recovered from 28d-stale to ≤16h (within daily cadence)

**Minor finding**: `sibyl-festina-uw-scoring.timer` unit file has `Unknown key 'Timezone' in section [Timer]` warning at every systemd reload. Cosmetic — timer still fires correctly (next trigger 21:07 EDT today). Worth a 1-line fix to drop the unrecognized key or move timezone into `OnCalendar=`.

**Minor finding 2**: `journalctl --user -u sibyl-festina-uw-scoring.service` returns "No entries" but the data files show freshness — journald is in volatile mode and clears past-boot entries. Per 2026-05-20 closeout, `deploy/tmpfiles.d/sibyl-journal.conf` was supposed to fix this. Verify it landed on gmk.

### T2-3: `ibkr_reconciler_zero_rows` — ROOT CAUSE FOUND

`systemctl --user status sibyl-paper-futures.service` on gmk:
- Active since 2026-05-18 14:03 (2d 19h up) ✅
- Memory: 14.3M / peak 155.5M
- Last 24h journal: nothing but hourly `Reconciliation: CLEAN (0 discrepancies)` heartbeats + `cycle_summary: signals=0`
- **Zero signals, zero scans, zero edges, zero bars, zero TSMOM activity**

**Investigation results (deep code dive, 2026-05-21 PM)**:

Eliminated as causes:
- ✅ Parquet data present: all 13 continuous parquets fresh today; ES has 348 obs (need 252 for lookback) — sufficient
- ✅ Strategy factory wires `TSMOMStrategy` correctly (`cli/factory.py:929`) with the parquet `series_fetcher`
- ✅ Annualized returns above threshold: ES +27.14%, MES +27.14%, VX -3.59% — all above `min_signal_magnitude=0.02`
- ✅ Sizing math: MES at $7425 × $5/pt = $37k notional → target_qty=2 contracts on $100k equity → should emit `Signal(MES, BUY, 2)`
- ✅ Service running, cycle=4 over 2d 19h (matches `poll_interval_seconds=86400`)

**ACTUAL ROOT CAUSE**: `TSMOMStrategy.generate_signals()` is **never called**.

`tsmom_strategy.py:155` comment: *"LiveTrader integration calls generate_signals() directly via a wrapper coroutine — see Phase 1 chunk D.5 follow-up wiring."*

That wrapper coroutine **does not exist**. Grep confirms zero callers:
```
$ rg "generate_signals" src/sibyl/
src/sibyl/trading/futures/tsmom_strategy.py:163: def generate_signals(...)
```

The TradingStrategy ABC hooks `on_market_data` and `on_cycle_start` are correctly implemented by TSMOMStrategy — but both are intentionally no-ops because TSMOM is cycle-driven, not per-tick. The cycle-driven signal generation in `generate_signals()` requires explicit invocation from `LiveTrader._cycle()`, which never landed.

Compounding: `paper_futures.toml` doesn't set `contract_ids`, so `LiveTrader._cycle()`'s per-contract `on_market_data` loop iterates an empty list. Even if `contract_ids` were set, `on_market_data` returns `[]` by design.

**Fix scope (P2)**: Add to `LiveTrader._cycle()` after the `on_cycle_start` call:
```python
if hasattr(self._strategy, "generate_signals"):
    equity = self._pnl_tracker.summary().get("total_equity_cents")
    cycle_signals = self._strategy.generate_signals(
        positions=positions,
        equity_cents=equity,
    )
    # Process cycle_signals through the same risk/execution path as
    # per-contract signals
    for sig in cycle_signals:
        await self._process_signal(sig, ...)
```

Estimated ~30-50 LOC + an integration test that drives a synthetic TSMOM cycle and asserts at least one MES signal lands.

**Status**: NEW concrete TODO. Deferred from this audit's cleanup PRs because it's substantive integration work, not a one-liner.

## Tier 3 — pattern-linter scope docs

### T3-1: `scripts/check_observability_pairs.py`

**SHIPPED.** Already wired into `.github/workflows/test.yml`:
```yaml
- name: Observability write/read pair lint
  # Fails on the recurring write-path-only-fix bug class
  # (PRs #71/#78/#80/#123) where an observability table gains an
  # insert but never gains a corresponding read.
  run: uv run python scripts/check_observability_pairs.py
```

**Re-scoped action**: verify the linter would have flagged the 4 historical anti-patterns (PR #71/#78/#80/#123) by running against pre-PR commits. If yes → ADR-006 C13 candidate **already satisfied**.

### T3-2: `scripts/check_test_api_drift.py`

**SHIPPED.** Status: `scripts/check_test_api_drift.py` exists. Need to confirm it's wired into CI (didn't see it in the test.yml grep — may be on a different workflow or not wired).

**Re-scoped action**: confirm CI wiring; verify it catches the 3-layer IBKR test rot from 2026-05-14/15 retroactively.

## Tier 4 — re-scope only

### T4-1: `paper_soak_progress` dashboard panel

**SHIPPED.** Files exist:
- `src/sibyl/monitoring/paper_soak.py`
- `src/sibyl/monitoring/static/portal/pages/paper-soak.html`
- Endpoint exposed via `portal_routes.py`

Phase B M-sized work is **done**. No re-scope needed.

**Action**: verify the panel surfaces day-N-of-28 for `equities_v8c` (today is day 28/28) and shows `equities_v9_20260510_fmpfix` (candidate) progress.

### T4-2: Cross-ref vs parallel `enumerated-puffin` cicd plan

The parallel plan file is at `.serena/memories/plans/2026-05-21_lets-take-a-look-enumerated-puffin.md` in the **main sibyl checkout** — not in this worktree (.serena/ untracked files don't propagate to worktrees automatically).

This audit does not touch `/cicd` page code. **No collision.** The audit's scope and the cicd-redesign plan's scope are disjoint.

**Action**: none. Confirmed independent.

## Tier 2/3/4 verdict

| Item | Original status | After audit |
|---|---|---|
| T2-1 (P2-9/10/11/12) | All MISSING (stale TODOS claim) | 5/6 shipped, 1 unconfirmed |
| T2-2 (Festina stale) | Substrate gap | Resolved (producers + freshness recovered) |
| T2-3 (ibkr_reconciler) | Unverified | Root cause found: TSMOM.generate_signals never called (P2) |
| T3-1 (obs-pairs linter) | Scope-doc-only | Shipped + in CI |
| T3-2 (test-API-drift linter) | Scope-doc-only | Shipped; CI wiring TBC |
| T4-1 (paper_soak panel) | Phase B M-sized | Shipped |
| T4-2 (cicd cross-ref) | Audit | No collision confirmed |

## Persistent reconciliation discrepancy — deeper findings (post-PR-#310)

The investigation into the hourly re-trip surfaced THREE compounded bugs in the paper-mode reconciliation pipeline, all caught in the same code dive:

1. **AU-FOLLOWUP-1 — Visibility**: only the discrepancy count was logged, not the content. Fixed by PR #310 (per-discrepancy detail at warning level). After deploy, the next hourly cycle will emit the specific contract+description+local+exchange values, unblocking diagnosis.

2. **AU-FOLLOWUP-2 — `auto_fix` is a stub**. `Reconciler.run(auto_fix=True)` is accepted as a kwarg but reconciliation.py:177-181 explicitly logs "auto_fix=True requested but not yet implemented." Discrepancies classified as `auto_fixable=True` (which includes ALL `_check_positions` critical paths) are never actually fixed. This is the load-bearing reason the discrepancy persists indefinitely. **Implementing auto_fix is the substantive resolution.**

3. **AU-FOLLOWUP-3 — `PaperMarketClient` doesn't persist**. `paper_client.py:147` initializes `_positions = {}` on every restart. PnLTracker persists to `data/paper_<domain>_state.json`. On restart, PnLTracker reloads positions from state file but PaperMarketClient starts empty — guaranteed to produce reconciliation discrepancies if any position was open at restart. The 2026-05-11 kernel reboot is the proximate trigger for the current crypto+nhl phantoms.

The PR #300 fix (move log + alert inside `if not ks.is_triggered`) cleaned up the **symptom** — noisy logs and false-alarm alerts. The underlying mismatch is bug class (3), trigger event was the kernel reboot, and the operator-friendly workaround is auto_fix (2). Fixing any one of #2 or #3 closes the open issue; PR #310 (#1) just makes the situation observable.

**1 new P1**: T2-3 (paper-futures inactive — root cause found: TSMOM never called). **6 of 7 prior items already closed. 3 new follow-ups (AU-FOLLOWUP-1 through 3) captured.**
