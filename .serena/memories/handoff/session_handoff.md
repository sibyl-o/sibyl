# Session Handoff — 2026-04-23 (Rounds 9-11 + GMK soak audit)

## Context

Picked up after 4 days of GMK soak since 2026-04-19 session (11 rounds of audit-driven cleanup). Session continued the approved 3-round plan (Round 9: active bugs + ops fixes, Round 10: observability gaps, Round 11: model lifecycle) + did a full audit of GMK state after user flagged "Alpaca paper trading is losing money".

## What shipped (5 commits on main, HEAD=f9536c60)

### Round 9 — active bugs + 1-line ops fixes
- **`23f4621f`** halt.json auto-clear via `clear_shutdown_halt.sh` ExecStartPre + Festina After= chain + 2 test fixes (HAR params, Polymarket OrderedDict) + bonus EquityDataStore kwarg fix (discovered during GMK audit — broke Tuesday's autofit-backfill silently)
- **`ab9346f2`** Round 9 fix-up: halt auto-clear moved from inline ExecStartPre to helper script (systemd quote escaping was broken). Verified live on GMK.

### Round 10 — operator/observability gaps
- **`507c2a8f`** Festina `--skip-gate` audit log — new `AuditTrail.log_operator_override()` event type; `--skip-gate` now REQUIRES `--skip-gate-reason "<text>"` or refuses with exit 1
- **`ccd44d28`** Alpaca fill reconciler: `scripts/alpaca_fill_reconciler.py` + 10-min systemd timer. First run on GMK reconciled 9 orders (7 filled, 2 expired) that had been `placed` for 4 days. NHL futures predict path verified end-to-end via direct probe: cup 26.66% / conference 40.88% / known model_type.

### Round 11 — model lifecycle + history retention
- **`f9536c60`** equities_v8c → `shadow_production` status flag (4-week soak vs v7); deprecated v8 + v8a as clear losers; NHL standings ingest now narrow-deletes (season, as_of_date) instead of wiping full-season history — enables standings-trajectory backtests.

## Current Alpaca paper state (2026-04-23)

**Equity: $98,343 (−$1,657 from $100k)**

Loss composition — entirely from 3 short-put CSPs:
- AXON 260529 P350: −$880 (−61.5% UPL)
- VRSK 260515 P165: −$475 (−60.5%)
- ZTS 260515 P115: −$265 (−112.8% — premium doubled)

Equity longs (BAX, DRI, FOXA, SYK, TJX, CPRT, VRSK): ~flat, small losses.

**Not a bug; expected IV-expansion behavior on short puts when underlyings drop.**

## GMK state summary

**12 services active**: dashboard, dx-paper, edge-scanner, options-{chain,data,proxy}, paper-{copy-trader,crypto,economics,equities,nhl} + cloudflared.

**13+ timers** incl. fill-reconciler (new), festina-run (After= chain now), ingest-nhl (daily), ingest-equities (daily 6:00).

**Failed services**: sibyl-paper-weather (shutdown hang — disabled per focus list; not a priority) and sibyl-festina-backfill (fixed in Round 9 via EquityDataStore kwarg patch; next Tuesday run should recover).

## Outstanding carry-over (small)

1. NHL standings stale-warning fires indefinitely post-regular-season since NHL API stops updating after Apr 15 playoffs start. Make the warning season-aware.
2. dx-paper keeps failing cycles with "insufficient options buying power" — it wants to write MORE CSPs despite 3 losers outstanding. Needs a max-active-CSPs gate or position-aware sizing.
3. `data/paper_equities_state.json` shows PnL=$+88,585 — clearly a state-file math bug (realized + unrealized cents accumulation with unit mismatch). Worth investigating.
4. NHL Division contract pattern requires 2-4 char division codes (ATL/MET/CEN/PAC); single-char standings codes (A/M/C/P) won't match. May need parser broadening if Kalshi ever emits short codes.

## Key files changed this session

- `deploy/systemd/sibyl-dx-paper.service` — ExecStartPre hook
- `deploy/systemd/sibyl-festina-run.service` — After= chain
- `deploy/systemd/sibyl-fill-reconciler.{service,timer}` — NEW
- `scripts/clear_shutdown_halt.sh` — NEW
- `scripts/alpaca_fill_reconciler.py` — NEW
- `src/sibyl/cli/festina_cli.py` — skip_gate_reason required
- `src/sibyl/cli/equities_cli.py`, `src/sibyl/cli/festina_cli.py` — EquityDataStore kwarg fix
- `src/sibyl/monitoring/audit_trail.py` — OPERATOR_OVERRIDE event
- `src/sibyl/domains/nhl/data/ingestion.py` — narrower standings delete
- `models/registry.json` — v8c shadow_production; v8, v8a deprecated

## Tests

12,897 unit tests pass across domains/risk/trading/cli/monitoring/execution. No new failures from this session; the 2 pre-existing HAR + Polymarket failures are now fixed.
