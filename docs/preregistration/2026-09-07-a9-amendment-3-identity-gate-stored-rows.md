# A9/C4 Amendment 3 — the §2.1 byte-identity gate compares stored rows, not provenance-bearing digests

**Status: DRAFT — unsigned.** Two operator surfaces, in this order and only
this order: the sign-off, then the identity-baseline addendum. **NEITHER
SURFACE IS IN THIS DOCUMENT.** Each is a detached JSON signature sidecar under
`docs/preregistration/signatures/` that names this document's own sha256 (§7).
As filed, NO SIDECAR EXISTS — and that absence, not anything about this text, is
what makes the whole of this amendment INERT: the deployed driver takes the
pre-amendment path and BEHAVES as commit `2690f293e` does, producing the same
artifacts in the same shapes. §7 states the one exception exactly — the sealed
attempt manifest gains three additive keys naming which regime ran, which gate
nothing and enter no `param_sha`.

**Amends:** `2026-09-05-a9-amendment-1-parallel-generation.md` (Amendment 1) —
its §2.1 gate DEFINITION only: what "byte-identical" is measured against, and
how. Amendment 1 §2.2 (the ceiling and its projection) is NOT touched by this
document. Amendment 2 (`2026-09-06-a9-amendment-2-ceiling-vs-measurement-noise.md`,
PR #2133, MERGED and operator-signed 2026-09-08 as `d1cb66662`) governs the
ceiling at 384 h; this document neither depends on it nor conflicts with it, and
their driver changes are disjoint. Every other provision of Amendment 1 and of the operative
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
(the driver file's own sha256 prefix, `rsi_a9_c4.py:2386`, `:2439-2443`) and
`ts` (wall clock, `a7_collector.py:446`). The deployed comparator
`corpus_digest` (`rsi_a9_c4.py:3045-3070`) strips ONLY `ts`. `instrument_sha`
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
(`_MODEL_ID = "a9-c4-null-jitter"`, `rsi_a9_c4.py:621`), a run under a different
model id is a different study, and the frozen collector's own resume check
already treats it as identity (`a7_collector.py:339-351`). It is stamped, but
what it stamps is the study, not the build.

### 2.2 `PROVENANCE_FIELDS` — the excluded two

```
instrument_sha    ts
```

`instrument_sha` is `_driver_sha()[:16]` (`rsi_a9_c4.py:2386`), a 16-hex PREFIX
of the driver file's sha256, stamped from configuration at collection-config
construction and never derived from a draw. `ts` is `datetime.now(UTC)`
(`a7_collector.py:446`). Neither is a function of the generation keys; both
change with facts Amendment 1 §2.1 declares irrelevant to corpus bytes.

Note, and registered as a known limit rather than a hidden one: `instrument_sha`
comes from a process-cached read (`_driver_sha`, `rsi_a9_c4.py:2439-2443`), so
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
(`rsi_a9_c4.py:3192-3257`). The filename stem is `r{index}_cell{cell}` — ONE
definition, index-unique across the six slots; the family is carried in the
manifest's per-corpus record, not in the filename, because the generation
closure is keyed by index and cell and has no family argument. Nothing outside
this table may appear in the directory.

Each `.jsonl` file is the byte-exact `corpus_snapshot.jsonl` that `make_corpus`
writes (`rsi_a9_c4.py:2375`: rows in `_row_sort_key` order, `json.dumps` at its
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
| `addendum_signed_at_recording` | `false` — no addendum sidecar existed when this baseline was recorded; §6 refuses to record otherwise |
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
   slot)` (`rsi_a9_c4.py:2335-2344`) — the single sort key the driver already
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
sha256 against the signed addendum sidecar before parsing. The rows are read ONCE,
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

- the manifest's sha256 equals the sha256 named in the signed addendum SIDECAR
  (an absent addendum sidecar refuses under `operator_signature`, and a present
  but invalid one refuses there too — see §7; an addendum sidecar naming a
  different sha refuses under `byte_identity`);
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
(`BASELINE_MODE_SKIPS`, `rsi_a9_c4.py:590`), as baseline mode already does — and
exits `4` (`IDENTITY_BASELINE_EXIT`), which is not a study verdict.

The recorder REFUSES to seal if:

- the driver file's sha256, read UNCACHED at start and at end, differs (the
  cached `_driver_sha` cannot detect this; on gmk a `git pull` rewrites the file
  under a running process, which is precisely the 2026-09-05 19:11:57 event);
- any A9 module sha, likewise read UNCACHED at start and end, differs (the
  deployed `_a9_module_shas` is cached by its own contract, so a cached
  end-read could never differ from the start-read and would be a vacuous check);
- the target directory or its staging sibling already exists;
- an addendum SIDECAR already exists — an addendum cannot precede the artifact
  it names;
- the canonical content bytes computed in the generating worker disagree with
  the canonical content bytes recomputed by the parent after reloading the
  persisted file through the strict loader (a refusal, not a bare assertion:
  assertions vanish under `-O` and would be misfiled as an internal error).

The staging area used for the six persisted corpora lives under `out_dir`,
outside `out_dir/corpora`, and is removed in a `finally` — on refusal as well as
on success — so a refused recording never leaves six unsealed corpora sitting in
the working set. Its removal is recorded in the attestation.

On completion the recorder prints the manifest's sha256 on a line of its own,
labelled `identity_baseline_manifest_sha256`. That value is what the operator
copies into the addendum sidecar's field of the same name.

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

**Inertness, which is the load-bearing property.** With NO SIGN-OFF SIDECAR on
disk, every provision above is inert: the driver resolves this amendment as
unsigned, keeps the pre-amendment regime, refuses the new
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

With the sign-off sidecar filed and no addendum sidecar, recording is licensed
and every `W > 1` launch refuses under `operator_signature`; that intermediate
state is deliberate, not a gap.

**How the two surfaces are read: DETACHED JSON SIDECARS, never this text.**

The earlier drafts of this section registered a prose convention — a marker
constant inside a section slice — and six review rounds took it apart. F33/F34
found untrue prose. F35/F36 found four successive Markdown-parser holes (an
`rfind` substring search, then a line-anchored regex, then a one-boolean fence
toggle, then a CommonMark-close scanner whose missing end bound ran the sign-off
slice to end-of-file). F37 found the root cause: the test was
`MARKER in text[anchor:stop]`, a substring search over a slice, so an occurrence
ANYWHERE in it signed the document. Every round was one theme — a Markdown
document was being asked to carry an authentication token, and text has too many
places to hide one. And a seventh hole no parser fix could reach: the document's
recorded sha256 was never CHECKED, so an operator could sign the surface and the
document could then be edited — the field allowlist, the compare rule, the
custody regime — without a refusal. A signature that does not bind to what was
signed is not a signature.

So the signature moves OUT of the document entirely, and the registered
mechanism is this:

```
docs/preregistration/signatures/
  2026-09-07-a9-amendment-3-identity-gate-stored-rows.signoff.json     (surface i)
  2026-09-07-a9-amendment-3-identity-gate-stored-rows.addendum.json    (surface ii)
```

Each sidecar is a JSON object whose key set is EXACTLY:

| Key | Value |
|---|---|
| `format` | `"a9-preregistration-signature"` |
| `format_version` | `1` |
| `surface` | `"signoff"` or `"addendum"` |
| `amendment` | the amendment filename being signed |
| `amendment_sha256` | **64 lowercase hex of this document's BYTES** |
| `questions` | every §8 Q-id mapped to `"CONFIRMED"` |
| `operator_word` | the operator's own words, verbatim |
| `signed_by` | the operator |
| `signed_at` | ISO date |

and, on the addendum surface only, `identity_baseline_manifest_sha256` — 64
lowercase hex naming the recorded baseline's `manifest.json`.

The resolver (`resolve_amendment_3` / `_load_signature_sidecar`) applies these
rules, and every one of them is FAIL-CLOSED, refusing under
`operator_signature` and naming what was wrong:

1. **Absent sidecar ⇒ UNSIGNED, inert.** Not an error: that is the
   pre-signature state, and lexical absence is the ONLY quiet outcome.
2. Present but unreadable, not parseable JSON, or not a JSON object ⇒ REFUSE.
   Presence is tested lexically, so a DANGLING SYMLINK at a sidecar path refuses
   rather than reading as absent. **A key repeated at ANY nesting level ⇒ REFUSE**,
   and **the non-JSON literals `NaN`, `Infinity` and `-Infinity` ⇒ REFUSE** even
   though Python's parser accepts them. Both rules defend one property: what a
   person reads in the sidecar is what the driver reads. `json.loads` keeps the
   LAST of a duplicated key, so before this rule a sidecar whose visible text
   said `"operator_word": "TEMPLATE ONLY — NOT A SIGNATURE"` with every question
   `PENDING`, and which repeated those keys further down, resolved IN FORCE —
   verified against this document's own bytes. The realistic path is not an
   attacker but someone completing a template by APPENDING values instead of
   replacing placeholders.
3. The key set must be EXACTLY the registered set — missing keys and extra keys
   both refuse, and the refusal names both lists. Because rule 2 has already
   rejected duplicates, this is a claim about the FILE and not merely about the
   dict a parser happened to build from it.
4. `format`, `format_version` and `surface` must equal the registered constants.
5. `amendment` must name the document being resolved.
6. **`amendment_sha256` must equal sha256 of this document's bytes**, or REFUSE
   naming both shas. This is the binding, and it is what makes
   editing-after-signature impossible: a document edited by one byte after
   signing is UNSIGNED until it is signed again.
7. Every registered question must be present and exactly `"CONFIRMED"`. A
   missing question, an unregistered question, and any other value all refuse —
   `PENDING` is not a signature.
8. `operator_word` and `signed_by` must be non-empty strings. A signature with
   no operator word is the A8 identification failure repeated: the operator's
   word is the signature, the file is only its carrier.
9. **The addendum requires the sign-off**: an addendum sidecar present while the
   sign-off sidecar is absent REFUSES. The registered order is sign-off, then
   the re-record, then the addendum.
10. `identity_baseline_manifest_sha256` must be 64 lowercase hex.
11. The recorder still refuses to seal while an addendum sidecar exists (§6,
    unchanged).

`signed_at` is required to be present by rule 3 and its content is deliberately
NOT validated — it is provenance for a reader, and no format is registered for
it. Stated here rather than left to be discovered.

**This document's own text carries no signature, and cannot be made to carry
one.** No Markdown is parsed anywhere in Amendment 3's trust path: the driver
reads this file only to hash it and to name it. `## §8` and `## §9` are not
located, no slice is taken, no `STATUS:` line is read, and **the retired marker
string (`PREREG_SIGNATURE_MARKER`) appearing anywhere in this .md — in prose, in
a fence, in a quotation, in either section below — now means NOTHING.** The
attack class that consumed four review rounds is gone **from this amendment's
own signature**, rather than answered once more, and this section may therefore
discuss the mechanism in plain prose without endangering anything.

Stated precisely, because "gone" would otherwise be one more over-claim of the
kind this arc has produced repeatedly. The prose mechanism survives in two
places that Amendment 3 does not touch, and both are recorded here as known
limits rather than left for a reader to find:

1. **Amendments 1 and 2**, whose already-given signatures are read by the legacy
   path (next paragraph).
2. **The operative registration's own §9 signature**, checked by
   `_pre_operator_signature` with `text.rfind(PREREG_SIGNATURE_SECTION)` followed
   by a bare `PREREG_SIGNATURE_MARKER in text[anchor:]` — the F35 heading search
   and the F37 containment test, both verbatim. That precondition gates EVERY A9
   run, so it is the highest-stakes signature in the lane, and it is strictly
   more permissive than anything registered here: an unsigned registration whose
   marker is quoted in a later section, or which has no `## §9` heading at all
   but mentions the string mid-line, reads as SIGNED.

Neither is a live exposure today — the registration and both amendments ARE
signed, and the failure direction is "an unsigned document reads signed", not
"a signed one stops working". But the operative registration's check is outside
this amendment's registered scope (it is the registration's signature, not the
§2.1 gate), and widening this amendment to reach it would be exactly the
unlicensed-scope defect that F29 blocked. It is therefore filed as a separate
operator decision, not folded in here.

Amendments 1 and 2 are NOT changed by this. They are already merged and signed
under the prose convention, the hardening layered onto them is strictly
fail-closed, and they still resolve signed — verified by running the resolver
against the real `docs/preregistration/` directory. The driver keeps that path
(`_sole_heading`, `_surface_signed`, `_STATUS_LINE_RE`) for those two documents
alone, labelled as the legacy path. Two mechanisms exist, deliberately, and this
paragraph is the explanation of why.

**The signing sequence, and exactly how much of it the driver enforces.**
(i) The operator writes the sign-off sidecar — the nine Q-lines of §8 answered
`CONFIRMED`, their own word, and this document's sha256 — and the signature is
effected by the operator-authorized merge of the PR carrying it, the
merge-as-signature convention of PR #2085 and #2114. (ii) The §6 re-record runs
on the merged driver and prints the manifest sha. (iii) The operator writes the
addendum sidecar naming that sha, in a second PR.

What the driver actually enforces is narrower than "this order and only this
order", and the difference is stated here rather than left to be discovered:

- A `W > 1` launch refuses unless BOTH sidecars validate and the named sha
  matches the artifact on disk. This is the property that matters: no parallel
  study can run against an unrecorded or mismatched baseline.
- The recorder refuses to seal while an addendum sidecar exists, so a recording
  cannot be published *after* an addendum that purports to name it.
- **An addendum sidecar without a sign-off sidecar REFUSES at resolution**
  (`operator_signature`). That state is unreachable through the registered
  sequence, and resolving it quietly — as an addendum-signed, not-in-force state
  — would have been inert only until the sign-off arrived, at which point a
  pre-existing addendum would silently become live.
- **The addendum is not proof of chronology.** A 64-hex string can be typed and
  signed at any time. What the launch check proves is *eventual agreement*
  between the signed sha and the bytes on disk — not that the signature came
  second. The ordering above is an operator obligation supported by two code
  refusals, not a cryptographic guarantee.
- **What a valid sidecar does and does not assert.** Under the retired prose
  convention, marker containment asserted nothing about the Q-lines, the status,
  or the operator's word; that gap is now CLOSED — rules 6, 7 and 8 make a
  signature mean "these exact bytes, every question confirmed, in this named
  operator's own words". What remains, stated plainly: the front matter is not
  read, so a document whose text still says DRAFT can carry a valid signature.
  That is not a hole in the same sense — the sha binding means the operator
  signed exactly those bytes, DRAFT word included — but a reader should know
  that the status line is prose, not state.

**And what a signature cannot rescue.** The pre-existing digest baseline on gmk
is dead the moment any driver edit merges — including the edit implementing this
amendment. It cannot be reused under any reading of any section here; it can
only be re-recorded. No `W > 1` launch is possible until a real re-record has
completed on the merged driver and its manifest sha has been named in a valid
addendum sidecar.

## §8 Sign-off surface — detached

**The signature for this surface is not here.** It is
`docs/preregistration/signatures/2026-09-07-a9-amendment-3-identity-gate-stored-rows.signoff.json`,
and as filed that file DOES NOT EXIST, which is what makes this amendment inert
(§7). Nothing written into this section — no status, no answer, no marker —
signs anything.

What this section registers is the QUESTIONS, in their registered form. The
sidecar's `questions` map answers them: every Q-id below must appear there
mapped to exactly `"CONFIRMED"`, alongside the operator's own word and this
document's sha256, or the resolver refuses.

```
STATUS: DRAFT — unsigned (prose; the resolver does not read this line)
A9-A3-Q1 (replace the Amendment 1 §2.1 comparison with the stored-row canonical-content comparison over the 22-field CONTENT_FIELDS allowlist; PROVENANCE_FIELDS = instrument_sha, ts): PENDING
A9-A3-Q2 (authorize W=1 re-recording under §6 — one or more candidate recordings to distinct unused custody directories, of which the addendum sidecar selects exactly one as the reference; each ~7.4 h, persisting the six probe corpora as rows under §3/§4): PENDING
A9-A3-Q3 (register the §5.2 driver-stamp line as NON-BLOCKING): PENDING
A9-A3-Q4 (register the §2.3 schema rule as FAIL-CLOSED: a row whose key set is not exactly the 24 registered keys refuses before any comparison): PENDING
A9-A3-Q5 (register the §4 custody regime, including the new --identity-baseline-dir operator flag with no default, seal-then-rename publication, and read-only verification before parse): PENDING
A9-A3-Q6 (register the §6 recorder refusals: refuse to seal on a mid-record driver or module sha movement, on an existing target directory OR an existing staging sibling, when the parent's recomputed canonical content differs from the worker's, or when an addendum sidecar already exists): PENDING
A9-A3-Q7 (register the §5.3 anti-vacuity witnesses — the wall-clock witness and the worker-process witness — and their BLOCKING status, with the limits §5.3 states): PENDING
A9-A3-Q8 (register the DETACHED-SIDECAR SIGNATURE PROTOCOL of §7, which REPLACES the prose-marker convention for this amendment: both operator surfaces are JSON sidecars under docs/preregistration/signatures/ named for this document, so no Markdown is parsed in Amendment 3's trust path and the retired marker string appearing anywhere in this .md means nothing; the registered format constants (a9-preregistration-signature, format_version 1, surface signoff|addendum) and the EXACT key set of each surface, missing and extra keys alike refusing; the BYTE BINDING — amendment_sha256 must equal sha256 of this document's bytes, so a document edited after signing is unsigned until signed again; every registered question present and exactly CONFIRMED, PENDING never a signature; non-empty operator_word and signed_by; absent sidecar = inert and quiet while a PRESENT-but-unreadable or dangling-symlink sidecar REFUSES; addendum-requires-signoff; the addendum's 64-lowercase-hex identity_baseline_manifest_sha256; the three Amendment 3 states; every associated operator_signature refusal; the requirement that Amendment 1 be in force; and the retirement of the --identity-baseline digest-baseline flag while this amendment is in force; the PARSE-BOUNDARY rules of §7 rule 2 — a key repeated at any nesting level refuses, and the non-JSON literals NaN/Infinity/-Infinity refuse — and the requirement that `operator_word` and `signed_by` carry a VISIBLE character rather than merely being non-empty in code points): PENDING
A9-A3-Q9 (register the launch-time MANIFEST AND FILE VALIDATION surface of §5.3 as BLOCKING — format and format_version, canonicalization_id, content_fields and provenance_fields equal to the driver's registered constants, recorded_at_workers == 1, param_sha, corpus_geometry, geometry_sha256, expected_rows_per_corpus, the corpora-list cardinality, driver_sha256_start == driver_sha256_end, per-file sha256, per-corpus content_sha256, and the non-empty-bytes guard): PENDING
signed_by: (recorded in the sidecar, not here)
signed_at: (recorded in the sidecar, not here)
```

## §9 Addendum — identity baseline manifest, detached

**The signature for this surface is not here either.** It is
`docs/preregistration/signatures/2026-09-07-a9-amendment-3-identity-gate-stored-rows.addendum.json`,
carrying the same key set as the sign-off sidecar plus
`identity_baseline_manifest_sha256` — 64 lowercase hex naming the recorded
baseline's `manifest.json`, the value §6's recorder prints on completion. As
filed that file DOES NOT EXIST, and an addendum sidecar present while the
sign-off sidecar is absent REFUSES (§7 rule 9).

```
STATUS: PENDING — the baseline has not been recorded; no manifest sha is named
(prose; the resolver does not read this line)
```
