# Runtime reload observations

## Confirmed defects

LiveTrader copied reloadable TOML risk/strategy values into its stored SibylConfig,
but only propagated polling interval to a live runtime object. Its success logs and
configuration hash could therefore describe requested values that never took effect.
Sidecar reload always read data/monitor_overrides.json, ignoring the configured
monitor path, and updated edge before validating Kelly cap. It skipped directional
children under wrappers. No field-specific application receipt existed.

## Repair

TOML reload compares the full resolved dataclass/mapping structure, excludes private
bookkeeping, and reports field paths without secret values. Only polling interval
is applied. Every other changed field, including model identity and monitor settings,
requires restart; stored declared values remain unchanged. No restart is performed.
Every TOML layer (system, user, project, explicit and SIBYL_CONFIG) uses the same
bounded regular-file reader during reload. Each source is limited to 64KiB; links,
FIFOs and directories are rejected. Returned bytes are parsed without reopening
the path, preserving merge priority and environment interpolation. Startup's
default loader behavior is unchanged. This is a per-source snapshot, not an
atomic snapshot across all files or a network-filesystem latency guarantee.

Sidecar reload reads the configured regular file once (64KiB maximum) and records
its content SHA256. Both numeric parameters are validated before either changes.
Monitoring-enabled directional leaves behind the existing ensemble/child seams
receive min_edge_cents and kelly_fraction_cap. Missing/cleared entries restore the
declared baseline. Unsupported keys/recipients and disabled monitoring are explicit.
Only true file absence means cleared: existing dangling links, FIFOs, directories,
unreadable or malformed content are rejected without replacing numeric parameters.
A true legacy stop request is acknowledged only if the risk latch is actually set;
a false flag cannot clear a risk trip. This is not a new risk-reset mechanism.

Reports include their original observation time, source digest, actual applied
values, unapplied fields and recipient count. The existing process/book runtime
receipt carries them; later heartbeats do not freshen the application time. Broad
configuration_confirmed remains false. No receipt claims that a subsequent file
revision was applied, that every runtime parameter is covered, or that a requested
model was loaded.

config_digest now excludes private counters/timestamps. Expected-book declarations
must use the current helper; older bookkeeping-inclusive hashes are not equivalent.
This change does not generate a deployed declaration or signal a running daemon.

## Verification

Initial 13 real-object regressions failed, including a corrected default-path probe
showing edge19 left behind by an invalid cap. The independent review reproduced
structural TOML omissions and bookkeeping hash changes, plus a blocking FIFO and
dangling-link baseline reset. Those review cases have regression coverage. Real
Sidecar/LiveTrader/RuntimeReceipt paths use temporary files and no network or DB.

Focused reload/legacy hot-reload selection:32 passed. The complete receipt module
and new reload module are tested separately. Raw logs:
/private/tmp/runtime-reload-red-complete-20260917.log,
/private/tmp/runtime-reload-review-red-20260917.log,
/private/tmp/runtime-reload-focused-final2-20260917.log,
/private/tmp/runtime-reload-receipts-final-20260917.log.
One intermediate test invocation blocked asyncio's local Unix socketpair; rerun
allowed Unix sockets while retaining the network socket block. A test's incorrect
DomainConfig constructor was fixed; the independent original probe establishes the
structural omission separately. These setup errors are not production defects.

Final independent rereview and combined repository gate are required before draft
publication. No broad Python suite is run on this older parent without #2255.
The follow-up TOML regressions reproduce blocked reads in all five source layers
and incorrectly accepted optional dangling/oversized files (nine expected failures,
one directory case already rejected). Raw red log: runtime-toml-red-20260917.log.
An initial new fixture incorrectly expected numeric coercion of an interpolated
string; corrected to test supported string interpolation independently of numeric
precedence. Production coercion semantics are unchanged.

## Remaining scope

Runtime risk-object reconstruction, all-parameter effective configuration, optional
four-level autonomy actuation and deployed receipts remain open. Factory startup
sidecar coercion and ConfigAdjuster's shared fixed staging/RMW writer are existing
separate paths; this patch does not attest them. Unsupported strategies need their
own explicit parameter adapters. No training, deployment, process signal, live
state mutation or production database access occurred.
