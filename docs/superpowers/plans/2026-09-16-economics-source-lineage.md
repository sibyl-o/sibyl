# Original economics release lineage

Continue the #2232 audit with an isolated, draft-only follow-up. No deployment,
database migration execution, historical relabeling, model training or promotion.

## Confirmed gap

The official-release provider retains source HTML and its digest only in memory.
The factory settler then drops even the source reference. A restarted process
cannot reproduce a settlement while the source is unavailable, and ledger rows
cannot identify which archived release supplied their scalar.

## Design and limits

- Store a validated, immutable release record per CPI reference month or FOMC
  meeting. Preserve the decoded UTF-8 source HTML that the existing parser hashes;
  this is not a claim to have captured original HTTP transfer bytes.
- Write through a temporary file, fsync, and atomic no-overwrite link. Reparse
  records when reading, validate their fields/digest, refuse conflicts/corruption.
  Archive failures keep original-release contracts pending.
- The factory opts into the local archive at
  `SIBYL_ECONOMICS_RELEASE_ARCHIVE` (default `data/economics/original_releases`).
  Other provider users retain the existing explicitly unarchived API.
- Carry a compact source snapshot through SettlementBatch, SettlementEvent,
  file/PG serialization and both executed/forecast ledger writes. Raw HTML stays
  in the archive. Reuse the additive `realized_source` wire/schema from #2233;
  its identical migration 068 is included as the shared schema prerequisite.
- No signed-source/authenticity claim, cross-host replication, database outbox,
  legacy backfill, archive retention automation or original-vintage model claim.
  Operators must retain/back up the configured archive before deployment.

## Steps

1. Reproduce loss across provider restart and missing source handoff.
2. Implement archive validation/admission and provider/factory write-through.
3. Reuse nullable provenance wire and preserve evidence on both settlement paths.
4. Test offline recovery, corruption/conflict/disk failure, embargo, round trips,
   identity fan-out and ledger persistence. Run required pre-push checks.
5. Independent review; publish only a draft based on #2232 with shared #2233
   provenance prerequisite and precise verification/remaining-gap notes.
