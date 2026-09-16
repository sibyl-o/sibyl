# Economics original-release evidence follow-up

Base: #2232, `aa13ba11a23ca8445a943a1c46ec67203b45337d`.

## Gap and correction

Original CPI/FOMC records were cached only in memory. The factory discarded
their source URL, digest and body when returning a settlement, and the ledger
retained only the scalar. A restart/source outage could therefore strand an
already-observed release and settlements could not identify their exact source.

The factory now requires local immutable archive admission before returning
original-release outcomes. Source records are reparsed, scalar/target/date/URL/
digest fields must match the source, conflicting existing records are never
replaced, and failed admission leaves the contract pending. Fresh providers
can resolve from the archive while offline. Publication-time checks still apply.

Both the executed and forecast paths carry a compact `realized_source` snapshot
onto the event and ledger row. The snapshot has target identity, scalar, source
URL, decoded-HTML digest, publication/capture timestamps, archive key and record
digest. File retry replay and PG event serialization preserve it. Multiple model
identities for a contract receive the same admitted evidence.

## Shared prerequisite and activation

This draft deliberately reuses the exact nullable provenance additions and
migration 068 from #2233. These identical hunks compose when the weather draft
is combined; they are not a second schema history or a destructive migration.
The otherwise-unused `weather_target` additions accompany that shared migration.
Apply the migration before running either new writer. No migration was run here.

`SIBYL_ECONOMICS_RELEASE_ARCHIVE` selects the archive directory; default is
`data/economics/original_releases`, relative to the process working directory.
Other provider callers remain unarchived unless they explicitly opt in; they
cannot request an admitted provenance snapshot without archived evidence.

## Boundaries and remaining work

- Host-local immutable evidence, not replicated/object storage. Deployment
  needs a retained writable archive and backup/shared-storage policy.
- The content digest covers the decoded UTF-8 HTML used by the parser, not
  raw HTTP transfer bytes. No cryptographic upstream authenticity claim.
- No historical backfill/relabeling, production model fitting, live operations,
  service restarts, merges or registry promotion.
- PAYROLLS/GDP/RATECUTCOUNT keep their prior paths and do not acquire original-
  release evidence labels. Original-vintage model input coverage remains separate.
- Source snapshots revalidate the archive before each issuance, including cached
  observations; lost or changed evidence keeps new settlements pending. This
  is not a database transaction/outbox with
  the source files or proof of exactly-once settlement delivery.

## Validation

Initial archive API tests: five failures before implementation. Factory evidence
handoff/write-failure regressions: two failures before wiring. Focused real
factory/LiveTrader/ledger suites: 367 passed, four integration tests deselected.
No live DB or external HTTP used. Final gate/review results follow below.
