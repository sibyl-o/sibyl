# Runtime receipts for paper trader control

Scope: forward-only code, local tests and a draft PR. No host operations.

The existing PID-only acknowledgments cannot reject PID reuse or detect a second
unacknowledged trader. The registry independently resolves paths and labels;
neither a registry label nor a restart request proves loaded artifact contents.

## Runtime inventory and control

Each LiveTrader writes an atomic receipt at start, every 15 seconds independently
of its trading cadence, and on stop. The receipt binds a random instance ID to
Linux boot ID/PID/start ticks, absolute checkpoint book identity, domains, mode,
declared input configuration digest and source path. Receipt paths use instance IDs,
so two books in one process cannot overwrite each other. Stop invalidates the
receipt before teardown. The control transport directory is shared with pause
requests; absolute SIBYL_SUPERVISOR_CONTROL_DIR is required across working dirs.

A read-only Linux /proc census independently discovers local `sibyl run`
processes, including both systemd scopes and tournament instances. It also checks
all receipt PIDs. Missing/unreadable process inventory, missing/malformed/stale or
future receipts, duplicate book ownership and process identity mismatches refuse
confirmation. The output names its local CLI scope; cohort recorders, external
hosts and other entrypoints are not implicitly certified. No receipts is unknown,
not success. An inventory is a point-in-time observation, never a permanent fence
against processes that start later.

A domain is confirmed paused only when a complete nonempty inventory has fresh
running books for that domain and each book's current observation matches the
current request revision and has no unresolved tracked orders. The observation
lives in the book receipt rather than a PID-only file. Stale request observations
cannot be made fresh by an unrelated heartbeat. Untracked venue orders and orders
already in flight remain outside the cancellation guarantee.

SupervisorWatcher and Architect StateCollector consume this same read-only
summary; producing a pause never reports successful application.

## Loaded artifact evidence

Hashing a path after load is inadequate: the path may now refer to different
bytes. Capture exact input bytes at the deserialization boundary and keep requested
registry labels separate from observed artifact hashes. Evidence must name its
coverage, and unknown auxiliary/calibration paths cannot claim full-pipeline
confirmation. No loading, prediction or risk policy changes are authorized here.

## Validation

Use actual filesystem/process fixture trees and real LiveTrader/TradeExecutor
components with external venue ports isolated. Regressions cover uninstrumented
processes, PID reuse/boot changes, stale/future/malformed receipts, two books and
duplicate ownership, pause revision supersession, cancellation failure and stop.
No fixtures are installed as deployed receipts.

## Declared cohort and first adapter decision

`expected_books.json` is an independently reviewed intended-cohort declaration,
not generated from observed receipts. It binds absolute book/config paths,
declared input config hash, sorted domains and mode. An absent/invalid/empty declaration
is unknown evidence. Per-domain model expectations additionally require the
model ID, integer version and content digest; runtime artifact confirmation needs
both requested identity and complete loaded-content coverage to match.

NFL has a finite adapter (three XGBoost models, ordered features, metadata,
calibrators, five optional ensemble seeds, feature schema and PSI reference).
Read these once into a size-bounded private snapshot; deserialize that snapshot.
Unknown files and unsupported domains preserve original loading while explicitly
refusing complete attestation. MLB/NHL sibling Bayesian and crypto expert loaders
need dedicated follow-up adapters; a base-weight-only digest is never promoted to
full confirmation. Tests use untrained zero-tree XGBoost artifacts, not model
training or deployment.

## Effective configuration coverage

`config_sha256` identifies declared input only (`config_identity_scope` is
`declared_input`). Factory sidecars and later strategy/risk overrides can change
running behavior without changing that hash. `serving[domain].artifact_confirmed`
reports only complete inventory plus matching loaded artifact evidence. The
stronger `confirmed` and `configuration_confirmed` remain false with
`effective_configuration_unattested`, even when every artifact matches. Effective
strategy/risk configuration adapters and revision-bound override acknowledgments
remain required follow-up work; this slice does not certify those settings.
