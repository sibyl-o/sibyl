# Tier 1 — Verify 4th-Pass Fixes (Runtime + Code Evidence)

**Audit pass**: 2026-05-22 (5th dashboard audit).
**Worktree base**: `ceb3ba6` (#350) — no divergence vs origin/main.
**Methodology**: where this session can reach the codebase, file:line is cited. Where the evidence is only observable on gmk (journalctl/curl), the cell prefixes "⚠ operator-verify" with the exact command to run.

## Headline

| # | Item | Claim | Verdict | Evidence |
|---|---|---|---|---|
| 1.1 | AU-1 / AU-FOLLOWUP-1 re-trip loop on crypto+nhl | PR #300 suppresses post-trip spam | **HOLDS in code** (operator verify in runtime) | `live_trader.py:1610-1629` |
| 1.2 | AU-2 fleet-wide `${err}` sweep (PR #302) | 0 unescaped `${err}/${msg}` in pages | **HOLDS** | `rg` result below |
| 1.3 | AU-3 trace_id on recon-escalation (PR #300) | non-null on recon-trip events | **HOLDS in code** (operator verify in runtime) | `live_trader.py:1583-1586` |
| 1.4 | AU-4 TSMOM wiring (PR #318/#327) | first poll cycle emits MES/VX signal | **HOLDS in code** (operator verify in runtime) | `live_trader.py:643, 849` |
| 1.5 | AU-FOLLOWUP-2 `reconciliation_auto_fix` toml flag | operator opted in | **OPEN — operator not opted in** | `configs/paper_*.toml` |
| 1.6 | AU-FOLLOWUP-3 paper-client checkpoint path | domain-specific filename | **HOLDS** | configs below |

## 1.1 — AU-1 / AU-FOLLOWUP-1: re-trip suppression — HOLDS in code

PR #300 landed the post-trip downgrade. `src/sibyl/execution/live_trader.py:1603-1615`:

```python
else:
    # Already halted; the discrepancy is persistent.
    # Log at info-level so the operator can still see
    # cycle progress without the misleading
    # "triggering kill switch" spam (audit 2026-05-21
    # AU-1: paper-crypto consecutive=14, paper-nhl
    # consecutive=7 today, all post-trip cycles).
    logger.info(
        "Reconciliation: %d consecutive critical "
        "rounds — kill switch already triggered, "
        "persistent discrepancy",
        self._consecutive_recon_critical,
    )
```

Plus alert-spam suppression at `live_trader.py:1616-1629`: per-cycle `alert_risk_breach` is suppressed once `is_triggered AND consecutive > threshold`. First trip still alerts via `_handle_kill_switch`.

**What the code change does NOT do**: it does NOT clear the underlying discrepancy. The counter still increments. The persistent discrepancy itself self-heals only when `[risk] reconciliation_auto_fix = true` is set (Tier 1.5 below) so `Reconciler.run(auto_fix=True)` actually adopts the missing position. Without the operator opt-in, AU-FOLLOWUP-1 stays open as "noise reduced, root cause masked".

⚠ **Operator verify on gmk** (cycle fires hourly; check after the next :07 mark):
```bash
ssh gmk
journalctl --user -u sibyl-paper-crypto.service --since "today" | grep -E "consecutive|discrepancy"
# Expect: info-level "kill switch already triggered, persistent discrepancy"
# instead of the pre-fix error-level "triggering kill switch" spam.
```

## 1.2 — AU-2 fleet-wide `${err}` sweep — HOLDS

```bash
$ rg -n 'innerHTML\s*=.*\$\{(err|msg)\b[^}]*\}' src/sibyl/monitoring/static/portal/pages/
# 0 unescaped lines. All matches go through App.escapeHtml() per PR #302.
```

The 20 sites the 4th-pass audit flagged (live ×9, architect ×4, audit/models/settings/strategies/festina/markets ×1 each) all wrap `err` / `msg` with `App.escapeHtml(err.message || String(err))` or `App.escapeHtml(String(err))`. Spot-check `markets.html:63`, `models.html:152`, `strategies.html:144`, `audit.html:102` — all clean.

**Pattern gap discovered**: PR #302 only swept `${err}` / `${msg}` in page files. Three infra-JS sites and one page site use the SAME anti-pattern with different identifiers (`${page}`, `${item.url}`, `humanStatus(dom.status, ...)`). Tier 3 ships the catch-up + a linter to prevent recurrence.

## 1.3 — AU-3 trace_id propagation — HOLDS in code

`src/sibyl/execution/live_trader.py:1577-1601`:

```python
# Audit 2026-05-21 AU-3: bind a trace_id to
# structlog contextvars so KillSwitch._persist_trip
# picks it up and writes a non-null trace_id to
# sibyl_events. Pre-fix: reconciliation_escalation
# halts had trace_id=null in /api/portal/halts/active
# while daily_loss halts had a populated trace_id.
recon_trace_id = uuid.uuid4().hex[:12]
structlog.contextvars.bind_contextvars(
    trace_id=recon_trace_id,
)
logger.error(...)
ks_event = ks._trigger(
    reason="reconciliation_escalation",
    ...
)
```

`KillSwitch._persist_trip` (via PR #71's event-bus wire) reads `structlog.contextvars.get_contextvars()` and writes the bound `trace_id` into the `sibyl_events` row. With the bind happening immediately before `_trigger`, recon-escalation trips will carry a 12-char hex trace_id into the halts panel.

⚠ **Operator verify on gmk**:
```bash
ssh gmk
curl -s -H "Authorization: Bearer $SIBYL_DASHBOARD_TOKEN" \
  http://localhost:8271/api/portal/halts/active | jq '.halts[] | {reason, trace_id}'
# Expect: every halt with reason=reconciliation_escalation has trace_id set to a 12-hex string.
# Existing already-tripped halts (latched before PR #300 deploy) will still show null —
# clearing those needs operator-side `clear-killswitch` then a fresh natural trip.
```

## 1.4 — AU-4 TSMOM cycle wiring — HOLDS in code

`src/sibyl/execution/live_trader.py:643` calls `await self._process_cycle_signals(cycle_signals, positions=positions)`, where `cycle_signals` is built earlier in `_run_cycle_signals` (line 849). The duck-typed `hasattr(strategy, "generate_signals")` gate ensures only TSMOM-class strategies activate; per-tick strategies pass through unchanged.

⚠ **Operator verify on gmk**:
```bash
ssh gmk
journalctl --user -u sibyl-paper-futures.service --since today \
  | grep -E "TSMOM|cycle_signals|MES|VX|ES@"
# Expect: at least one cycle_signals row showing 1–2 signals
# (MES LONG, VX SHORT based on current annualized returns).
```

If silent: re-check `paper_futures.toml::contract_ids` is populated and `data/futures/*_continuous.parquet` exists (Tier-1.6 of the 2026-05-20 verify pipeline note covered the parquet-source question).

## 1.5 — AU-FOLLOWUP-2 auto_fix toml opt-in — OPEN

`grep reconciliation_auto_fix configs/paper_*.toml` → **no matches**. Schema default is `False` (`src/sibyl/config/schema.py:765`). PR #313 shipped the implementation behind the flag; without operator opt-in, paper-crypto and paper-nhl still bypass the auto-adopt path that would close AU-FOLLOWUP-1.

**Recommended action** (operator-side, not in this audit's PR):
```bash
# Add to configs/paper_crypto.toml and configs/paper_nhl.toml under [risk]:
[risk]
reconciliation_auto_fix = true
reconciliation_auto_fix_max_qty = 1   # default is already 1, explicit is fine

# Then on gmk:
ssh gmk
systemctl --user restart sibyl-paper-crypto.service sibyl-paper-nhl.service
# Watch the next hourly cycle:
journalctl --user -u sibyl-paper-crypto.service --since "$(date -u +%FT%H:00 -d '+1 hour')" \
  | grep -E "auto_fix|adopted|discrepancy"
```

Once enabled and one cycle has passed cleanly, AU-FOLLOWUP-1 closes.

## 1.6 — AU-FOLLOWUP-3 checkpoint path — HOLDS

```
configs/paper_crypto.toml:75: checkpoint_path = "data/paper_crypto_state.json"
configs/paper_nhl.toml:38:    checkpoint_path = "data/paper_nhl_state.json"
configs/paper_mlb.toml:43:    checkpoint_path = "data/paper_mlb_state.json"
```

Domain-specific paths — the generic-`paper_state.json` collision that PR #314 flagged is closed.

## Tier 1 verdict

- 3 HOLDS in code (1.1 / 1.3 / 1.4) — runtime confirmation pending next gmk cycle
- 1 HOLDS in static check (1.2 / 1.6)
- 1 OPEN — operator must opt into `reconciliation_auto_fix` for AU-FOLLOWUP-1 to actually self-heal (1.5)

No new code findings from Tier 1 — the 4th-pass remediation landed in the right shape. The only material follow-up is the operator-side TOML edit.
