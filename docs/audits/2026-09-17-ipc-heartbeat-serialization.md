# Aggregate IPC heartbeat: serialization and freshness

Base 49e0952efeb04efaee3fee7340fec2f011711a82. Local source review and temporary-file
tests only. No live IPC read, deployed engine, configuration, broker or restart.

## Read-only inventory (line references at the base)

| Surface | Actual role |
| --- | --- |
| Python ipc/bridge.py:408 | Shared JSON read-modify-write, preserves DX timestamp but previously discarded correlation ID. |
| execution/live_trader.py:4033 | Independent 30-second default Python heartbeat task; any paper trader counts. |
| scripts/edge_scanner_service.py:397-403 | Writes heartbeat after scan even in shadow mode, where edges are not published. |
| OCaml ipc/bridge.ml:271 | Shared JSON read-modify-write; bad read previously reset both fields. |
| OCaml trading/trader.ml:1395 | Calls write_heartbeat after cycle/on_cycle/checkpoint. |
| OCaml trading/trader.ml:471,511 | Reads aggregate Python freshness; optional consecutive-stale threshold can trip a kill. Inspected main entrypoints do NOT pass that optional threshold; default remains warn-only. |
| OCaml ipc/bridge.ml:312 / Python ipc/bridge.py:417 | check_partner_or_halt / check_dx_alive APIs have no non-test production caller found. |
| scripts/sibyl_alert_ipc_stale.sh:58,93,109 | Direct JSON/age reader of Python role, default 240 seconds; future negative ages previously pass. |
| auditing/checks/runtime.py:240-303 | Direct Python-role reader; future ages pass, naive timestamps can raise outside parse guard, malformed threshold coercion is not validated. |
| monitoring/ops_dashboard.py:968,1042-1067 | Aggregate file mtime determines stale status; either writer can hide a dead peer, while per-role stamps are displayed without validation. |
| scripts/start_dx.sh:107 / outage_snapshot.sh:55 | Presence-only status / raw diagnostic copy. |

Architect heartbeat, reconciliation heartbeat and per-trader HeartbeatMonitor
files are separate protocols, not extra writers to this shared JSON.

## Implemented bounded repair

Both bridge writers use native flock on stable `.heartbeat.lock`, opening a fresh
close-on-exec descriptor for EACH operation. The lock covers read, preservation
of peer timestamp/correlation ID, generation of own timestamp, and existing atomic
publication. Never lock heartbeat.json itself: rename would change the locked inode.
Never unlink/rename the lock on release or stale cleanup. Fresh opens also exclude
simultaneous Python threads and OCaml domains using separate bridge objects.

Contention uses a monotonic 250 ms deadline with nonblocking retry; failure reports
an error and performs no heartbeat write. Exceptions close the descriptor; process
exit releases kernel ownership. Both readers require finite-positive TTL, explicit
timezone and 0<=age<TTL. Corrupt, absent, nonregular or invalid evidence returns
false. Writers initialize absence but refuse existing unreadable/malformed data.
Timestamp defaults and all caller warning/halt controls remain unchanged.

This uses flock in BOTH languages. POSIX lockf is unsuitable without additional
in-process synchronization: process-associated fcntl locks do not exclude sibling
threads and can be released by closing another descriptor to the same file.
Linux flock and fcntl locks are independent, so mixing APIs would fail to serialize.
The installed Core_unix implementation exposes native flock; its lockf explicitly
wraps fcntl. Primary references: [Linux flock](https://man7.org/linux/man-pages/man2/flock.2.html),
[fcntl locking](https://man7.org/linux/man-pages/man2/F_SETLK.2const.html),
[Python fcntl](https://docs.python.org/3/library/fcntl.html), and
[Apple flock](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man2/flock.2.html).

## Evidence

Nine initial Python regressions failed on the base. The real Python writer is
paused inside its atomic publication while holding the protocol lock. A separate
compiled OCaml process executes actual Bridge.write_heartbeat, demonstrably waits
for that same lock, then preserves committed peer evidence after release. Killing
the holder releases the lock; deliberately exceeding 250 ms returns an OCaml error
without mutation and a later retry succeeds. No mocked successful writes or
independent-only lock tests stand in for this cross-language proof.

Python threads verify full-transaction exclusion across bridge instances. OCaml
Domain.spawn verifies same-process exclusion, timeout and exception cleanup.
Reader regressions cover future/malformed/naive timestamps, invalid thresholds,
corrupt/nonregular files; stale cleanup preserves the lock inode. OCaml tests
also exercise a real FIFO without blocking. Python tests use explicit temp IPC;
OCaml probe mode requires a supplied path and never selects default/live IPC.

Validation on 2026-09-17:

- Initial red: nine regressions failed against the base before the repair;
  a later oversized-integer TTL probe reproduced an OverflowError before its guard.
- Focused Python bridge/integration/lock suite: 79 passed, no skips, including all
  three real cross-language contention/release/crash cases.
- Focused OCaml bridge suite: 43 passed.
- Full `BASE_REF=49e0952e just pre-push`: exit 0; Python IPC 229 passed, 8 skipped;
  mypy one changed source passed; Ruff and repository drift gates passed;
  OCaml 1,626 cases across 117 suites passed. Existing linker search-path warnings
  did not prevent the fresh build or tests.
- Local raw logs: `/private/tmp/heartbeat-lock-python-red.log`,
  `/private/tmp/heartbeat-lock-overflow-red.log`,
  `/private/tmp/heartbeat-lock-python-focused-final.log`,
  `/private/tmp/heartbeat-lock-ocaml-focused.log`, and
  `/private/tmp/heartbeat-lock-prepush-20260917.log`.

## Limits and separate work

- The meaning remains **aggregate role liveness**: some Python / some DX loop wrote
  recently. It does not prove required book/producer identity, loaded artifact,
  usable input feed, fresh predictions, successful order handling or PID/boot lifetime.
- Required-owner semantics need declared expected producers/books and a mapping
  from each consumer's input dependency to owner/lifetime receipts. Missing owners
  must not shrink the cohort. That is separate from serialization, and no risk
  gate is enabled or disabled here.
- Split role files would remove RMW but change every direct reader. Dual-writing
  an old aggregate would still need serialization; falling back to legacy when a
  required new-role file is missing/stale would conceal failure. That migration
  is deliberately not implicit in this compatible repair.
- Advisory locks require all writers to cooperate. Old loaded daemons still race;
  code publication alone does not establish process convergence. No deployment
  occurred. Tests here run on the local Mac filesystem; Linux semantics are backed
  by the primary documentation, not an invented Linux execution receipt.
- Alert-script future ages, audit future/naive/threshold handling and dashboard
  aggregate-mtime false health remain OPEN outside this bridge/test/docs slice.
