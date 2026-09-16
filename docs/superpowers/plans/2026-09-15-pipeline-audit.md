# Pipeline wiring audit

Base: `4213fe4cde18738060cc66292bddfc8ff9658751` (`origin/main`, fetched 2026-09-15).

## Scope

Trace each domain through configuration, factory construction, model identity,
context and prediction, risk/execution, settlement, measurement and learning.
Review the supervisory brain and Python/OCaml/R IPC separately. Deep vertical
reviews cover NFL, NHL, MLB, economics and weather. Inspect gmk read-only to
distinguish repository wiring from the running configuration.

## Work and ownership

1. Core worktree: shared factory/registry/runtime contracts and overall evidence map.
2. Brain worktree: supervisor and Architect checkpoint/registry consumers.
3. Sports worktree: NFL/NHL/MLB contract semantics and domain pipeline.
4. Environment worktree: economics/weather context, forecasts and settlement.
5. IPC worktree: interprocess schemas, event delivery and halt persistence.

Each worktree starts from the same base. Agents audit independent surfaces and
report concrete reproductions before bounded fixes. Shared factory changes use
disjoint functions. Preserve the primary checkout and all existing user work.

## Evidence and verification

- Record producer and consumer locations, payload meaning, units, identity,
  lifecycle and failure behavior for each edge.
- Historical docs and memories are leads, not proof of deployment.
- Use real producer/consumer objects with injected external dependencies for
  regressions; demonstrate failures before fixes.
- Run relevant existing suites, then combine independent changes and check
  factory/consumer integration. Run repository pre-push checks and record any
  baseline failures.
- Independently review the final diffs. Publish focused draft PRs, verify their
  remote heads and draft status. No merges, co-author trailers or deployments.

Broader actuation/promotion-policy changes remain explicit findings when they
need a separate design; an audit must not activate dormant learning or trading.

## Audit completion scope

The five initial workstreams produced six code branches (sports cohorts needed
an independent context/measurement repair) and one weather geometry design with
an executable reproduction. Detailed findings and timestamped fleet evidence
are in `docs/audits/2026-09-15-pipeline-audit.md` and the companion branch reports.
Independent review added registry-outage recovery, consistent settlement
identity, and downstream brain metric/inventory regressions before publication.
