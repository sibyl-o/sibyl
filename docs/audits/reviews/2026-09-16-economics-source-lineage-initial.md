# Independent economics source-lineage review — raw findings

Reviewer: weather_training agent. Date: 2026-09-16.
Review target: uncommitted source worktree /private/tmp/sibyl-economics-lineage-20260916,
base aa13ba11a23ca8445a943a1c46ec67203b45337d. No target files edited.

## E1 — confirmed test-gate failure (medium)

`tests/unit/domains/economics/test_release_archive.py:10` imports helpers through
`tests.unit...`. The repository's pytest entry point does not put the root on
sys.path, so this fails collection even though `python -m pytest` succeeds.

Reproduction:

    PYTHONPATH=src RENV_CONFIG_AUTOLOADER_ENABLED=false /Users/dro/rice/sibyl/.venv/bin/pytest tests/unit/domains/economics/test_release_archive.py -o addopts= -q --tb=short

Result: ModuleNotFoundError: No module named 'tests'; collection interrupted.
Raw log: /private/tmp/economics-archive-review-import.log. Remove cross-test imports
or use shared fixture files/helper placement valid under the actual gate.

## E2 — confirmed cached source admission bypasses later corruption (medium; adjudicate scope)

`OfficialReleaseProvider._read` returns cached successful releases indefinitely
before calling ReleaseArchive.read. `provenance` returns cached proof without
checking that its archived bytes still exist/match record_sha256. Thus the factory
can continue issuing settlements/proof against missing or corrupt archived source
until restart, contrary to an unqualified 'archive failures remain pending' claim.

Independent probe: fetch valid mock CPI 2025-07, obtain its proof, overwrite its
archive path with literal `corrupt`, call `.cpi(2025, 7)` and `.provenance` again.
Observed:

    {"same_process_still_returns_release": true, "proof_still_returns": true, "archive_content": "corrupt"}

Source scalar remains the previously admitted correct value; the lost guarantee
is durable retrievability/evidence at new settlement time. Either revalidate the
archived digest at provenance issuance (no upstream fallback) and keep pending,
or explicitly document immutable-storage enforcement/monitoring and that corruption
is only detected on a provider restart. The current read path cannot enforce a
blanket corruption refusal while keeping this cache behavior.

## Source inspection

The write-through flow otherwise reparses source HTML, checks declared scalar/hash
fields, uses fsync + atomic no-replace hardlink, and refuses a conflicting existing
record. Factory admits proof before appending a settlement; both executed and
forecast paths carry realized_source, and the ledger/event/file/PG payloads preserve
it. Legacy events remain nullable. Archive identity is period/meeting-specific and
source URLs/parsers enforce existing target definitions. Publication time is checked
on archive/cache reads. No claim of upstream cryptographic authenticity is made.

Further conflict/write-failure probes and affected tests will be appended after
execution. This is the raw review before author adjudication, not a final sign-off.


## Additional independent probes

`/private/tmp/test_economics_archive_independent.py`: **4 passed** in 1.53s.
Probes verify conflicting write preserves exact first bytes; altered scalar with
unchanged source is rejected; fsync failure admits no release/proof and leaves no
published record; wrong-period file substitution is rejected. Raw log:
`/private/tmp/economics-independent-probes.log`.

Archive/provider/factory existing tests (`python -m pytest`): **47 passed** in
0.97s, `/private/tmp/economics-review-focused.log`. This does not close E1 because
the full gate uses the distinct pytest entry-point import environment. E2 remains
reproducible at this checkpoint. No additional source finding from these probes.
