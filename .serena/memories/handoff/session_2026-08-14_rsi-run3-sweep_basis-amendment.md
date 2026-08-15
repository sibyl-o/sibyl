# Session 2026-08-14 — RSI run-3 babysit + 8-PR side-stream sweep (worktree pure-enchanting-pnueli)

Context: the RSI A5-5.2 run-3 null suite runs on gmk (12 shards, 12 cores); this session
filled the wait with four operator-selected work streams, then absorbed two incidents.

## Shipped (all panel-reviewed, merged, gmk-deployed)
- **#1801** spot-prices double-fire — user-scope twin retired; both scopes had been checked
  into the repo since PRs #167/#179.
- **#1802** dx-paper kill-latch (#1724 noise): `DxPaperSnapshot.killed/kill_reason`,
  severity-aware page cooldown (`last_paged_severity` + escalation bypass — a warning stamp
  no longer suppresses the first critical).
- **#1803** RV-soak skip rows carry `spread_cents`/`net_edge_cents` diagnostics —
  staleness-conditioned (panel caught stale-quote contamination), fail-soft.
  Day-1 data: 586 one-cent-book rows, net-edge p50/p90 = 0¢, max 28¢, 45/586 positive →
  points at a signal-side null for the ~Aug-20 band decision.
- **#1804** tournament configs off tmpfs → `/var/lib/sibyl/tournament` (root cause:
  `After=` never binds to timer-activated units, so a reboot raced materialize). Passed its
  FIRST REAL reboot test at the 17:05 crash — all 5 `sibyl-tournament@` instances up.
- **issue #1805 → PRs #1806/#1809** basis-harvest BRR contemporaneous tracking gate
  (pre-registered spec AMENDMENT, operator-approved): planner Gate-3 `_brr_gate_ok` per root, fail-closed
  `brr_tracking_unmeasurable` skip, new bounded `lob_store.read_book_at(at=, tolerance_s=)`
  (the unbounded `read_latest_book` silently returned the LIVE book — all tests passed;
  caught only by fixture-timestamp reasoning). First amended live cycles: **MBT passed the
  tracking gate for the first time ever**; 8/8 healthy cycles all `carry_below_buffer` — an
  honest carry null, gate no longer the confound.
- **#1808** restart_stale_daemons transient-unit skip — see incident below. Panel flipped
  the fail direction: unreadable `Transient` ⇒ skip loudly (fail toward NOT restarting).
- **#1809** basis orchestrator `report["brr_tracking"]` calibration block (dev_bps,
  book_offset_s per root; non-zero arithmetic pins in tests).
- **#1813** expert-panel Grok default → grok-4.6 (live-probed; `_GROK_REASONING_MODELS`
  gate extended — the #1431 class). **GLM 5.3 is NOT in z.ai's served catalog** — never bump
  to announced-but-unserved IDs. 7/7 APPROVE.

## Incidents
1. **The hook incident**: deploying #1804 pulled on gmk → post-merge hook →
   `restart_stale_daemons.sh` → restarted the TRANSIENT `sibyl-rsi-run3.service`,
   destroying ~23h × 12 cores of null-run compute. Contained by `chmod -x` on the hook;
   fixed by #1808 (shared lister `sibyl_list_persistent_units` skips `Transient=yes`);
   hook re-armed only after deploy + preflight; live-validated on the #1813 pull.
2. **gmk hard crash 17:05** (power-style, 13-day uptime, no kernel log) — killed null-run
   attempt 2 (9.5h lost). Relaunch #3 at 17:30:34, ETA ~13:00–16:00 Aug 15; artifacts →
   `data/research/rsi_run3/*.pkl`. A deploy can no longer kill it — only a reboot-class event can.

## Ops
- gmk headless `claude` 401 SOLVED DURABLY: `claude setup-token` → year-long
  `CLAUDE_CODE_OAUTH_TOKEN` in `/etc/sibyl/env` (re-mint ~2027-08). Beats the rotating
  credentials-file refresh race.
- CI reds all environmental (self-hosted runners share cores with the null shards) —
  SERIALIZE reruns; a solo suite passes in 16–20 min.
- #1815 filed: PgEventBus daemon reconnect thread leaks past pytest teardown
  (`time.sleep(30)` checks the stop flag only after sleeping; fix = `Event.wait(30)` +
  conftest leak guard). Next TDD PR.

## Open / next
- Null run completion ~13:00–16:00 Aug 15; then the A5 amendment call (K=8 exchangeability).
- #1815 PgEventBus fix.
- Watch next timer runs of sibyl-paper-ledger-soak + sibyl-dashboard-audit-hourly
  (failed pre-crash; reboot cleared them undiagnosed).
- Primary checkout `.serena/project.yml` has broken YAML (embedded `"mlb"` quotes inside
  the double-quoted `initial_prompt` scalar) — fix ships via this session's sync PR; primary
  heals on next pull.
