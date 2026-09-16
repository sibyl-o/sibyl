# Independent economics lineage follow-up review

Reviewer: /root/weather_training. Date: 2026-09-16.
Exact reviewed commit: beed89ce4d5d10388d21f00466e88d5cf3ce0d1c.
Worktree: /private/tmp/sibyl-economics-lineage-20260916.
Read-only review; no repository edits, remote actions or live DB operations.

## Disposition

No blocking findings remain in this bounded correction. E1 and E2 from
/private/tmp/weather-review-economics.md are closed by independently verified fixes.

### E1: actual pytest entry-point collection — closed

The archive test now owns its small source fixtures and does not import another
test through the tests namespace. I ran the actual virtualenv `pytest` executable,
not `python -m pytest`, using PYTHONPATH=src and -o addopts=:

    tests/unit/domains/economics/test_release_archive.py
    tests/unit/domains/economics/test_official_releases.py
    tests/unit/cli/test_economics_official_settlement.py
    tests/unit/execution/test_economics_source_lineage.py
    tests/unit/learning/test_alpha_event_ledger.py

Result: **121 passed, 4 skipped in 1.03s**.
Log: /private/tmp/economics-final-review-focused.log.

### E2: cached release issuing proof against damaged archive — closed

OfficialReleaseProvider.provenance now reparses the current archive record and
requires the same canonical release and the complete originally admitted source
proof, including the exact record digest and capture metadata. A cached scalar
alone therefore cannot authorize a fresh settlement proof. The factory requests
that proof before appending the settlement and converts validation errors into
pending contracts without source metadata.

Tracked same-factory tests cover corrupt bytes, a missing record, and a valid
replacement preserving the scalar but changing capture metadata. All passed in
the actual pytest entry-point run above.

I also extended the original external probes with three independent cached-
provider cases. They confirm cached scalar access remains available, proof
issuance raises on each damage class without network refetch, and restoring the
exact original bytes restores the exact original proof without refetch. That
behavior preserves immutable admission and recoverability without silently
adopting a different source snapshot.

External file: /private/tmp/test_economics_archive_independent.py.
Result: **7 passed in 0.27s** using the actual pytest executable.
Log: /private/tmp/economics-final-independent-probes.log.
The other four probes recheck first-write conflict preservation, altered scalar
rejection, fsync failure with no proof/publication, and wrong-period substitution.

## Consumer/source boundary

The focused suite includes the real factory → SettlementBatch → LiveTrader
executed and forecast paths → SettlementEvent/AlphaEventLedger SQL boundary,
model-version fan-out, PG serialization and pending JSONL replay. Raw source HTML
remains in the local archive; scalar and source references remain paired through
those consumers. The existing pending-on-archive-failure rule is now enforced on
each factory proof issuance even while the original scalar is cached.

## Limits

This is offline source/fixture evidence. It does not authenticate BLS/Fed payloads
cryptographically, guarantee future retention or cross-host backup, create a DB
outbox, rewrite historical events, demonstrate model skill, or deploy a migration.
The root's full repository gate is separate and was still running at review start;
its eventual receipt must be reported independently of these focused checks.

## Concurrent gate-only annotation note

After the focused checks, final status inspection found two uncommitted local
variable annotations in release_archive.py (`parsed: Release | None` and
`release: Release | None`) added by the author for mypy. I inspected that exact
diff: no executable statement or control flow changed. The source behavior reviewed
above is beed89ce; these two annotations do not alter the E1/E2 disposition. The
final report should name the author's eventual committed annotation head alongside
the full gate receipt rather than implying this review modified the checkout.
