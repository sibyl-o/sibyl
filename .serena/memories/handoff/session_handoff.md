# Current session handoff — as of 2026-08-16

Rolling pointer. Full detail for the latest session:
`mem:handoff/session_2026-08-15_16_waitwork_waves_and_roadmap` (carries the
RSI/v1.1/v1.2 roadmap answer).
Prior: `mem:handoff/session_2026-08-14_rsi-run3-sweep_basis-amendment`.

## 2026-08-14 delta (headline)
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
- **#1734** — `uv lock --check` runs AFTER `setup-sibyl-venv`, whose bare `uv sync` heals
  the lock first, so the gate **cannot fail**. Reproduced empirically; fix not written
  (`uv sync --locked`, or move the check before checkout).
- **#1724** dx-paper stale latch — deferred to the M2/§8 decision in the other session.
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
