# IPC halt persistence follow-up

Base: #2255 commit37690b4d2021b8f177c2a7da652b4935a7b3b8fa. Includes #2199's
startup-position latch recovery; its implementation is unchanged here. Local
source/test changes only; no production IPC, deployment, engine restart or orders.

## Confirmed failures and changes

- Real PaperTrader cycles with corrupt JSON or a directory at halt.json entered
  the strategy. Both regressions failed before correction. Read/decode errors now
  trip before strategy execution; absent files and valid halted=false payloads
  remain distinct. An existing risk trip retains its original cause.
- Actual graceful shutdown omitted kill_switch_state from its final checkpoint.
  The shutdown→disk reload regression failed because the restored switch was not
  killed. Final checkpoints now include the risk snapshot. The regression drives
  the real equity drawdown trigger, verifies its exact cause survives reload,
  and verifies the next actual PaperTrader cycle never enters its strategy.
- Simulation paper startup restored then unconditionally reset every kill switch
  and deleted the shared halt file. Both unconditional clear operations are
  removed. Existing Alpaca reason-owned preflight recovery remains unchanged.

## Validation

Initial focused suites: **40 trader-cycle**, **16 shutdown**, **50 preflight** tests passed.
Pre-fix evidence: /private/tmp/ipc-halt-red-cycle.log (2 failures) and
/private/tmp/ipc-halt-red-restart.log (1 failure). Final full gate recorded below.

## Open boundaries

A healthy paper restart with a retained shutdown sentinel also remains halted
until explicit operator recovery: global halt payloads lack per-book ownership,
so automatic deletion cannot establish that this book owns the stop. Automatic
ownership-safe recovery is **OPEN**.

IPC temporary-file collisions, heartbeat writer ownership/lost updates, and ML
signal startup TTL/full-instrument identity/incompatible writer schema remain
**OPEN** separate slices. The concurrent #2255 test-path seal and #2199 narrow
startup-position recovery are not duplicated. Detailed read-only evidence and
hermetic probes are in /private/tmp/ipc-residual-audit-20260917.md and
/private/tmp/sibyl-ipc-readonly-20260917/.

The first full gate exposed one additional halt-boundary failure: a dangling
symlink was reported absent by the generic reader. The real trader regression
failed (tick entered). read_halt now probes the entry itself, accepts only regular
files, and treats later read/decode failure as unknown stop state. Missing entry
remains permissive. The other full-gate checks passed; final rerun follows.

Final `just pre-push` exited **0** on 2026-09-17 against BASE_REF=37690b4d2;
log: /private/tmp/ipc-halt-prepush-final-20260917.log. Ruff and all repository
config/drift/doc/session gates passed; OCaml build and test passed, including the
new halt cases. The scoped gate correctly skipped mypy/Python tests because this
slice changes no Python source. The targeted halt group now has 8 cases; the full
trader suite has 41, shutdown 16, and #2199 preflight 50. No production proof is
inferred from these hermetic regressions.

## Independent review portability correction

Review of f6e9feb9 found macOS-only `/private/tmp` prefixes in two new tests.
Both now use the platform temporary directory plus unique mkdtemp creation.
Focused checks with a distinct TMPDIR passed (8 halt cases, 4 shutdown cases),
and files were observed under that selected directory. Fresh full `just pre-push`
exited 0; log: /private/tmp/ipc-halt-portable-prepush-20260917.log. Production code
is unchanged by this correction. Parent retains exact-head publication review.
