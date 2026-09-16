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

Independent review found two gaps: pytest-entry-point imports of other test
modules, and cached proof surviving archive loss. Both were reproduced and
corrected. Tests now run from the actual pytest entry point; every provenance
issuance revalidates archive contents and compares the original snapshot.
Reviewer follow-up: 121 passed, four skipped, plus seven independent corruption,
conflict, missing-file, write-failure and restoration probes. Raw initial and
follow-up reviews are retained in `docs/audits/reviews/2026-09-16-economics-source-lineage-*.md`.

Full `just pre-push` exited 0 on source represented by `c4a3391a`: 5,997 Python
tests passed, 148 skipped; mypy seven changed sources; repository checks and
88 session guards passed; OCaml 1,538 cases across 117 suites. Log:
`/private/tmp/economics-lineage-prepush2.log`. The initial gate stopped on two
missing union annotations; the successful rerun includes those corrections.
No production services, external network or database integration were exercised.
