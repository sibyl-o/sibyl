# IPC heartbeat diagnostic callers

Base: `dddb59a2856aac858ce5a1864a1a283af6a879be` (#2272).
No heartbeat writer, core liveness check, trading gate or deployment was changed.

## Reproduced defects

- The real shell alert returned success/no detection for a timestamp an hour in
  the future: negative integer age was less than its 240-second threshold.
- Runtime auditing accepted future timestamps, raised for naive timestamps,
  and mishandled nonfinite/zero/bool/nonnumeric configured TTLs.
- Ops IPC status used aggregate file mtime. Rewriting a heartbeat containing one
  fresh role and one stale role reported the file fresh. Malformed JSON could
  likewise retain a fresh mtime verdict; a JSON array could raise.

Initial red run: 12 failed, 5 passed in 0.99s, recorded in
`/private/tmp/ipc-diagnostics-red-20260917.log`. Existing IPC dashboard baseline:
4 passed, 170 deselected; `/private/tmp/ipc-diagnostics-baseline-20260917.log`.

## Fix and compatibility

A read-only `monitoring/ipc_heartbeat.py` adapter uses DXBridge's canonical ISO
parser and freshness contract: finite positive TTL, timezone-aware timestamp,
and `0 <= age < TTL`. Bounded no-follow regular-file reads use the same snapshot
shape restrictions as the bridge. Diagnostics do not construct DXBridge, whose
constructor changes permissions and cleans files. No directory/file is created.
Actual DXBridge comparisons on temporary paths pin boundary/invalid parity.

The shell runs that adapter from its checkout source path, retains 240 seconds,
existing cooldown and exit codes (0 clean, 42 detection, 1 execution failure).
Future/invalid evidence now produces a detection; module/interpreter failure
continues through the ERR trap as execution failure. Tests replace notification
and state paths with temporary fixtures; no notification is sent.

Runtime auditing retains missing-file off-host `info`/ok and stale/invalid `warn`.
Ops IPC API retains its 60-second diagnostic threshold and existing categories;
`peers` contains both role observations, each with timestamp/state/age. A fresh
peer/file rewrite cannot hide another observed stale/future/invalid peer. A
missing peer remains explicitly missing and does not itself create a new
required-owner policy; a present snapshot with no peer evidence is unhealthy.
The heartbeat aggregate age now comes from role timestamps, not mtime. Existing
portal widgets consume the corrected aggregate status/age; detailed peer fields
are available in the API (no UI redesign in this slice).

## Verification and limits

Focused tests exercise actual shell/runtime/dashboard consumers, bridge parity,
naive/future/malformed/oversized/symlink/FIFO snapshots, missing off-host status,
read-only effects, and cooldown. Final receipt: **243 passed, 1 skipped in 6.13s**, one pre-existing Starlette
httpx deprecation warning (`/private/tmp/ipc-diagnostics-focused-final-20260917.log`).
Scoped mypy: **3 source files pass** (`/private/tmp/ipc-diagnostics-mypy-20260917.log`).
Ruff, format, shell syntax/exit-contract tests, docs coverage and diff checks pass.
All fixture paths are temporary; no DB/network, production IPC, deployment or
training occurred. Parent performs independent review and combined full gate.

Aggregate role timestamps still do not identify an individual owner, producer,
book, process lifetime, or producer correctness. Required-owner semantics remain
open. Alert delivery/cooldown durability is unchanged. Snapshot reads tolerate
concurrent atomic publication; this slice makes no broader filesystem or process
integrity claim. No changes to existing warning thresholds or trade policy.

Combined verification found an xdist collection mismatch: import-time timestamp
parameters produced different test IDs on different workers. The fixture now
parameterizes stable scenario names and creates timestamps during test execution.
This is a test-only correction; the production observer is unchanged. The failed
combined log is /private/tmp/gap7-combined-prepush-20260917.log; a fresh composed
head and gate are required after correction.
