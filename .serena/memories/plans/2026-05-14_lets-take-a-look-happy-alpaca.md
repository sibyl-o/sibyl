# Post-audit work queue (4 directions, ~17 items)

## Context

The 2026-05-13 audit cycle is complete (12 PRs shipped, all actionable TODOs closed except #23 Dependabot). User asked "what else?" — answer is to track the open work surface across 4 categories so they can be picked off one at a time.

This plan enumerates every concrete sub-item across the 4 directions, sequences them by effort, and translates to TODOs after exit.

## Scope

### A. Postmortem cleanup (8 items, anchored on `docs/postmortems/2026-05-13-multi-domain-outage.md`)

| # | Item | Effort | Notes |
|---|---|---|---|
| **PM #6** | KillSwitch re-trip-on-restart loop investigation + fix | Big | The deepest unshipped postmortem bug. Three theories listed in postmortem (restart-path KillSwitch seeded from non-checkpoint source / `update_equity` called pre-restore_state / PnLTracker checkpoint omits kill_switch dict). Anchor file: `src/sibyl/risk/kill_switch.py` + `paper_killswitch_daily_reset.py`. |
| PM #8 | `ibgateway-daily-restart.timer` (proactive 11:45 PM EDT) | Small | New `deploy/systemd-user/ibgateway-daily-restart.{service,timer}` |
| PM #9 | Wire IBKR probe RED→auto-restart | Medium | Extend `src/sibyl/monitoring/ibkr_connectivity.py` to invoke `systemctl --user restart ibgateway` on RED transition for `stage=tcp` |
| PM #10 | `sibyl-env-readable.service` (boot-time env-file readability) | Small | Existing test `tests/integration/ops/test_env_file_readable.py` is the model — write a runtime checker + service unit |
| PM #11 | Binary smoke-test at boot (claude/node/npm/psql/docker) | Small | Oneshot service that runs each binary's `--version` once, alerts on failure |
| PM #12 | `scripts/outage_snapshot.sh` (30-sec incident bundle) | Medium | Bundle ps/journalctl/systemctl-list-failed/IPC-files/PG-connection-status into `/tmp/outage-<ts>.tgz` |
| PM #13 | `zombie_check.sh` hourly timer | Small | Script exists from PR #69; need `deploy/systemd-user/sibyl-zombie-check.{service,timer}` |
| PM #14 | Paper-trader unit `pwd` validation | Small | Add `ExecStartPre` to each `sibyl-paper-*.service` asserting `pwd == /home/sibyl/sibyl/` |

### B. Operator visibility (5 items, from audit `docs/audits/2026-05-13/00-logging-traceability-audit.md` §9 P2)

| Rec | Item | Effort |
|---|---|---|
| R-P2-3 | "Failed Units" panel on Live page | Medium — new `/api/portal/failed-units` endpoint + HTML widget |
| R-P2-4 | Handler Error Rate widget per section | Medium-Big — instrumentation across routes |
| R-P2-5 | Three-state staleness on data-freshness panel (writer-dead / writer-empty / file-missing) | Small-Medium — extend `_DATA_SOURCES` semantics + CSS |
| R-FEST-1 | `festina_run_overdue` heartbeat | Small |
| R-MARKET-1 | `responsible_unit` annotation per `_DATA_SOURCES` entry | Small — tag each tuple with the systemd unit that writes it |
| R-RISK-1 | Wire `CVaRGate` / `PositionLimits` trips to `sibyl_events` | Medium — mirror the KillSwitch pattern from PR #71 |

### C. Last trace_id gap (2 items)

| Rec | Item | Effort |
|---|---|---|
| R-P1-2 | `correlation_id` field on 6 Python↔OCaml IPC messages | Big — touches `src/sibyl/ipc/message.py` (6 dataclasses) AND `ocaml/lib/ipc/` (mirror types) AND coordination of schema bump |
| R-P1-4 | Per-stage diagnostic context in `IbkrConnectivityMonitor` log lines | Small |

### D. Operational decisions (2 items + #23 already tracked)

| Item | Effort |
|---|---|
| Economics 92%-concentration policy decision (trim / raise cap / accept) | Decision — not pure coding |
| IPC schema v1↔v2 sync (positions message — observed mismatch in 2026-05-14 restart logs) | Medium — coordinate Python `src/sibyl/ipc/message.py` + OCaml `ocaml/lib/ipc/schema_versions.ml` |

`TODO #23` (Dependabot) already in the task list, deferred per user.

## Suggested execution order (lowest-risk → biggest)

1. **Quick wins (small, high visibility):** PM #13 zombie timer · PM #14 pwd check · R-MARKET-1 responsible_unit · R-FEST-1 festina overdue heartbeat
2. **Boot-time hardening:** PM #10 env-readable check · PM #11 binary smoke-test · PM #8 ibgateway daily restart
3. **Visibility panels:** R-P2-5 three-state staleness · R-P2-3 Failed Units panel
4. **Probe + diagnostics:** R-P1-4 IBKR per-stage logging · PM #9 IBKR auto-restart
5. **Audit-type wiring + handler error rate:** R-RISK-1 wire CVaR/PositionLimits → sibyl_events · R-P2-4 Handler Error Rate widget
6. **Outage tooling:** PM #12 outage_snapshot.sh
7. **Cross-language traceability (biggest):** R-P1-2 OCaml IPC correlation_id
8. **Deepest postmortem bug:** PM #6 KillSwitch re-trip-on-restart loop investigation + fix
9. **Operational decisions:** Economics concentration policy · IPC schema v1↔v2 sync

User picks order at execution time; the suggested sequence is "fewest dependencies first, biggest scope last."

## Verification approach (per item)

Each TODO closes when:
- Code change passes locally (ruff + pytest) and on CI
- For ops items (timers/units): deployed to gmk via `git pull && scripts/sync_user_units.sh` and observed firing in journald
- For visibility items: hit the affected dashboard endpoint with the X-API-Key + verify rendered output matches expectation
- For #6 (re-trip loop): reproduce on dev (force `_triggered=True`, run `paper_killswitch_daily_reset.py`, verify trader doesn't immediately re-trip)

## After exit

I'll create one TODO per item above (17 net-new tasks) using `TaskCreate`, then we tick them off one-by-one based on the order above unless you override.
