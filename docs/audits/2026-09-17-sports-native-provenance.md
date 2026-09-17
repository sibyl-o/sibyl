# Native sports extraction provenance

Base: `f89c4a109` (static-only admitted sports score). This slice binds new
NFL/MLB/NHL XGBoost bundles to the Python implementation, fixed resources and
constructor settings actually used for native extraction. It does not admit a
new production model or establish empirical skill.

## Reproduced problem

A real `MLBPredictionModel._extract_features` → `MLBFeatureExtractor` →
`ParkExtractor` fixture changed `park_factor_runs` from 1 to 9 by changing a
package-side JSON lookup. The original sports manifest admitted both values.
A second probe warmed the legacy module cache with 1, changed the file to 9, and
observed 1 from the warm cache and 9 from a fresh cache, still under the same
manifest. Hashing the current file during model serialization would therefore
misdescribe the bytes used earlier during extraction.

The initial independent evidence is recorded in
`/private/tmp/sibyl-sports-residual-fixtures-20260917/extra_results.json` and
`/private/tmp/sports-native-provenance-park-cache-results-20260917.json`. Those are
temporary audit fixtures, not training data or portable production artifacts.

## New contract and actual route

1. Each trainer captures `NativeProfile` before starting extraction workers.
   Workers are constructed through the same captured profile, using its frozen
   resources. The trainer checks every worker's effective configuration and the
   loaded implementation after extraction, before evaluation, and before save.
   A missing extraction receipt cannot be replaced by a hash taken at save time.
2. Version 2 `sports_artifact.json` binds `native_profile.json`, the native digest
   in `sports_validation.json`, and MLB's `native_park_factors.json`, alongside
   existing heads/features/calibration files. Existing offline writer callers
   without a captured native profile remain explicit version 1 producers.
3. Actual model loading validates the admitted native digest, constructs a fresh
   matching extractor, and clears native state on unload/failure. Native bytes
   reread after artifact validation must still match the already admitted digest.
4. The prediction path checks the actual model extraction adapter and actual
   extractor before using it, then rechecks after extraction. Provenance errors
   occur outside sub-extractor fail-soft NaN handling and cause abstention.
   Compatible models preserve their static calibrated probability, confidence,
   interval and exact feature snapshot.
5. Successful results identify `native_provenance=verified` and
   `native_profile_sha256`. Supported older bundles continue static serving with
   `native_provenance=unverified_legacy` and no native digest. A malformed version 2
   bundle fails; it does not fall back to legacy.
6. Candidate promotion requires native evidence matching the current runtime.
   Archived incumbent evidence still supports integrity-checked comparisons even
   when its historical native implementation differs from today's code. Existing
   common-game, label, chronology and static-score gates remain in effect.

## What the fingerprint covers

The profile serializes **actual loaded** Python code objects, nested code,
executable constants, defaults, keyword defaults and closures. Filename and line
metadata are excluded, so identical code in another checkout has the same
identity. Classes include their own feature methods and static constants;
extractor instances include component class bindings and effective settings,
including NFL lookback/semantic configuration, NHL EDGE/xG configuration, and
MLB Glicko parameters. Foreign global namespaces and unknown Sibyl helper/lazy
imports are refused. Module scalar/container constants and imported fixed
lookups are included. The profile records Python implementation/major-minor and
NumPy/Pandas versions; it does not attest package binaries.

The fixed module inventory in `sports_native_provenance.py` includes:

- NFL orchestrator plus 11 active leaves, and its shared futures Elo implementation.
- MLB orchestrator plus 10 active leaves, shared Glicko implementation and imported
  opening-snapshot time constants.
- NHL orchestrator plus 11 active leaves, and both actual imported/lazy conference
  and division mappings.
- Shared adopted-feature evaluator/DSL and the model's native extraction adapter.

New dependencies require review of this inventory; unknown bindings are not
silently omitted. Unwired research extractor modules are outside the inventory.
Source-file hashes are separately labeled `source_files_on_disk_evidence_only`:
reading today's source file does not prove that Python loaded those bytes.
Implementation comparisons use the loaded callable profile, not that evidence.
Static import-check results cache by immutable code object and supported module
set; actual mutable constants and instance configurations are rechecked.

MLB's verified park map is parsed from captured bytes into nested immutable
mappings. Those exact bytes travel with the artifact. Verified instances bypass
the process-global legacy park cache; models with different park snapshots can
coexist. A later change to the checkout's default park file cannot alter an
admitted model. Missing/malformed resources fail admission; an unknown venue is
still an ordinary missing observation.

## Evidence

The new native tests use serialized zero-tree XGBoost heads, real native
extractors, actual factory/registry loading, fixture DataFrames and temporary
resources. They cover code/default/constant/config/helper drift, malformed and
unknown profiles, relocation invariance, profile/resource swaps, worker changes
during extraction, legacy compatibility, archived evidence and replaced native
model adapters. Initial red receipts are in `/private/tmp/sports-native-red*`.

