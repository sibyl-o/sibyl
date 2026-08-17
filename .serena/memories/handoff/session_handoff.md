# Current session handoff — as of 2026-08-17

Rolling pointer. Full detail for the latest session:
`mem:handoff/session_2026-08-16_17_v11_push_and_control_truthfulness` — READ
THIS ONE FIRST. It carries (a) the correction that the "§8 termination path"
does not exist in the frozen protocol, (b) M4 now accruing after the MLB
retrain priority fix, (c) RSI run-3 attempt 3 complete with 0 false promotions,
and (d) the five-controls-that-lied defect class.
Prior: `mem:handoff/session_2026-08-15_16_waitwork_waves_and_roadmap` (the
RSI/v1.1/v1.2 roadmap answer), then
`mem:handoff/session_2026-08-14_rsi-run3-sweep_basis-amendment`.

## 2026-08-17 PM delta (headline — CURRENT)

**The producer works, and it is proven.** `smoke_trade` filled a real order on
the Alpaca paper account — the first options fill since 2026-07-17. Detail:
`mem:systems/producer_rebuild_and_e2e_proof`.

**Why the rebuild:** dx-paper never worked. 163 fills EVER, all in one 8-day
window from 2 arms (both of which then blew up to −$23k/−$28k against a $10k
base); the other 9 arms have never placed an order; `sibyl-strat@` is disabled
with zero instances ever started while the measurement timers run. The
measurement half was enabled and the production half never was.

**Both v1.1 gates are blocked on PRODUCTION, not calendar.** M2: a producer
that has never traded. M4: `check_mlb_live_secondary` reports 0/100 with ZERO
settled rows — MLB's ledger stopped 2026-08-08 when the model was revoked, the
paper book emits the starved 0.5/conf-0 stub, and the quality gate correctly
blocks every contract. The promotion gate is also correctly HOLDING (today's
candidate is Δacc −0.0327 against a +0.0100 bar). Neither gate has a defensible
date until its blocker moves.

**Session tasks 8-12** carry the remaining sequence. Standing operator rule:
nothing registers until the whole system is verified E2E with panel review.

## 2026-08-17 AM delta (prior)

