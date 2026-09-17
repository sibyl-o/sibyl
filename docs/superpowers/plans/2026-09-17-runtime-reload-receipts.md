# Runtime reload receipts

Scope: truthful SIGUSR1 configuration/sidecar application on actual LiveTrader
objects. Parent #2258 deliberately leaves effective configuration unconfirmed.

1. Reproduce risk-config shadow mutation, configured-sidecar path mismatch,
   invalid-value partial mutation and absent nested strategy application.
2. Keep TOML hot reload bounded to its implemented polling interval. Report
   requested differences requiring restart; do not relabel unapplied risk/strategy
   values as the active declared configuration.
3. Read the configured override file once, record its exact content digest,
   validate numeric fields before mutation, and apply the existing supported
   min-edge/Kelly controls to actual directional leaves. Missing/cleared overrides
   restore the declared baseline when monitoring is enabled. Explicit unsupported
   keys and missing recipients remain visible. A false kill-switch flag never
   clears a real risk trip.
4. Publish field-specific reload observations in the existing process/book
   receipt without changing its globally unconfirmed configuration status.
5. Focused actual-object/factory tests, lint/type checks, independent review and
   combined verification before a draft PR. No daemon signals, live state edits,
   training, deployment or automatic clears.
6. Review follow-up: bounded, no-follow regular-file snapshots for all five TOML
   layers, exact-byte parsing and regressions for FIFO/dangling/oversized inputs.
   Preserve normal startup loader semantics and source precedence.

Limits: no broad runtime risk-object reconstruction, no all-field configuration
attestation, no atomic cross-process sidecar writer redesign. Legacy callers of
ConfigAdjuster remain a separate write-path concern.