Final focused command covered native/static admission, artifact/validation,
all three model and trainer suites, MLB park extraction, NFL calibrated ensemble,
and sports promotion:

- **371 passed in 4.74s** — `/private/tmp/sports-native-focused-final-20260917.log`.
- Mypy: **12 source files passed** — `/private/tmp/sports-native-mypy-20260917.log`.
- Ruff, format and diff whitespace checks passed.

Pre-existing calibration/held-out regression fixtures retain their small
synthetic fitting; their metric and chronology assertions were preserved.
Where those tests intentionally inject precomputed feature rows or fake
extractors, their fixture now explicitly doubles the new native boundary. The
new native regressions independently exercise the real boundary. No production
DB, network, model training, data rewrite, publication or deployment occurred.
Root performs independent review and the composed full gate with IPC isolation.

## Remaining limits: keep open

- **Atomic bundle publication and same-bytes head/evidence loading** remain open.
  Trainers still write files individually; feature_schema follows the sports
  manifest; schema/PSI are outside this sports manifest. Existing model head
  deserialization precedes subsequent artifact revalidation. This slice closes
  the native snapshot admission race, not those other publication/load races.
- The contract identifies the declared Python native extraction boundary. It
  does not freeze observation rows, DB provider implementation/credentials,
  current-season context, NHL EDGE availability, historical revisions,
  observation-derived caches or wall-clock inputs. No arbitrary process-memory
  mutation or interpreter/package binary integrity claim is made.
- NFL semantic features still depend on their existing DB/time query policy;
  sports input availability and point-in-time cohort work remain separate.
- No historical model is retroactively called native-verified. Existing legacy
  candidates need new native-backed evaluation before promotion. Multi-target
  and other previously unsupported score compositions gain no new admission.
- The native profile is evidence of composition, not evidence that any feature
  or model has predictive skill. No production replacement was trained.

## Independent review followup: v2 evaluation lineage at serving admission

Independent review at `a74004628256bc1dcc6bd3e8e49b09cf34e93eac` reproduced a
P2 integrity mismatch: a rehashed version 2 evaluation file with a contradictory
native digest was rejected by the promotion reader but accepted by the actual
NFL/MLB/NHL factory serving paths. The writer already prevented creating that
bundle, but shared admission did not enforce the internal relationship.

Shared artifact admission now requires v2 evaluation evidence and checks its
native digest against the manifest/profile using the exact evaluation bytes
whose manifest hash was verified. Missing, null, nonstring, malformed or
contradictory digests, a non-object document, and a missing evaluation file refuse
admission. Actual-route regressions also verify failed reload clears heads,
profile and extractor. Explicit legacy version 1 remains supported without
native evaluation. A changing-read fixture prevents a second, unverified read
from supplying the semantic lineage check.

Corrected red evidence:
`/private/tmp/sports-native-admission-lineage-corrected-red-20260917.log`
(**21 failed, 3 passed**, against the frozen admission function, installed only in
that temporary test process). The regression uses unload/load because calling
load on an already-loaded instance intentionally does not re-enter admission.
Final focused result: **175 passed in 4.80s**, including all native/trainer and
promotion lineage checks; original independent three-route probe also passes.
Logs: `/private/tmp/sports-native-admission-lineage-final-20260917.log` and
`/private/tmp/sports-native-independent-probe-fixed-20260917.log`. Mypy passed for
the changed source; Ruff and format passed. No source changes outside the shared
admission guard, its focused regressions and this evidence note were made in the
followup. Atomic bundle publication and the other documented same-bytes loading
limits remain open; this checks only the admitted evaluation snapshot's native
lineage. No real training, DB, network, deployment or promotion occurred.

## Combined-suite fixture follow-up

The combined gate exposed four additional pre-existing synthetic-extraction
fixtures outside the initial focused set. Reproduced on `cf1c2b100`: four failed,
four passed (`/private/tmp/sports-native-fixture-red-20260917.log`). Venn-ABERS'
mocked batch now supplies the explicit fixture receipt. The three sports formula
roundtrips use the existing native worker fixture seam rather than patching a
removed trainer constructor alias. Their real small synthetic fits, held-out
cohort checks, artifact reload and saved-formula probability assertions remain.

The roundtrip first asserts successful native-profile loading, then explicitly
marks its manually substituted serving rows unverified; native extraction
admission remains independently covered. No production checks changed. These two
modules plus the native provenance suite pass: **67 passed in 3.12s**, one
synthetic one-class AUC warning (`/private/tmp/sports-native-fixture-green-20260917.log`).
Ruff, format and diff checks pass. Parent reruns the composed gate.