**v1.1 is down to M2 + M4, and both clocks are moving.** M4: the MLB retrain
had been dying on its 2h ceiling — root cause was PRIORITY, not the ceiling (it
got 88% of ONE core against 12 RSI shards at equal Nice=10). Nice=0 + 4h
seatbelt → first clean run, `models/mlb_20260816`. M2: §9 amendment merged
authorizing the Wave-3b successor forward-only; PR #1869 carries the settlement
wiring + the per-date-evaluable successor control (a dead member no longer
freezes the control, which is why Wave-3b can launch without #1860).

**Do not plan around a "§8 termination".** It does not exist in the frozen
protocol; 2026-08-19 reads CONTINUATION / C-d. See
`docs/audits/2026-08-16-aug19-look-packet.md`.

**RSI run-3 attempt 3 COMPLETE** (2026-08-17 ~01:13): 12/12 artifacts, 200
reps, `decision_false_promo = 0` on every shard. Replay pending — its driver
had a silent `set -e`/`pipefail` abort (find on a missing dir), fixed in #1869.
RSI is NOT in M1-M6.

## 2026-08-15/16 delta (prior)
18 PRs merged+deployed (gmk a2dc8b75). Five wait-work fix arcs: thread-leak guard
widened (#1840), dashboard-audit deploy-day latch (#1831), uv lock gate made
able-to-fail (#1833), PgEventBus lifecycle lock (#1832), LessonsWritebackSubscriber
wired + digest journal-tail inversion (#1843). #1799 diagnosed → #1844 (cycle_seq
ledger key; the +1242c reseed is an OPEN operator decision). Planning surfaces
reconciled (#1835: 52 TODOS closures, ~20 issues closed; WORKLOG.md shipped #1828 +
crosslink convention #1829). Overnight dispatch triage: #1851/#1852 kept, #1853 closed
(fabricated root cause). RSI run-3 null at ~42h and still computing — it monopolized
12 cores and killed the weekly retrains/PM letter (queued for re-run, MLB first).
ROADMAP answer: v1.1 ≈ late Sept (M2 = long pole), v1.2 rung ALREADY SHIPPED 2026-06-17
so only its tag queues behind v1.1.

## 2026-08-14 delta (prior)
8 PRs merged+deployed (#1801-#1804, #1806, #1808, #1809, #1813); basis BRR tracking-gate
amendment live (MBT passes the gate first time; honest carry null); hook incident
(transient RSI unit restarted by post-merge hook — fixed #1808) + gmk hard crash 17:05;
null-run relaunch #3 ETA ~13:00-16:00 Aug 15; gmk headless auth fixed durably
(setup-token OAuth in /etc/sibyl/env). Open: #1815 PgEventBus leak, A5 amendment call
after the null run lands.

## Where things stand

**Incidents 53 → 5. Fleet at 0 failed units** (both systemd scopes). The backlog's three
root causes were one mistake — a **projection treated as the system of record**. PG
`incidents` is the SoR; GitHub Issues + Slack are views. Gates, cooldowns and signature
canonicalization must run strictly AFTER the write (#1722 / #1723 / #1727).

**MLB has NO production model.** `mlb_20260712` was revoked 2026-08-08 after failing its
pre-registered ADR-025 look-1 at n=100/100 on **both** legs (Δ+0.0139 vs a +0.01 bar;
Brier 0.2592 vs a 0.25 ceiling). The bar was written 2026-07-15 and untouched after seeing
data — the first pre-registered verdict this system has carried to completion, and it was
a FAIL. Post-mortem #1764.

**`/etc/sibyl/paper-mlb.toml` is deliberately PINNED** to `models/mlb_20260712`.
Un-pinning crash-loops the paper book (unresolvable sentinel) and strands ~10 open
positions, which settle in-daemon. Restoring `@production` on a successor promotion is now
enforced by **#1765**'s `paper_config_follows_registry` audit check rather than by memory —
it fires `block_deploy` on gmk the moment a successor promotes while the pin remains.

**A watchdog that had never worked.** `sibyl-ipc-staleness.service` carried
`SuccessExitStatus=1 2`, rendering a CRASHED script as success. Tightening it to `2`
(#1730/#1742) turned the unit red within 60 seconds, revealing the script had been dying on
an unset `HOME` under systemd's root context for its entire life. Exit vocabulary is now
0 = clean, 2 = detected, 1 = broken — and `set -eEuo` (not `-euo`) is load-bearing.

## Open / next
- **RSI-1** — on null-run completion: launch `scripts/rsi_run3_replay.sh` (~30-35h) and
  keep heavy CI off gmk; then the binding pooled verdict. **RSI-2** — the frozen
  2026-08-19 decision look (operator-present) + #1618 post-look ADR.
- **REL-1** — re-run the contention-killed weeklies, **MLB retrain first** (it accrues M4).
- **REL-3 (operator)** — the +1242c equities_252d reseed decision from #1844.
- **REL-2** — the M2 lever: Path-R dx sizing fix + the #6→#7→#47 ownership chain.
- ~~#1734~~ SHIPPED as #1833 (lock gate can now fail: `--locked` setup, check-first
  ordering, 11-mutation guard suite). ~~#1815~~ SHIPPED as #1822 + #1832.
- **#1724** dx-paper stale latch — partially addressed by #1802 (kill-latch signature +
  repaired 6h re-page cooldown); the rest defers to the M2/§8 decision.
- Delete the dormant twin `/etc/sibyl/paper_mlb.toml` (#1623 class — twin configs with
  opposite semantics where only ExecStart identifies the live one).
- `sibyl-daily-digest` needs `ssh gmk && claude /login` (known 401).
- **Wave-3 pre-registration stands: no live promotion before 2026-08-19.**

## Standing traps worth re-reading before touching registry/gmk
- Always `set -a; . /etc/sibyl/env` and assert `SIBYL_REGISTRY_BACKEND == "pg"` before a
  registry mutation — an env-less gmk CLI silently mutates the JSON mirror instead, and
  your assertion then passes in the wrong universe.
- Verify the config a unit ACTUALLY reads from its `ExecStart`, not from the first
  plausible filename in `/etc/sibyl/`.
