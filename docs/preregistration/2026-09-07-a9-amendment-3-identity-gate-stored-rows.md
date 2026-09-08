# A9/C4 Amendment 3 — the §2.1 byte-identity gate compares stored rows, not provenance-bearing digests

**Status: DRAFT — unsigned.** Two operator surfaces, in this order and only
this order: the sign-off surface is `§8`; the identity-baseline addendum is
`§9`. Both are unsigned in this document as filed. Until `§8` carries the
operator's signature the whole of this amendment is INERT: the deployed driver
takes the pre-amendment path and BEHAVES as commit `2690f293e` does, producing
the same artifacts in the same shapes. §7 states the one exception exactly — the
sealed attempt manifest gains three additive keys naming which regime ran, which
gate nothing and enter no `param_sha`.

**Amends:** `2026-09-05-a9-amendment-1-parallel-generation.md` (Amendment 1) —
its §2.1 gate DEFINITION only: what "byte-identical" is measured against, and
how. Amendment 1 §2.2 (the ceiling and its projection) is NOT touched by this
document. Amendment 2 (`2026-09-06-a9-amendment-2-ceiling-vs-measurement-noise.md`,
PR #2133, unmerged at the time of this drafting) governs the ceiling; this
document neither depends on it nor conflicts with it, and their driver changes
are disjoint. Every other provision of Amendment 1 and of the operative
registration (`2026-09-02-a9-composition-tolerance-calibration.md`, #2093) is
untouched and re-affirmed. **Requires Amendment 1 in force** — this amendment
amends an Amendment 1 provision, has no meaning under the pre-amendment regime,
and the driver refuses it there.

---

## §1 Purpose — the gate refuses on provenance it was never asked to compare

Amendment 1 §2.1 registered a byte-identity gate whose subject is *corpus
content*. The deployed implementation compares a digest that also covers the
driver file's own sha256, so the gate refuses whenever the driver file changed
between recording and launch even though no random draw moved. This amendment
replaces the comparison's SUBJECT with an explicit, registered field allowlist
over stored rows, and re-classifies the code-provenance stamp as reported
evidence rather than a refusal input. Nothing else about the gate — its
occasion, its hardness, its consequence — changes.

Amendment 1 §2.1, quoted verbatim (the identity argument):

> - Every random draw on the generation path is derived from per-corpus
>   keys (`random.Random(<derived key>)` or BLAKE2b; grep-verified across
>   all seven modules — no process-wide or unseeded RNG; the only shared
>   stream is the registered derivation bootstrap stream named in island
>   №1), so corpus bytes are **invariant to scheduling and interleaving**,
>   and MUST NOT depend on tmp path, PID, or wall time.

Amendment 1 §2.1's HARD GATE paragraph, quoted verbatim:

> **The byte-identity harness is a HARD GATE, not an operational nicety.**
> Before any C4 generation at `W > 1`, the deployed driver must verify —
> against pre-recorded `W = 1` digests on pinned seeds that include the
> complete three-cell derivation island — that `W > 1` output is
> byte-identical; any mismatch ⇒ `STRUCTURAL_REFUSAL`, no corpus, no
> verdict. The harness identity (its inputs' digests, coverage, and pass
> result) is recorded in `manifest.json` for the attempt.

**The defect, stated as the observable.** Every A7 row carries exactly 24 keys
(`a7_collector.py:419-447`): 22 generation-content keys, plus two keys that are
stamped from configuration and the clock rather than drawn — `instrument_sha`
(the driver file's own sha256 prefix, `rsi_a9_c4.py:1568`, `:1621-1625`) and
`ts` (wall clock, `a7_collector.py:446`). The deployed comparator
`corpus_digest` (`rsi_a9_c4.py:2178-2195`) strips ONLY `ts`. `instrument_sha`
therefore rides into the digest, so the recorded digest is a function of the
driver file's bytes. Any edit to `scripts/rsi_a9_c4.py` — including the edit
that implements this amendment — changes every row's `instrument_sha` and every
digest, with zero draws moved. On 2026-09-07 that is exactly what refused: all
six probe corpora mismatched on a driver whose generation path was unchanged.
A gate that fires on its own instrument's version string is not measuring the
property Amendment 1 §2.1 registered.

Amendment 1 §2.1's list of forbidden dependencies is "tmp path, PID, or wall
time". It does not name code-provenance stamps, because at drafting time the
stamp was not understood to be inside the compared object. §2 below names them
explicitly, and registers the allowlist so the question can never again be
settled by a denylist that forgot a field.

**What this does NOT weaken.** The stamp is not discarded — §5.2 registers it
as a reported attestation carried in the manifest and printed at launch. The
gate does not become easier to pass by discarding a check: §5.3 replaces the
one thing the stamp was doing (witnessing that regeneration actually happened)
with two witnesses that a reload of the stored rows cannot satisfy, and §5.1's
subject is 22 fields compared byte-for-byte where the digest compared a
64-character summary.

## §2 Registered row-field allowlist

### 2.1 `CONTENT_FIELDS` — the compared 22

In `a7_collector.py:419-447` row-construction order, which is also the order
the driver constant must carry:

```
 1  schema_version
 2  stream
 3  round
 4  pair
 5  arm
 6  collection_index
 7  block
 8  slot
 9  status
10  params
11  invalid_text
12  fingerprint
13  score_s_bits
14  leg_d_bits
15  distance_nats
16  fed_token
17  world_block_id
18  donor_index
19  cell_permutation
20  fed_history_hash
21  payload_hash
22  model_id
```

Twenty-two names, and the count is registered as twenty-two. The driver
constant carries them as an ordered tuple in exactly this order; the order is
load-bearing only for readability of the registration (the canonicalization of
§3.3 sorts keys), but the SET is the compared surface and is fixed here.

`model_id` is content deliberately, not provenance: it is a registered constant
(`_MODEL_ID = "a9-c4-null-jitter"`, `rsi_a9_c4.py:432`), a run under a different
model id is a different study, and the frozen collector's own resume check
already treats it as identity (`a7_collector.py:339-351`). It is stamped, but
what it stamps is the study, not the build.

### 2.2 `PROVENANCE_FIELDS` — the excluded two

```
instrument_sha    ts
```

`instrument_sha` is `_driver_sha()[:16]` (`rsi_a9_c4.py:1568`), a 16-hex PREFIX
of the driver file's sha256, stamped from configuration at collection-config
construction and never derived from a draw. `ts` is `datetime.now(UTC)`
(`a7_collector.py:446`). Neither is a function of the generation keys; both
change with facts Amendment 1 §2.1 declares irrelevant to corpus bytes.

Note, and registered as a known limit rather than a hidden one: `instrument_sha`
comes from a process-cached read (`_driver_sha`, `rsi_a9_c4.py:1621-1625`), so
the per-row stamp cannot itself witness a deploy that lands mid-run. §6's
uncached start/end reads are what witness that.

### 2.3 Schema rule — FAIL-CLOSED

A row whose key set is not EXACTLY `set(CONTENT_FIELDS) | set(PROVENANCE_FIELDS)`
(24 keys) is a `STRUCTURAL_REFUSAL [byte_identity]`, raised before any
comparison, naming the missing keys, the extra keys, which side the row came
from (stored baseline file N, or fresh corpus N), and the row's grid key
`(stream, round, collection_index, block, slot)`.

There is no denylist anywhere in this design. A key added to the frozen
collector is a REFUSAL — never a silent inclusion (which would re-import
provenance into the comparison) and never a silent exclusion (which would
shrink the compared surface without a signature). Growing the collector's row
is a new signed amendment, by construction.

## §3 Artifact format

### 3.1 The baseline directory

The recorded baseline is a DIRECTORY holding the six probe corpora as stored
rows, plus one sealed manifest:

| File | Position | Family | Index | Cell |
|---|---|---|---|---|
| `probe00_r0_cell0.5.jsonl` | 0 | derivation (serial island) | 0 | 0.5 |
| `probe01_r0_cell1.0.jsonl` | 1 | derivation (serial island) | 0 | 1.0 |
| `probe02_r0_cell2.0.jsonl` | 2 | derivation (serial island) | 0 | 2.0 |
| `probe03_r1_cell1.0.jsonl` | 3 | h0 (poolable) | 1 | 1.0 |
| `probe04_r2001_cell1.0.jsonl` | 4 | h1, parity-asymmetric drift (poolable) | 2001 | 1.0 |
| `probe05_r3001_cell1.0.jsonl` | 5 | h1_prime, parity-symmetric drift (poolable) | 3001 | 1.0 |
| `manifest.json` | — | — | — | — |

Positions are the flattened `identity_probe_plan` order, serial island first
(`rsi_a9_c4.py:2198-2240`). The filename stem is `r{index}_cell{cell}` — ONE
definition, index-unique across the six slots; the family is carried in the
manifest's per-corpus record, not in the filename, because the generation
closure is keyed by index and cell and has no family argument. Nothing outside
this table may appear in the directory.

Each `.jsonl` file is the byte-exact `corpus_snapshot.jsonl` that `make_corpus`
writes (`rsi_a9_c4.py:1589`: rows in `_row_sort_key` order, `json.dumps` at its
defaults, `ts` present), copied byte-for-byte and never re-serialized. The
snapshot's own encoding is NOT the comparison subject (§3.3 is); it is preserved
verbatim so that the artifact remains readable by the same strict loader the
generator itself round-trips through.

### 3.2 `manifest.json`

Sealed by `write_sealed` (`a9_artifacts.py:78-101`). Every key below is
REQUIRED; a missing key is a `STRUCTURAL_REFUSAL [byte_identity]` at the launch
gate, never a default.

| Key | Meaning |
|---|---|
| `format` | `"a9-a3-identity-baseline"` |
| `format_version` | `1` |
| `canonicalization_id` | `"a9-a3-content-v1"` (§3.3) |
| `content_fields` | the 22 names of §2.1, in order |
| `provenance_fields` | `["instrument_sha", "ts"]` |
| `recorded_at_workers` | `1` (a literal recorded at recording time, checked on read) |
| `param_sha` | the §7.5 parameter identity of the recording run |
| `geometry_sha256`, `corpus_geometry` | `{k_pairs, h_blocks, slots_per_block, n_rounds}` and its sha |
| `expected_rows_per_corpus` | `3 × n_rounds × 2·k_pairs × h_blocks × slots_per_block` — the `A7Corpus._validate` grid (`a7_corpus.py:105-130`); 11,520 at the registered scale (k=8, h=2, slots=20, rounds=6, 3 streams) |
| `corpora[6]` | per position: `position, family, index, cell, drift, serial_island, file, sha256, row_count, content_sha256, instrument_shas` |
| `driver_sha256_start`, `driver_sha256_end` | UNCACHED reads of `scripts/rsi_a9_c4.py` at recording start and end; must be equal or the recorder refuses to seal |
| `a9_module_shas_start`, `a9_module_shas_end` | UNCACHED reads of the A9 modules, same equality rule |
| `frozen_surface_sha256` | the §6.1.2 frozen-surface digest of the recording run |
| `amendment_1_sha256`, `amendment_3_sha256_at_recording` | the two governing documents as recorded |
| `addendum_signed_at_recording` | `false` — §6 refuses to record otherwise |
| `instrument_sha_provenance` | the §2.2 disclosure as a sentence, carried in the artifact so a reader cannot mistake the per-row stamp for a mid-record deploy witness: the per-row `instrument_sha` is the CACHED `_driver_sha()[:16]`, while `driver_sha256_start`/`_end` are uncached reads and can witness one |
| `environment` | `{python, platform}` |
| `recorded_at` | ISO UTC, informational |
| `cost` | `{corpora_generated: 6, preconditions_skipped: ["feasibility_probe"], why_skipped}` |

`sha256` is over the stored file's bytes. `content_sha256` is over the canonical
content bytes of §3.3 — and per §5 it is a BLOCKING launch-time check, not a
record-keeping convenience.

### 3.3 The canonicalization named by `canonicalization_id`

Given a corpus loaded by `A7Corpus.load` (`a7_corpus.py:59-91`), the canonical
content bytes are:

1. rows sorted by `_row_sort_key` = `(stream, round, collection_index, block,
   slot)` (`rsi_a9_c4.py:1519-1526`) — the single sort key the driver already
   defines once and which `make_corpus` itself writes in;
2. each row projected to `CONTENT_FIELDS` (§2.1), after the §2.3 schema check;
3. each projection serialized as
   `json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=True)`
   followed by `"\n"`, encoded UTF-8;
4. concatenated in row order.

Every keyword is stated explicitly and none is left to a library default.
`allow_nan=False` makes a NaN a refusal rather than a silent non-JSON token.
BOTH sides of the comparison are produced by ONE function from rows that ONE
loader parsed; no second parser exists anywhere in this design, and reading a
stored `.jsonl` with a hand-rolled parser is forbidden. The canonicalization is
pinned in the test suite by a golden vector: a checked-in miniature snapshot
produced by the real `make_corpus`, its canonical bytes' sha256, and a
hand-written expected first line naming all 22 fields.

A change to any step above is a change of `canonicalization_id`, which forces a
re-record (§5's `content_sha256` check is what makes that mechanical rather than
a matter of discipline).

## §4 Custody

Extends the operative registration's §4.4 discipline to this new artifact class,
stated as operational invariants. No sealed A7 corpus row is read by anything
here; §4.4 is unchanged.

(a) **Named, never guessed.** The directory is supplied by the operator via
`--identity-baseline-dir`. There is no default. The driver never invents a
custody location.

(b) **Isolated.** The directory must lie outside the run's `out_dir`, outside
the sealed root `data/research/rsi_run4_a7/`, and must not be an ancestor of
`out_dir`. Violations refuse under `path_isolation` before anything is created.

(c) **Written once.** The recorder writes into a staging sibling
`<dir>.staging` and publishes by rename only after the manifest is sealed. It
refuses if either the target or the staging path already exists. A partial
recording can therefore never appear at the target path.

(d) **Sealed.** On publication every file is `0o444` and the directory `0o555`.
The launch gate refuses any artifact file or manifest carrying a write bit.

(e) **Read under verification.** The manifest is read AT MOST TWICE — once by
the early pre-generation check and once by the gate — and BOTH reads verify its
sha256 against the signed `§9` addendum before parsing. The rows are read ONCE,
by the gate, and only after each file's sha256 has been verified against the
manifest; the gate then parses from a run-local verified copy under `out_dir`
(removed in a `finally`), never a second time from the custody path.

## §5 The gate

**Scope.** Everything in §5 applies to a launch at `W > 1` that is neither a
recording run nor `--feasibility-only`. A `--feasibility-only` projection at any
`W` needs no stored baseline and is untouched by this amendment — that is a
registered Amendment 1 capability and removing it silently would be a change
this document does not make.

### 5.1 The comparison

For each of the six positions: the canonical content bytes (§3.3) of the STORED
corpus versus the canonical content bytes of the FRESHLY REGENERATED corpus.
Equality is byte equality. Slot identity (family, index, cell, drift,
serial_island) is checked positionally first, exactly as the deployed gate does.

A mismatch is `STRUCTURAL_REFUSAL [byte_identity]` — no corpus, no verdict, the
Amendment 1 §2.1 consequence unchanged — and the detail names the position, the
first differing row's grid key, the first differing field, and both values.
All six positions are compared and all mismatches are reported together; the
gate does not stop at the first.

### 5.2 The driver stamp — REGISTERED AS NON-BLOCKING

The gate prints and records:

```
IDENTITY STAMP: baseline driver_sha256=<start[:16]> current=<current[:16]> (same|DIFFERENT); stored instrument_sha uniform=<bool> {<set>}
```

to stdout and into `manifest.json` under `identity_attestation.stamp`, with
`blocking: false`. It never affects the verdict or the exit code. **A DIFFERENT
driver with byte-identical content PASSES.** That is the entire point of this
amendment: the code identity is evidence a reader may weigh, not a gate the
instrument enforces against itself.

Prefix discipline: `instrument_sha` is a 16-hex prefix, the manifest driver
shas are 64-hex. Comparison is prefix-to-prefix with an explicit `[:16]`, never
by string containment.

### 5.3 Anti-vacuity — what proves regeneration actually happened

A gate that compares stored bytes to stored bytes passes trivially. Two
witnesses are registered, BOTH BLOCKING under `byte_identity`:

1. **Wall-clock witness.** The parent records `gate_started_at` before
   dispatch. Every fresh corpus's `ts_min`, taken from the UNPROJECTED rows,
   must be `>= gate_started_at`; and every stored corpus's `ts_max` must be
   strictly less than the corresponding fresh `ts_min`. Stored `ts` values
   survive in the byte-copied files and are parsed before projection, so this
   is a direct proof that the compared fresh rows were minted during this run
   and are not the stored rows read back.
2. **Process witness — pooled positions only.** After regeneration, the set of
   observed worker PIDs minus the parent PID must be non-empty. Stated plainly
   and without overclaim: **this witness covers the three POOLED positions
   (3, 4, 5) only.** Positions 0-2 are Amendment 1 §2.1's serial island; they
   are generated in the parent process by design, the gate's serial runner is
   constructed without PID observation, and no process witness for them exists
   or is claimed. Their non-vacuity rests on witness 1 alone.

The `instrument_sha`-versus-current-driver comparison is NOT among these. It is
tautological in the registered steady state — after the §6 re-record on the
merged driver the stored rows carry the current driver's own prefix, so a
reload of the stored rows satisfies it — and doubly so for the serial island,
where both sides read the same cached value in the same process. It is demoted
to the §5.2 stamp: reported, never a refusal.

Additionally BLOCKING, all under `byte_identity` unless noted, all evaluated
BEFORE any regeneration is dispatched:

- the manifest's sha256 equals the sha256 named in the signed `§9` addendum
  (an absent or unsigned addendum refuses under `operator_signature`; an
  addendum naming a different sha refuses under `byte_identity`);
- `format`, `format_version`, `canonicalization_id`, `content_fields` and
  `provenance_fields` equal the driver's registered constants;
- `recorded_at_workers == 1`;
- `param_sha`, `corpus_geometry`, `geometry_sha256` and
  `expected_rows_per_corpus` equal this run's;
- `driver_sha256_start == driver_sha256_end`;
- each file's sha256 equals the manifest's, verified BEFORE the file is parsed;
- for each position, `sha256(stored canonical content bytes) ==
  manifest.corpora[i].content_sha256`. This binds the launch-time
  canonicalizer to the recording-time canonicalizer THROUGH THE SIGNED
  MANIFEST, at zero generation cost. Without it, a later edit that dropped a
  field from the projection would change both sides identically and the gate
  would pass on 21 fields while claiming 22. With it, such an edit correctly
  forces a re-record — which is what `canonicalization_id` exists to register;
- every stored corpus's `row_count` equals `expected_rows_per_corpus` and
  equals its fresh counterpart's row count;
- both sides of every comparison are non-empty `bytes` (a shape guard, so a
  future regression that stopped computing content bytes refuses as
  `byte_identity` rather than surfacing as an internal error).

A file-verification, schema, loader or manifest failure is reported with a
detail substring unique to its own mechanism, so that "which check fired" is
readable from the refusal rather than inferred.

## §6 Re-record authorization

Recording the baseline this amendment defines requires ONE run:

`--record-identity-baseline --identity-baseline-dir <dir>` at `W = 1`, on the
merged driver, generating the six probe corpora and persisting their rows under
§3 and §4. Cost: approximately 7.4 hours (six corpora at gmk's measured
`t_corpus = 4,417.5 s`). It skips exactly one precondition — `feasibility_probe`
(`BASELINE_MODE_SKIPS`, `rsi_a9_c4.py:401`), as baseline mode already does — and
exits `4` (`IDENTITY_BASELINE_EXIT`), which is not a study verdict.

The recorder REFUSES to seal if:

- the driver file's sha256, read UNCACHED at start and at end, differs (the
  cached `_driver_sha` cannot detect this; on gmk a `git pull` rewrites the file
  under a running process, which is precisely the 2026-09-05 19:11:57 event);
- any A9 module sha, likewise read UNCACHED at start and end, differs (the
  deployed `_a9_module_shas` is cached by its own contract, so a cached
  end-read could never differ from the start-read and would be a vacuous check);
- the target directory or its staging sibling already exists;
- the `§9` addendum is ALREADY signed — an addendum cannot precede the artifact
  it names;
- the canonical content bytes computed in the generating worker disagree with
  the canonical content bytes recomputed by the parent after reloading the
  persisted file through the strict loader (a refusal, not a bare assertion:
  assertions vanish under `-O` and would be misfiled as an internal error).

The staging area used for the six persisted corpora lives under `out_dir`,
outside `out_dir/corpora`, and is removed in a `finally` — on refusal as well as
on success — so a refused recording never leaves six unsealed corpora sitting in
the working set. Its removal is recorded in the attestation.

On completion the recorder prints the manifest's sha256 on a line of its own.
That value is what the operator copies into `§9`.

## §7 What this amendment cannot do, and how it is signed

**Untouched.** Amendment 1 §2.2 and the Amendment 2 ceiling; the §7.5 parameter
file and `param_sha` (the parameter set gains no key — parallelism and identity
tooling are execution properties, and a pre-amendment and a post-amendment
attempt must still share one `param_sha`); `W` semantics and the worker
declaration; `N_gen`; the 1.10 contingency; the probe plan's six corpora and
their seeds; the seed derivation; every statistic, every verdict predicate, the
exit contract, and every frozen surface. Nothing registered here can influence
WHICH verdict fires — only whether a parallel launch is permitted at all, which
is the same neutrality Amendment 1 §4 claims for the gate it amends.

**Inertness, which is the load-bearing property.** With the `§8` surface
unsigned, every provision above is inert: the driver resolves this document as
absent-or-unsigned, keeps the pre-amendment regime, refuses the new
`--identity-baseline-dir` flag as unlicensed, and its BEHAVIOUR is that of commit
`2690f293e` — the digest baseline, the `ts`-only strip, and the existing
recording mode. Every artifact the pre-amendment regime already defines keeps its
shape: the digest baseline's probe rows omit `content_sha256`/`row_count`
entirely rather than carrying them as nulls.

Stated exactly, because "byte-for-byte" would be an over-claim: the sealed
ATTEMPT MANIFEST does gain three additive keys on every run — `amendment_3`
(null when not in force), `amendment_3_state`, and `identity_gate_regime`
(`"digest"` under the pre-amendment regime). They are kept deliberately rather
than made conditional: an artifact of record should say which regime produced
it, and a reader comparing two attempts must be able to see that the regime
changed between them. They move no registered quantity, gate nothing, and enter
no `param_sha`.

With `§8` signed and `§9` unsigned, recording is licensed and every `W > 1`
launch refuses under `operator_signature`; that intermediate state is
deliberate, not a gap.

**How the two surfaces are read, and why this section cannot sign anything.**
The driver resolves a signature by taking the LAST occurrence of a section
heading and testing whether the signature marker constant — `PREREG_SIGNATURE_MARKER`
(`scripts/rsi_a9_c4.py:306`), the same string as `AMENDMENT_1_SIGNATURE_MARKER`
(`:263`) — appears in the slice that follows it. For this document:

- the sign-off slice begins at the last `§8` heading and is bounded ABOVE by the
  `§9` heading, so a marker that appears in the addendum can never sign the
  amendment;
- the addendum slice begins at the last `§9` heading and is bounded by the next
  top-level heading or end-of-file; `§9` is the LAST heading in this file;
- a document whose `§9` heading precedes its `§8` heading refuses;
- the addendum's manifest sha is read with a whole-file match that requires
  EXACTLY ONE `IDENTITY_BASELINE_MANIFEST_SHA256:` line of 64 lowercase hex.
  Zero matches with the marker present refuses under `operator_signature`
  (present-but-unreadable is never read as unsigned); two or more refuses under
  `operator_signature`, so a re-record that appended a second line cannot be
  silently resolved to the stale first one.

Because the resolver is a substring test over a slice, prose is DANGEROUS after
either heading: a draft that merely discussed the marker there would resolve as
signed, and no test at `W = 1` could see it, since this amendment is inert at
`W = 1` by design. Therefore, by construction of this document: **after the `§8`
heading and after the `§9` heading there is nothing but the fenced status block.
No prose. Every explanation of the signing procedure lives here in §7, and this
section never contains the literal marker string.** As filed, the marker string
appears NOWHERE in this document.

**The signing sequence, and exactly how much of it the driver enforces.**
(i) The operator signs `§8`, recording their own word and its timestamp against
each Q-line; the signature is effected by the operator-authorized merge of the PR
carrying that signed text, the merge-as-signature convention of PR #2085 and
#2114. (ii) The §6 re-record runs on the merged driver and prints the manifest
sha. (iii) The operator signs `§9` naming that sha, in a second PR.

What the driver actually enforces is narrower than "this order and only this
order", and the difference is stated here rather than left to be discovered:

- A `W > 1` launch refuses unless BOTH surfaces are signed and the named sha
  matches the artifact on disk. This is the property that matters: no parallel
  study can run against an unrecorded or mismatched baseline.
- The recorder refuses to seal while `§9` is already signed, so a recording
  cannot be published *after* an addendum that purports to name it.
- **A signed `§9` above an unsigned `§8` REFUSES at resolution**
  (`operator_signature`). That state is unreachable through the registered
  sequence, and resolving it quietly — as an addendum-signed, not-in-force state
  — would have been inert only until §8 was signed, at which point a
  pre-existing addendum would silently become live. The refusal is also what
  proves the §8 slice is bounded: it fires on §8 being unsigned, so had the
  addendum's marker leaked across the §9 heading, resolution would return a
  signed state instead of raising.
- **The addendum is not proof of chronology.** An earlier draft of this section
  claimed that "a sha256 of a manifest cannot be written before the manifest
  exists", and that is false: a 64-hex string can be typed and signed at any
  time. What the launch check proves is *eventual agreement* between the signed
  sha and the bytes on disk — not that the signature came second. The ordering
  above is an operator obligation supported by two code refusals, not a
  cryptographic guarantee.
- **Marker containment is not signature validation.** The resolver tests whether
  the marker string appears in a section's slice. It does not verify that
  `STATUS` reads REGISTERED, that every Q-line has left PENDING, or that
  `signed_by` and `signed_at` are non-empty. A document could therefore resolve
  as signed while still visibly reading DRAFT. That gap is inherited from the
  Amendment 1 mechanism and is not repaired here; it is recorded so that no
  reader mistakes a resolved signature for a validated one. A signed `§8`
  accompanied by no operator word would be the A8 identification failure
  repeated — the operator's word, not the marker, is the signature.

**And what a signature cannot rescue.** The pre-existing digest baseline on gmk
is dead the moment any driver edit merges — including the edit implementing this
amendment. It cannot be reused under any reading of any section here; it can
only be re-recorded. No `W > 1` launch is possible until a real re-record has
completed on the merged driver and its manifest sha has been signed into `§9`.

## §8 Sign-off surface

```
STATUS: DRAFT — unsigned
A9-A3-Q1 (replace the Amendment 1 §2.1 comparison with the stored-row canonical-content comparison over the 22-field CONTENT_FIELDS allowlist; PROVENANCE_FIELDS = instrument_sha, ts): PENDING
A9-A3-Q2 (authorize W=1 re-recording under §6 — one or more candidate recordings to distinct unused custody directories, of which the §9 addendum selects exactly one as the reference; each ~7.4 h, persisting the six probe corpora as rows under §3/§4): PENDING
A9-A3-Q3 (register the §5.2 driver-stamp line as NON-BLOCKING): PENDING
A9-A3-Q4 (register the §2.3 schema rule as FAIL-CLOSED: a row whose key set is not exactly the 24 registered keys refuses before any comparison): PENDING
A9-A3-Q5 (register the §4 custody regime, including the new --identity-baseline-dir operator flag with no default, seal-then-rename publication, and read-only verification before parse): PENDING
A9-A3-Q6 (register the §6 recorder refusals: refuse to seal on a mid-record driver or module sha movement, on an existing target directory OR an existing staging sibling, when the parent's recomputed canonical content differs from the worker's, or when the §9 addendum is already signed): PENDING
A9-A3-Q7 (register the §5.3 anti-vacuity witnesses — the wall-clock witness and the worker-process witness — and their BLOCKING status, with the limits §5.3 states): PENDING
A9-A3-Q8 (register the TWO-SURFACE SIGNATURE PROTOCOL of §7: the three Amendment 3 states; §9 as a second signature surface; the §8/§9 slice, ordering and disjointness rules; exactly-one-manifest-sha parsing; every associated operator_signature refusal; the requirement that Amendment 1 be in force; and the retirement of the --identity-baseline digest-baseline flag while this amendment is in force): PENDING
A9-A3-Q9 (register the launch-time MANIFEST AND FILE VALIDATION surface of §5.3 as BLOCKING — format and format_version, canonicalization_id, content_fields and provenance_fields equal to the driver's registered constants, recorded_at_workers == 1, param_sha, corpus_geometry, geometry_sha256, expected_rows_per_corpus, the corpora-list cardinality, driver_sha256_start == driver_sha256_end, per-file sha256, per-corpus content_sha256, and the non-empty-bytes guard): PENDING
signed_by:
signed_at:
```

## §9 Addendum — identity baseline manifest

```
STATUS: PENDING — the baseline has not been recorded; no manifest sha is named
```
