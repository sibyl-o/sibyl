# Mac auto-memory cold archive — late-July 2026 operational arc

Offloaded from `MEMORY.md` on 2026-08-01 to keep the index under cap. Full text
of entries whose detail went cold; MEMORY.md retains a one-line pointer + any
still-live ACTION item.

---

## Incident→GitHub flood FIXED+LIVE #1544 (2026-07-29)
Allowlist (`risk_breach` dropped at ingress) + signature coalescing + TTL close;
gmk deployed, `GITHUB=1` re-armed. ⚠️ ROTATE `SIBYL_INCIDENTS_GH_TOKEN`.
Follow-up draft PR **#1555** = ALL 3 follow-ups + doc-sync (migration 059
`ttl_expired`, supersede-on-superset, unknown-type metric), 10/10 green,
MERGEABLE, **unmerged**. Lessons: `git checkout --` wiped uncommitted work; a
vacuous test passed against a live bug.

## paths-ignore × required-checks deadlock (#1554)
Docs-only PRs became unmergeable (MERGEABLE + BLOCKED) because `paths-ignore`
meant the required contexts never reported. `workflow_dispatch` does NOT rescue
it. Fixed + guarded 2026-07-29. Sweep for further victims with
`gh pr list --json number,files` filtering all-docs + BLOCKED.
**ACTION (still live):** #1403 is the last stranded victim (docs-only, blocked
since 07-18) — it needs a REBASE onto post-#1554 main, NOT "flip ready" as the
07-30 handoff claims.

## Slack/GitHub-Issues incident arc (2026-07-24 → 07-29)
FULLY LIVE (P0→P1c: #1467/#1474/#1475/#1478/#1528); buttons operator-verified.
07-29 triage closed: dx-paper adopt-restart runbook, retrain `MemoryMax` 24G,
sec-scout severity downgrade, db-backups repo transfer, borg prune-first +
excludes (#1540/#1542). P1c.1 noise reduction (silent recurrences + escalation
marker + 9am digest + next-9am snooze) = **#1550 MERGED + DEPLOYED** 07-29
(migration 058, digest timer live, composed with the parallel #1544
allowlist/TTL work). NEXT: P1d self-health.

## dx engine → its own Alpaca account (#1545/#1559, 2026-07-29 → 07-31)
Nine OCaml instances moved to the "sibyl-dx" account after a flatten placed REAL
sells against Festina's HWM/NVDA (cancelled by hand). #1559 scoped the flatten
(the guard-vs-actuator asymmetry: fail-closed means the OPPOSITE default for a
guard than for an actuator).
07-31: ownership CONFIRMED broken — all 8 checkpoints hold the SAME 2 AAPL puts
(`trader.ml:1028` syncs each engine's book from the FULL account list), so all
163 historical trades are confounded. The engine had also been DEAD since ~07-26:
kills persisted in `kill_switch_state`, reloaded on start, zombies cycling while
systemd reported `running` / `NRestarts=0`.
**Superseded 2026-08-01 by #1593** (open): `sibyl_unit_flattens_on_stop` holds
back any `paper-alpaca` engine that is not SIGKILL-protected, and
`95-no-graceful-flatten.conf` drop-ins for `sibyl-dx-paper` +
`sibyl-strat@` are now IN THE REPO (they were gmk-only). The old
"DO NOT MASS-RESTART" warning is handled in code once #1593 merges and deploys.
