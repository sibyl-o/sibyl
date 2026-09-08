#!/usr/bin/env python
"""A9 C4 calibration driver — the composition split-half tolerance, re-derived
on a fresh pipeline-null corpus family.

Spec (BINDING): ``docs/preregistration/2026-09-02-a9-composition-tolerance-
calibration.md`` (REGISTERED — operator-signed §9). Every parameter this driver
uses is a literal of that document; there is deliberately **no** seed flag, no
R flag, and no band flag. The one seam that varies scale is
:class:`_TestOverrides`, which the production path constructs with every field
at its §4.1 default — it exists so a test can shrink the study without a
parallel code path, never so an operator can shrink it at run time (§6.1.6:
"never a silent reduction of R₀/R₁/R₁′").

Exit contract (§6.2)::

    0 = VALID
    1 = structural refusal (hash / seam / loader / isolation / feasibility),
        an INTERNAL ERROR sealed as one, or a usage error (a refusal to launch)
    2 = non-adoption verdict (INVALID or VALID_BUT_VACUOUS)
    3 = ``--feasibility-only`` completed; NOT a study verdict, and deliberately
        OUTSIDE the registered 0/1/2 contract so a probe run can never be
        mistaken for VALID by a reader, a log grep, or a systemd unit
    4 = ``--record-identity-baseline`` completed; also NOT a verdict, and given
        its own code rather than a second use of 3 so the two off-contract modes
        stay distinguishable to those same readers

**Amendment 1 (2026-09-05) — parallel generation, and why W changes nothing.**
``--workers W`` distributes corpus generation across ``W`` processes, one corpus
per task. ``W`` is an EXECUTION property, not a statistical parameter: every draw
on the generation path is keyed per corpus, so corpus bytes are invariant to
scheduling — which is why it cannot appear in the §7.5 parameter set, and why a
pre-amendment and a post-amendment attempt share one ``param_sha``. The regime an
attempt ran under is recorded in ``manifest.json`` instead (``workers``,
``workers_declared``, ``workers_available``, ``worker_pids_observed``,
``ceiling_hours``, ``amendment``).

Four things make that claim structural rather than asserted:

* **The amendment gates itself.** With no SIGNED amendment document in
  ``docs/preregistration/`` the driver forces ``W = 1``, keeps the 24 h ceiling
  and the registered 3,202 count, and behaves exactly as it did before — so this
  code is mergeable before the signature without changing one registered
  behaviour. ``--workers 2`` in that state REFUSES rather than silently running
  serially: an operator who declared 16 workers and got 1 would otherwise
  discover it from the wall clock, days later.
* **Two serial islands are preserved verbatim.** The derivation's three nuisance
  cells run sequentially in the parent on the single §4.3 bootstrap stream and
  are never pool tasks at any ``W``; the sacrificial corpus that times the
  §6.1.6 probe is generated serially by the precondition that owns it. The §2.2
  projection therefore carries an UNDIVIDED serial term,
  ``((N_gen − S)/W + S) × 1.10 × t_corpus``.
* **Reassembly is by index, not by arrival.** §3.3's discordant-pair count zips
  the two dose families POSITIONALLY, so records are collected position-keyed and
  asserted back into index order before any paired statistic touches them.
* **Byte-identity is a launch GATE, not a promise.** At ``W > 1`` the driver
  regenerates six pinned probe corpora and refuses unless every digest matches a
  baseline recorded at ``W = 1`` (``--record-identity-baseline``). Three of the
  six — one per analysis family — really do cross the pool, and those are the
  serial-vs-parallel comparison. The other three are the derivation island,
  which runs serially in the baseline AND in the gate, so their digests are a
  serial-vs-serial REPRODUCIBILITY check: they certify that the island the
  amendment forbids parallelizing is deterministic, which is all §2.1 asks of
  it. They are not, and do not claim to be, evidence about parallelism.

**Amendment 3 (2026-09-07) — the §2.1 gate compares STORED ROWS.** The gate
above compares :func:`corpus_digest`, which strips only ``ts`` and therefore
hashes ``instrument_sha`` — a stamp of THIS FILE's own sha256. Any edit to this
script moves every row's stamp and every digest with zero draws moved, so the
gate refused a launch on evidence of a code deploy rather than of a content
change (Attempt 4, all six corpora). Amendment 3 replaces the comparison
subject: a registered 22-field CONTENT allowlist (:data:`CONTENT_FIELDS`,
provenance being exactly ``instrument_sha`` and ``ts``) over rows recorded once
at ``W = 1`` and kept in an operator-named custody directory. The driver
difference becomes a NON-BLOCKING stamp, and two witnesses a reload cannot fake
— wall clock and process — keep the comparison from being vacuous.

It gates itself on TWO surfaces, and — unlike Amendment 1 — NEITHER of them is
inside the document. Amendment 3's signature is a DETACHED JSON SIDECAR under
``docs/preregistration/signatures/`` that names the amendment's own sha256, so
no Markdown is parsed anywhere in its trust path and the signature binds the
exact bytes it signed (:func:`_load_signature_sidecar`). With no sign-off
sidecar nothing changes and ``--identity-baseline-dir`` refuses as unlicensed;
with the sign-off sidecar present and no addendum sidecar, recording is
licensed and every ``W > 1`` launch refuses; only an addendum sidecar naming
the recorded manifest's sha256 admits a parallel launch. That ordering is an
operator obligation supported by two refusals — recording while an addendum
sidecar exists, and an addendum sidecar without a sign-off sidecar — not a
cryptographic proof: a 64-hex string can be typed before the artifact it names
exists. What the launch check establishes is agreement between the signed sha
and the bytes on disk.

Three things about the exit contract are easy to get wrong, so they are stated:

* **A usage error exits 1, not 2.** ``argparse`` exits 2 by getopt convention,
  which is A9's *non-adoption verdict* code — a mistyped flag would otherwise be
  recorded as a scientific INVALID. :class:`_RefuseToLaunchParser` overrides
  ``error()`` to exit 1: a usage error is a refusal to LAUNCH, not a verdict.
* **An unexpected exception is sealed, not leaked.** Anything ``run()`` does not
  expect is re-wrapped as a ``STRUCTURAL_REFUSAL`` with precondition
  ``internal_error`` and flows through the ordinary sealed-refusal path, so it
  leaves a ``verdict.json`` and an attempt record instead of a bare traceback
  that merely happens to exit 1.
* **Path-isolation refusals write NOTHING — no ``verdict.json``, no attempt
  record, not even the out-dir.** :func:`validate_paths` is the one refusal with
  no artifact trail, and that is the point: it fires when ``--out-dir`` or
  ``--geometry`` resolves into §4.4's sealed run-4 corpus, and *writing* is the
  thing being refused. Sealing an outcome would have to create the very
  directory tree the refusal exists to protect. This holds for the
  ``--geometry``-only offender too — a geometry path inside the sealed root
  refuses with an untouched out-dir, even though that out-dir was legitimate —
  because the check is a pure path computation made before any ``mkdir``, and
  half-honouring it would mean deciding which of two isolation breaches
  deserves a directory. The evidence for this refusal is stderr and exit 1.

**No partial-corpus resume.** An interrupted corpus is discarded and
regenerated whole on the next attempt — the §4.3 seed protocol makes the
regenerated corpus identical, so resuming a half-written ledger buys nothing
and would expose the run to the frozen collector's resume path (whose fed-
history re-verification is designed for a *live* lineage, not a throwaway
calibration corpus).

Preconditions run in ONE fixed order (:data:`PRECONDITION_ORDER`) and NOTHING
is generated before all the non-generating ones have passed. That order is not
§6.1's list order: §6.1 numbers the seam round-trip (which generates the
sacrificial corpus) *before* sealed-corpus isolation and the feasibility probe,
while its own preamble requires every precondition to be "verified before any
generation". The two cannot both hold, so the non-generating checks are hoisted
ahead of the generating one — the only reading consistent with the preamble and
with §4.4's "pre-flight assertion". A seventh precondition,
``parameter_identity``, runs FIRST: §7.5 registers that "re-runs after a
STRUCTURAL_REFUSAL must be parameter-identical" and that identity must be
"checkable from the artifacts rather than asserted", so this driver CHECKS it
against the attempt lineage in ``manifest.json`` instead of merely recording it
— and seals the parameter set itself to ``c4_parameters.json`` on every
attempt, since a sha whose bytes exist nowhere is not checkable from the
artifacts.

Ahead of even that sits :func:`validate_paths`, which is a config check rather
than a precondition: the preconditions can only run once ``out_dir`` exists (a
refusal outcome has to be able to persist), so the one thing that must be
settled BEFORE any ``mkdir`` is whether ``out_dir`` — or the geometry argument
— resolves into §4.4's sealed corpus.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib
import importlib.util
import json
import math
import multiprocessing
import os
import random
import re
import shutil
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Executor, Future, ProcessPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

from sibyl.monitoring.exit_contract import lint_launch_text, render_launch_block
from sibyl.research.rsi_experiment.a7_collector import (
    A7_STREAMS,
    A7CollectionConfig,
    A7CorpusLedger,
    collect_a7_round,
)
from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
from sibyl.research.rsi_experiment.a7_corpus import A7_COMPOSITION_CLASSES, A7Corpus, _cls
from sibyl.research.rsi_experiment.a7_sufficiency import check_a7_composition
from sibyl.research.rsi_experiment.a9_artifacts import (
    build_manifest,
    parameter_set_sha,
    write_sealed,
)
from sibyl.research.rsi_experiment.a9_seam import (
    _MAX_DRIFT_REDRAWS,
    DriftSpec,
    NuisanceRates,
    make_c4_generator_factory,
)
from sibyl.research.rsi_experiment.a9_stats import (
    _dedust,
    breaching_keys,
    composite_fired,
    cross_stream_class_corr,
    d_values,
    derive_tau,
    monotone_null_fired,
    parity_rates,
    permutation_null_q90,
    q90,
    stratified_cluster_bootstrap,
    verdict,
)
from sibyl.research.rsi_experiment.canary import InstrumentRefusal
from sibyl.research.rsi_experiment.state import SlotStatus
from sibyl.research.rsi_experiment.worlds import incumbent_generated

# ============================================================================
# §4.1 / §4.3 gated literals — none of these may drift without a signed
# amendment (§7.5). They are written ONCE here and read everywhere else.
# ============================================================================

#: §4.3, pinned. Deliberately != the A7 lineage seed 20260828.
A9_MASTER_SEED = 20260902

#: §2.4 centre rates: the pilot's measured marginals (n = 11,520), with
#: p_invalid the POST-parser-fix residual (#2027).
NUISANCE_CENTRES = NuisanceRates(
    p_abstain=0.00234, p_error=0.00208, p_dup=0.00538, p_invalid=0.00946
)
#: §2.4 grid; §3.1 step 5 aggregates by MAX over these cells.
NUISANCE_CELLS: tuple[float, float, float] = (0.5, 1.0, 2.0)

B_RESAMPLES = 10000  # §3.1 (MC SE <= 5e-4 at the 3-dp pin)
R0 = 1000  # §3.3 H0 operating-characteristic family
R1 = 1000  # §3.5 H1 detection-power family
R1_PRIME = 200  # §3.6 H1' blindness family (report-only)
TAU_HAT_CORPORA = 100  # §6.3 tau-hat spread diagnostic

TAU_MAX = 0.100  # §3.2 materiality ceiling
VALIDITY_BAND = (0.030, 0.130)  # §3.4
FF_GATE_INTERVAL = (0.05, 0.15)  # §3.3
POW_FLOOR = 0.80  # §3.5
DELTA_DETECT = 0.100  # §3.5
DRIFT_STREAM = "a_null"  # §3.5: the a_null stream carries the injected drift

#: §2.6 flip epsilon, in PERCENTAGE POINTS (1e-8 in rate units).
EPS_PP = 1e-6
#: Ruling 9: relative tolerance on d when forming the argmax set. Two d values
#: within this tolerance of the max ARE the max — a float tie is not a
#: strict-ordering fact. Rate values are ratios over a corpus arm's slot count,
#: so genuinely distinct d's differ by >= 1/n (>> this tolerance): the window
#: can only ever admit representation dust.
ARGMAX_RTOL = 1e-9

#: §4.3 index allocation. r = 1001 is the sacrificial seam corpus and is
#: excluded from EVERY analysis family (asserted, not assumed).
DERIVATION_INDEX = 0
SACRIFICIAL_INDEX = 1001
H0_START = 1
H1_START = 2001
H1_PRIME_START = 3001

#: §6.1.6 / A9-Q3, unanimous panel: CPU-only, 24 h.
#:
#: This stays the value the §7.5 parameter set records even when Amendment 1 is
#: in force. That amendment's §3 requires a pre-amendment and a post-amendment
#: attempt to share ONE ``param_sha`` ("the parameter set gains no key"), so the
#: raised ceiling is a per-attempt REGIME recorded in ``manifest.json``, never a
#: parameter-set edit — an edit here would make every prior attempt in a lineage
#: parameter-nonidentical and refuse the very re-run the amendment authorizes.
FEASIBILITY_CEILING_HOURS = 24.0

#: §6.1.6's registered worst case at the registered scale — the value
#: :func:`worst_case_corpus_count` computes from ``_TestOverrides()``. SUPERSEDED
#: by Amendment 1 §2.3's 3,204 (``len(NUISANCE_CELLS) + 1 + 2R₀ + R₁ + R₁′``,
#: which prices the derivation at the three cells §3.1 step 5 really doses)
#: WHENEVER that amendment is in force; it remains the gate for any attempt run
#: without it. Both numbers ride every feasibility record.
REGISTERED_WORST_CASE_CORPORA = 3202

# ---------------------------------------------------------------------------
# Amendment 1 (2026-09-05) — parallel corpus generation + a measured budget
# ---------------------------------------------------------------------------

#: Where the amendment document lives, and the two names it may carry: the
#: signed filename, and the pre-merge ``DRAFT-`` one. Both are accepted because
#: the merge that EFFECTS the signature may or may not drop the prefix, and a
#: driver that only knew one name would silently keep applying the pre-amendment
#: regime after the operator had signed.
AMENDMENT_1_DIR_REL = "docs/preregistration"
AMENDMENT_1_NAMES: tuple[str, ...] = (
    "2026-09-05-a9-amendment-1-parallel-generation.md",
    "DRAFT-2026-09-05-a9-amendment-1-parallel-generation.md",
)
#: The same marker and the same ANCHORING discipline as the registration's §9
#: (see :data:`PREREG_SIGNATURE_MARKER`): the marker must appear after the LAST
#: occurrence of the amendment's own sign-off heading, so an unsigned draft that
#: merely quotes or discusses the marker cannot satisfy it, and neither can the
#: front-matter status line of a document still marked DRAFT.
AMENDMENT_1_SIGNATURE_MARKER = "REGISTERED — operator-signed"
AMENDMENT_1_SIGNATURE_SECTION = "## §5"

#: Amendment 1 §2.2: the ceiling, 336 h (14 days) wall clock.
AMENDMENT_1_CEILING_HOURS = 336.0
#: Amendment 1 §2.2: the registered contingency multiplier. A flat 1.10 on the
#: WHOLE projection over-counts (H₁'s eligible-forcing redraws carry ≲10% on the
#: ~31% of the budget that drifts) — deliberately the conservative direction.
AMENDMENT_1_CONTINGENCY = 1.10
#: Amendment 1 §2.1/§2.2 (F24): the derivation's three nuisance cells are ONE
#: indivisible serial island on the single registered bootstrap stream, so the
#: projection cannot divide them by ``W``: ``wall = ((N_gen − S)/W + S) × 1.10 ×
#: t_corpus``. S is a COUNT OF CORPORA, not of tasks — DERIVED from the
#: registered grid rather than re-typed as a literal 3.
AMENDMENT_1_SERIAL_ISLAND_CORPORA = len(NUISANCE_CELLS)

# ---------------------------------------------------------------------------
# Amendment 3 (2026-09-07) — the §2.1 byte-identity gate compares STORED ROWS
# ---------------------------------------------------------------------------
#
# Amendment 1 §2.1's gate compares :func:`corpus_digest`, which hashes every
# row key except ``ts`` — ``instrument_sha`` included. That field is a stamp of
# this driver file's own sha256 (``_driver_sha()[:16]``, see
# :func:`make_corpus`), so ANY edit to this script moves every row's provenance
# stamp and therefore every digest, with zero draws moved. The gate then
# refuses a launch on evidence of a code deploy rather than on evidence of a
# content change. Amendment 3 replaces the comparison SUBJECT: a registered
# 22-field content allowlist over rows recorded once at W = 1 and kept on disk.
#
# Everything below is INERT until a sign-off SIDECAR exists beside the
# amendment. With no sidecar :func:`resolve_amendment_3` reports "not in
# force", ``--identity-baseline-dir`` refuses, and the digest path of commit
# 2690f293e is what RUNS. Not "byte for byte": the sealed attempt manifest
# still gains three additive keys naming which regime ran (§7). F34 blocked
# that exact over-claim in the document; it must not survive in the code the
# document describes.

#: The two filenames the amendment may carry, signed name FIRST so it wins over
#: a stale draft (the :data:`AMENDMENT_1_NAMES` discipline).
AMENDMENT_3_NAMES: tuple[str, ...] = (
    "2026-09-07-a9-amendment-3-identity-gate-stored-rows.md",
    "DRAFT-2026-09-07-a9-amendment-3-identity-gate-stored-rows.md",
)

# --- Amendment 3's signature: a DETACHED sidecar, never the document ---------
#
# Six review rounds under the prose convention found four successive
# Markdown-parser holes (rfind, a line-anchored regex, a one-boolean fence
# toggle, a CommonMark-close scanner whose missing end bound ran the §8 slice to
# EOF) and then the root cause: ``MARKER in text[anchor:stop]`` is a substring
# search over a slice, so an occurrence ANYWHERE in it signed the document. Every
# round was one theme — a Markdown document was being asked to carry an
# authentication token, and text has too many places to hide one.
#
# And a seventh hole that no parser fix could have reached: under the prose
# convention ``_AmendmentState.sha256`` was RECORDED and never CHECKED, so an
# operator could sign §8 and the document could then be edited — the field
# allowlist, the compare rule, the custody regime — and the driver would record a
# different sha without refusing. A signature that does not bind to what was
# signed is not a signature.
#
# So Amendment 3 parses no Markdown at all. Its signature is a JSON object in a
# sidecar file beside the document, and the sidecar names the amendment's own
# sha256. The marker string appearing anywhere in the .md now means NOTHING.

#: Sidecars live in this subdirectory of :data:`AMENDMENT_1_DIR_REL`, so a
#: signature is never mistaken for a registration document.
AMENDMENT_3_SIGNATURE_DIR = "signatures"
#: Surface (i): the sign-off. Surface (ii): the addendum naming the recorded
#: baseline's manifest sha256. The filename is the amendment's own name with
#: ``.md`` replaced, so a sidecar can never be adopted by a document it was not
#: written for — and its ``amendment`` field must AGREE with that name anyway.
SIGNOFF_SURFACE = "signoff"
ADDENDUM_SURFACE = "addendum"
SIGNATURE_SIDECAR_SUFFIXES: dict[str, str] = {
    SIGNOFF_SURFACE: ".signoff.json",
    ADDENDUM_SURFACE: ".addendum.json",
}
SIGNATURE_SIDECAR_FORMAT = "a9-preregistration-signature"
SIGNATURE_SIDECAR_FORMAT_VERSION = 1
#: The addendum's payload key — and the label the recorder prints for the
#: operator to copy into it.
SIGNATURE_MANIFEST_SHA_KEY = "identity_baseline_manifest_sha256"
#: The ONLY answer that signs a question. ``PENDING`` is not a signature.
SIGNATURE_CONFIRMED = "CONFIRMED"
#: The nine registered §8 Q-lines. Every one must be present and CONFIRMED; a
#: question that is missing, and a question that is not registered, both refuse.
AMENDMENT_3_QUESTIONS: tuple[str, ...] = (
    "A9-A3-Q1",
    "A9-A3-Q2",
    "A9-A3-Q3",
    "A9-A3-Q4",
    "A9-A3-Q5",
    "A9-A3-Q6",
    "A9-A3-Q7",
    "A9-A3-Q8",
    "A9-A3-Q9",
)
#: EXACT key sets. Missing refuses (an unanswered surface is not a signature)
#: and EXTRA refuses (an unregistered key is content nobody registered, and a
#: reader who trusted it would be trusting an unreviewed field).
SIGNOFF_SIDECAR_KEYS: frozenset[str] = frozenset(
    {
        "format",
        "format_version",
        "surface",
        "amendment",
        "amendment_sha256",
        "questions",
        "operator_word",
        "signed_by",
        "signed_at",
    }
)
ADDENDUM_SIDECAR_KEYS: frozenset[str] = SIGNOFF_SIDECAR_KEYS | {SIGNATURE_MANIFEST_SHA_KEY}
#: The one lookup :func:`_load_signature_sidecar` reads, so the two surfaces
#: cannot drift into two validators.
SIGNATURE_SIDECAR_KEYS: dict[str, frozenset[str]] = {
    SIGNOFF_SURFACE: SIGNOFF_SIDECAR_KEYS,
    ADDENDUM_SURFACE: ADDENDUM_SIDECAR_KEYS,
}
#: Matched with ``fullmatch``, so the anchoring lives at the call site and
#: cannot be lost to a stray ``search``.
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")

#: Amendment 3 §2.1 — the registered CONTENT allowlist, in the frozen
#: collector's own row-construction order (``a7_collector.py``'s ``row = {...}``
#: literal). ``model_id`` is content deliberately: it is a registered constant
#: (:data:`_MODEL_ID`), and a run under a different model id is a different
#: study, which is how the frozen collector's own resume check treats it.
CONTENT_FIELDS: tuple[str, ...] = (
    "schema_version",
    "stream",
    "round",
    "pair",
    "arm",
    "collection_index",
    "block",
    "slot",
    "status",
    "params",
    "invalid_text",
    "fingerprint",
    "score_s_bits",
    "leg_d_bits",
    "distance_nats",
    "fed_token",
    "world_block_id",
    "donor_index",
    "cell_permutation",
    "fed_history_hash",
    "payload_hash",
    "model_id",
)
#: Amendment 3 §2.2 — stamped from config or the clock, never a draw.
PROVENANCE_FIELDS: tuple[str, ...] = ("instrument_sha", "ts")
#: Amendment 3 §2.3's FAIL-CLOSED schema rule: a row whose key set is not
#: EXACTLY this union refuses before any comparison. There is no denylist — a
#: key added to the frozen collector is a refusal, never a silent inclusion.
_ROW_KEY_SET = frozenset(CONTENT_FIELDS) | frozenset(PROVENANCE_FIELDS)

IDENTITY_BASELINE_FORMAT = "a9-a3-identity-baseline"
IDENTITY_BASELINE_FORMAT_VERSION = 1
#: The canonicalization the manifest names. Changing the projection or the
#: serializer means changing this id, which forces a re-record — which is the
#: point of registering it.
CANONICALIZATION_ID = "a9-a3-content-v1"
#: The manifest INSIDE the baseline directory. Distinct from
#: :data:`MANIFEST_FILE_NAME`, which is the attempt lineage in ``out_dir``.
IDENTITY_BASELINE_MANIFEST_NAME = "manifest.json"
IDENTITY_BASELINE_STAGING_SUFFIX = ".staging"
#: Where the recorder generates before it publishes. Deliberately NOT under
#: ``out_dir/corpora``, so :func:`persisted_corpora_shas` can never seal probe
#: output as derivation evidence.
IDENTITY_PROBE_STAGE_DIR = "identity_probe_stage"
#: Where the launch gate parses from: a run-local copy of the custody bytes,
#: made only after each file's sha256 has been verified, removed in a finally.
IDENTITY_VERIFIED_DIR = ".identity_baseline_verified"

#: §4.4 — never an input, never re-read, never pooled.
SEALED_CORPUS_REL = "data/research/rsi_run4_a7"

#: §7.5's parameter FILE of record. §7.5 requires that "the file's path and
#: its sha256 are recorded in manifest.json for every attempt, so parameter
#: identity across attempts is checkable from the artifacts rather than
#: asserted" — a sha alone is not checkable; the bytes it hashes must exist.
PARAMETER_FILE_NAME = "c4_parameters.json"

#: The §7.5 attempt-lineage FILE of record. Named so ``preserve_manifest``
#: (Ruling 19) can compare a refusal's ``preserved_path`` against THIS path
#: explicitly rather than merely asking "was anything preserved" — a future
#: refusal that preserves some OTHER file must still append its own attempt
#: record here.
MANIFEST_FILE_NAME = "manifest.json"

#: The ONE modeled ERROR class (§2.4's ``p_error`` injection vehicle). The
#: frozen collector renders an uncaught slot exception as
#: ``"error: {type(exc).__name__}: {exc}"`` into the row's ``invalid_text``
#: (a7_collector.py's ``except Exception`` arm), so an ERROR row whose text
#: does not name this class is a PIPELINE DEFECT wearing a data row's
#: clothing. §7.5's boundary: that is a structural refusal, never a datum.
MODELED_ERROR_SIGNATURE = "A9InjectedError"

PREREG_REL = "docs/preregistration/2026-09-02-a9-composition-tolerance-calibration.md"
#: The §9 sign-off surface. §6.1.1's "operator signature recorded in §9" is
#: satisfied by the merged document itself (merge-as-signature, PR #2085).
PREREG_SIGNATURE_MARKER = "REGISTERED — operator-signed"
#: §6.1.1 says the signature is recorded **in §9**, so the marker is ANCHORED to
#: that section: it must appear after the LAST occurrence of this heading. A
#: bare containment test matches the document's own front-matter status line —
#: and would equally match the marker quoted inside a narrative paragraph, a
#: diff block, or a §7.5 discussion of what the marker means, so an UNSIGNED
#: draft that merely *discusses* being signed would satisfy it.
PREREG_SIGNATURE_SECTION = "## §9"

#: §6.1.2 names these eleven frozen surfaces explicitly. The tripwire re-hashes
#: the WHOLE merged A7 table (27 surfaces) and additionally asserts that all
#: eleven are present in it, so a table that silently dropped one cannot pass.
REQUIRED_FROZEN_SURFACES: tuple[str, ...] = (
    "src/sibyl/research/rsi_experiment/a7_sufficiency.py",
    "src/sibyl/research/rsi_experiment/a7_corpus.py",
    "src/sibyl/research/rsi_experiment/a7_constants.py",
    "src/sibyl/research/rsi_experiment/a7_collector.py",
    "src/sibyl/research/rsi_experiment/a7_channel.py",
    "src/sibyl/research/rsi_experiment/generators.py",
    "src/sibyl/research/rsi_experiment/gate.py",
    "src/sibyl/research/rsi_experiment/worlds.py",
    "src/sibyl/research/rsi_experiment/state.py",
    "src/sibyl/research/rsi_experiment/corpus_sufficiency.py",
    "scripts/rsi_build_geometry.py",
)

#: The frozen modules A9 actually IMPORTS and executes, as dotted names.
#:
#: The freeze tripwire hashes files under ``repo_root()`` — but what a run
#: EXECUTES is whatever ``import`` resolved to, and a shadowing ``PYTHONPATH``
#: entry, an editable install pointing elsewhere, or a stale ``sibyl`` in
#: site-packages makes those two different sets of bytes. Hashing the tree then
#: certifies files the process never ran. So every module here is additionally
#: resolved through its own ``__file__`` and re-hashed AT THAT PATH, which must
#: sit under the same resolved repo root.
#:
#: ``canary`` is on the list even though §6.1.2 does not name it: A9 imports
#: ``InstrumentRefusal`` from it, and ``make_corpus``'s refusal/data boundary is
#: an ``isinstance`` test against that class — a shadowed ``canary`` would
#: silently reclassify instrument refusals as ERROR data rows.
IMPORTED_FROZEN_MODULES: tuple[str, ...] = (
    "sibyl.research.rsi_experiment.a7_collector",
    "sibyl.research.rsi_experiment.a7_corpus",
    "sibyl.research.rsi_experiment.a7_sufficiency",
    "sibyl.research.rsi_experiment.a7_constants",
    "sibyl.research.rsi_experiment.a7_channel",
    "sibyl.research.rsi_experiment.generators",
    "sibyl.research.rsi_experiment.gate",
    "sibyl.research.rsi_experiment.worlds",
    "sibyl.research.rsi_experiment.state",
    "sibyl.research.rsi_experiment.corpus_sufficiency",
    "sibyl.research.rsi_experiment.canary",
)

#: A9's OWN computing modules — not covered by the §6.1.2 freeze tripwire
#: (that catalog is the A7 lineage's, per :data:`REQUIRED_FROZEN_SURFACES`)
#: but responsible for every C4 number this driver produces: the seam
#: generator, the derivation/verdict statistics, and the artifact sealer.
#: Only the driver script's own sha rode the manifest before; these carried
#: none. Hashed the same imported-bytes way as :func:`_assert_imported_bytes`
#: — through each module's own resolved ``__file__``, never a guessed path —
#: and recorded in :func:`_common_metadata` as ``a9_module_shas``.
A9_COMPUTING_MODULES: tuple[str, ...] = (
    "sibyl.research.rsi_experiment.a9_seam",
    "sibyl.research.rsi_experiment.a9_stats",
    "sibyl.research.rsi_experiment.a9_artifacts",
)

#: The freeze CATALOG's own owner. Every ``want`` the tripwire compares against
#: is read out of this file's ``FROZEN_HASHES``/``INSTRUMENT_HASHES`` tables, so
#: an edited catalog can declare any tree to be the frozen one and the tripwire
#: passes by construction. It is not itself a member of those tables, so it has
#: to be pinned here, against the A7 freeze record's registered value
#: (``docs/preregistration/DRAFT-2026-08-21-instrument-lane-amendment-a7.md``;
#: the same digest the prereg cites by its ``de1e0718…`` prefix in §2.5/§6.1.2).
A7_CATALOG_REL = "scripts/rsi_a7_collect.py"
A7_CATALOG_SHA256 = "de1e07189e3a0ab5734f4bf9f291b0596575427a69ba74ed320f6af32abb03df"

#: §6.1, hoisted so nothing generates before the non-generating checks pass.
#: Preconditions ``--record-identity-baseline`` does NOT run, and why.
#:
#: The deadlock this closes (panel F25, three legs convergent): baseline mode is
#: forced to W=1; the §6.1.6 projection at W=1 and registered scale is ~4,300 h
#: on gmk's measured corpus and therefore ALWAYS refuses; and W>1 cannot launch
#: without a baseline. The one mode that must precede every parallel launch
#: could never complete. My own tests hid it by running at miniature scale,
#: where the projection clears.
#:
#: Skipping the probe is the correct resolution rather than a workaround: the
#: ceiling gates STUDIES. Baseline mode collects no analysis family, produces no
#: verdict, exits off-contract, and generates exactly
#: :func:`identity_probe_corpus_count` corpora — a fixed, bounded, disclosed
#: cost that needs no projection to bound it. Every other precondition still
#: runs, the sacrificial seam round-trip included, so a baseline is only ever
#: recorded on a verified instrument.
BASELINE_MODE_SKIPS: tuple[str, ...] = ("feasibility_probe",)

PRECONDITION_ORDER: tuple[str, ...] = (
    "parameter_identity",
    "operator_signature",
    "freeze_tripwire",
    "geometry_sha",
    "sealed_corpus_isolation",
    "seam_round_trip_sacrificial",
    "feasibility_probe",
)

#: §6.3 artifacts of record (manifest last — it seals the others).
ARTIFACT_NAMES: tuple[str, ...] = (
    PARAMETER_FILE_NAME,
    "c4_derivation.json",
    "c4_operating_characteristics.json",
    "c4_power.json",
    "c4_seam_verification.json",
    "c4_diagnostics.json",
    "verdict.json",
    MANIFEST_FILE_NAME,
)

_EXIT_CODES = {
    "VALID": 0,
    "STRUCTURAL_REFUSAL": 1,
    "INVALID": 2,
    "VALID_BUT_VACUOUS": 2,
}

_MODEL_ID = "a9-c4-null-jitter"

#: ``--feasibility-only``'s exit status. Deliberately OUTSIDE the registered
#: §6.2 contract (0 VALID / 1 refusal / 2 non-adoption): the probe produces no
#: verdict at all, so it must not borrow any verdict's code. It previously
#: exited 0 — VALID's code — which made a probe run and an adoption
#: indistinguishable to every consumer that reads only the status: a log grep, a
#: shell ``&&``, a systemd unit's ``Result``. 3 is unassigned by A9 and is not
#: the getopt usage-error code either (that is 2, which is why usage errors are
#: remapped to 1 — see :class:`_RefuseToLaunchParser`).
FEASIBILITY_ONLY_EXIT = 3

#: The manifest records ``mode="feasibility_only"``, but stdout is what a human
#: and a log grep read, so the mode — and its off-contract exit code — are
#: announced there too.
FEASIBILITY_ONLY_BANNER = (
    f"FEASIBILITY-ONLY MODE — exit {FEASIBILITY_ONLY_EXIT} is NOT a study verdict "
    "(outside the §6.2 0/1/2 contract)"
)

#: ``--record-identity-baseline``'s exit status, off-contract for the same
#: reason :data:`FEASIBILITY_ONLY_EXIT` is: the mode produces no verdict, so it
#: must not borrow one's code — and it must be distinguishable from the probe,
#: which is why it is 4 rather than a second use of 3.
IDENTITY_BASELINE_EXIT = 4

IDENTITY_BASELINE_BANNER = (
    f"IDENTITY-BASELINE MODE — exit {IDENTITY_BASELINE_EXIT} is NOT a study verdict "
    "(outside the §6.2 0/1/2 contract); this run records the W=1 digests the "
    "Amendment 1 §2.1 byte-identity gate compares a W>1 run against"
)

#: The W=1 digest file the Amendment 1 §2.1 byte-identity gate reads. Written by
#: ``--record-identity-baseline``, consumed by every W>1 attempt.
IDENTITY_BASELINE_FILE_NAME = "c4_identity_baseline.json"

#: 95% two-sided normal quantile, for the report-only Wilson intervals.
_Z95 = 1.959963984540054


class StructuralRefusal(Exception):
    """§7.5: not a scientific outcome and not a tuning channel. Carries the
    precondition (or family step) that refused, so ``verdict.json`` can name
    the deciding quantity.

    ``preserved_path`` names a file this refusal is EVIDENCE ABOUT, which the
    outcome writer must therefore leave untouched (Ruling 19). Only the
    unreadable-manifest refusal sets it today: that refusal's whole subject is
    the bytes at ``manifest.json``, and the ordinary outcome path would
    overwrite them with a fresh single-attempt lineage — destroying the very
    artifact the operator has to inspect to resolve the refusal.
    """

    def __init__(
        self, message: str, *, precondition: str = "unknown", preserved_path: str | None = None
    ) -> None:
        super().__init__(message)
        self.precondition = precondition
        self.preserved_path = preserved_path


# ============================================================================
# Amendment 1 state
# ============================================================================


@dataclass(frozen=True)
class _AmendmentState:
    """What the driver found when it looked for the Amendment 1 document.

    Three states, and the difference between them is the whole point:

    * **absent** — no candidate filename exists under ``docs/preregistration/``.
      The pre-amendment regime applies verbatim (24 h / 3,202 / W = 1).
    * **present but unsigned** — the DRAFT is in the tree (it is, from the
      moment its PR merges as a draft sign-off surface) but its §5 carries no
      operator signature. Still the pre-amendment regime: a document is not a
      registration until it is signed, and the driver must be mergeable BEFORE
      the signature without changing registered behaviour.
    * **signed** — the marker appears after the last §5 heading. Only then do
      336 h, the 3,204 count, the 1.10 contingency, the serial-island projection
      and ``W > 1`` apply.

    ``name`` is the FILENAME rather than the full path so the manifest's
    ``amendment`` field is stable across checkouts; ``path`` and ``sha256`` are
    the provenance a reader needs to check which bytes were consulted.

    Amendment 3 reuses this container for its document half, but ``signed``
    there means something stronger and is decided elsewhere: by
    :func:`_load_signature_sidecar`, from a detached JSON sidecar that must name
    ``sha256`` itself. For Amendments 1 and 2 the field is recorded and never
    checked, which is exactly the weakness the sidecar scheme closes.
    """

    name: str | None = None
    path: str | None = None
    signed: bool = False
    sha256: str | None = None
    #: Deliberately NOT "not found": this default is what a refusal raised
    #: BEFORE resolution (``parameter_identity`` fires first) seals into the
    #: manifest, and an artifact of record must not claim the driver looked
    #: for a document and failed to find one when it never looked at all.
    detail: str = "amendment not resolved (a refusal preceded resolution)"

    @property
    def in_force(self) -> bool:
        return self.signed

    def record(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "signed": self.signed,
            "sha256": self.sha256,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class _Amendment3State:
    """Amendment 3's TWO signature surfaces, resolved together.

    Both are DETACHED JSON SIDECARS (:func:`_load_signature_sidecar`). Nothing
    in the amendment's own Markdown is read to decide any of this, and nothing
    written into that Markdown can change it.

    The amendment is a three-step protocol and each step has its own state:

    * **no sign-off sidecar** (``doc.in_force`` False) — the whole amendment is
      inert. The Amendment 1 digest gate is the §2.1 comparison, exactly as
      shipped, and ``--identity-baseline-dir`` refuses as unlicensed.
    * **sign-off sidecar, no addendum sidecar** — recording is licensed and a
      ``W > 1`` launch REFUSES. This is the deliberate middle state: the
      stored-row baseline cannot exist before the driver that records it is
      merged, so there is a window in which the code is in force and no artifact
      answers to it.
    * **both sidecars** — the addendum names a manifest sha256 and launches are
      gated on the stored rows behind it. The naming is NOT proof of order (a
      64-hex string can be typed at any time); what is enforced is that the sha
      matches the artifact on disk, that recording refuses while an addendum
      sidecar exists, and that an addendum sidecar without a sign-off sidecar
      refuses.

    A sidecar that is PRESENT but invalid never lands in any of the three: it
    raises. Only lexical absence is quiet.

    ``addendum_detail`` follows :class:`_AmendmentState`'s discipline: its
    default says the addendum was never RESOLVED, not that it was searched for
    and found absent.
    """

    doc: _AmendmentState = field(default_factory=_AmendmentState)
    addendum_signed: bool = False
    addendum_manifest_sha256: str | None = None
    addendum_detail: str = "addendum not resolved (a refusal preceded resolution)"

    @property
    def in_force(self) -> bool:
        """The AMENDMENT's own force. The addendum gates launches, not force:
        with the sign-off sidecar present the recorder is licensed and the
        digest gate is retired even while no addendum sidecar exists."""
        return self.doc.in_force

    def record(self) -> dict[str, Any]:
        return {
            **self.doc.record(),
            "addendum_signed": self.addendum_signed,
            "addendum_manifest_sha256": self.addendum_manifest_sha256,
            "addendum_detail": self.addendum_detail,
        }


# ============================================================================
# Scale seam
# ============================================================================


@dataclass(frozen=True)
class _TestOverrides:
    """The ONE seam that varies study scale, plus the environment handles a
    test must redirect (a repo root, a geometry loader, a clock).

    Every field defaults to its §4.1 literal — or, for the collection geometry,
    to the frozen ``A7_CONSTANTS`` value rather than a re-typed copy of it — so
    ``_TestOverrides()`` IS the registered study. ``main()`` constructs exactly
    that and offers no way to change it.
    """

    # collection geometry (frozen A7 values, read not re-typed)
    k_pairs: int = int(A7_CONSTANTS["canary_k"])
    h_blocks: int = int(A7_CONSTANTS["canary_h"])
    slots_per_block: int = int(A7_CONSTANTS["block_slots"])
    n_rounds: int = int(A7_CONSTANTS["max_rounds"])
    # study scale
    b_resamples: int = B_RESAMPLES
    r0: int = R0
    r1: int = R1
    r1_prime: int = R1_PRIME
    tau_hat_corpora: int = TAU_HAT_CORPORA
    #: report-only permutation cross-check draws; ``None`` -> ``b_resamples``
    #: (deliberately NOT an independent parameter — see §6.3).
    n_perm: int | None = None
    # environment handles (never CLI-reachable)
    geometry_sha256: str | None = None
    geometry_loader: Callable[[str], tuple[Any, Any]] | None = None
    repo_root: Path | None = None
    sealed_corpus_root: Path | None = None
    prereg_path: Path | None = None
    #: Where :func:`resolve_amendment_1` looks for the Amendment 1 document.
    #: A separate handle from ``repo_root`` because the orchestration tests keep
    #: the REAL checkout as their repo root (so the freeze tripwire re-hashes the
    #: genuine frozen surfaces) while still needing to plant a signed — or
    #: deliberately unsigned — amendment fixture somewhere writable.
    amendment_dir: Path | None = None
    clock: Callable[[], float] = time.monotonic

    def resolved_repo_root(self) -> Path:
        return self.repo_root if self.repo_root is not None else repo_root()

    def resolved_sealed_root(self) -> Path:
        if self.sealed_corpus_root is not None:
            return self.sealed_corpus_root
        return self.resolved_repo_root()

    def resolved_prereg(self) -> Path:
        if self.prereg_path is not None:
            return self.prereg_path
        return self.resolved_repo_root() / PREREG_REL

    def resolved_amendment_dir(self) -> Path:
        if self.amendment_dir is not None:
            return self.amendment_dir
        return self.resolved_repo_root() / AMENDMENT_1_DIR_REL

    def resolved_geometry_sha(self) -> str:
        if self.geometry_sha256 is not None:
            return self.geometry_sha256
        return str(a7_driver().FROZEN_GEOMETRY_SHA256)

    def resolved_n_perm(self) -> int:
        return self.b_resamples if self.n_perm is None else self.n_perm


@dataclass(frozen=True)
class _RunConfig:
    """The only operator-facing surface: where to write, which geometry file to
    read, whether to stop after the probe, and — under Amendment 1 — how many
    worker processes generation may use.

    ``workers`` is an EXECUTION property, not a statistical parameter
    (Amendment 1 §2.1): corpus bytes do not depend on it, so it cannot appear in
    the §7.5 parameter set and is instead recorded per attempt in
    ``manifest.json``. It defaults to 1, which is the pre-amendment behaviour
    exactly; any value above 1 requires the signed amendment.
    """

    out_dir: Path
    geometry: Path
    feasibility_only: bool = False
    workers: int = 1
    record_identity_baseline: bool = False
    #: Where the Amendment 1 §2.1 W=1 digest baseline is written and read.
    #: ``None`` means ``out_dir / IDENTITY_BASELINE_FILE_NAME``, so the ordinary
    #: workflow (record once into the run's own out-dir, then launch) needs no
    #: flag at all.
    identity_baseline: Path | None = None
    #: Amendment 3 §4's custody location for the STORED-ROW baseline. There is
    #: deliberately NO default: the digest baseline could sit in the run's own
    #: out-dir because it was one small file this driver wrote and re-wrote, but
    #: the stored-row baseline is six full corpora that must survive the run,
    #: sit outside ``out_dir``, and be written exactly once — a location the
    #: driver must never guess. ``None`` under Amendment 3 refuses wherever the
    #: directory would be read or written.
    identity_baseline_dir: Path | None = None


@dataclass
class _Preflight:
    trace: list[str] = field(default_factory=list)
    param_set: dict[str, Any] = field(default_factory=dict)
    param_sha: str = ""
    prior_attempts: list[dict[str, Any]] = field(default_factory=list)
    attempt: int = 1
    frozen_sha: dict[str, str] = field(default_factory=dict)
    geometry_sha: str = ""
    prereg_sha: str = ""
    base_batch: Any = None
    geom: Any = None
    seam: dict[str, Any] = field(default_factory=dict)
    feasibility: dict[str, Any] = field(default_factory=dict)
    #: §3.3's derivation CHECKPOINT. Set the moment ``derive_tau`` returns, so a
    #: refusal raised anywhere AFTER the derivation still seals the binding cell
    #: and the derivation artifact it was read off, instead of recording the
    #: attempt as though the derivation had never happened.
    binding_cell: float | None = None
    artifacts: dict[str, str] = field(default_factory=dict)
    #: §6.1 checks deliberately NOT run this attempt (see BASELINE_MODE_SKIPS).
    preconditions_skipped: list[str] = field(default_factory=list)
    #: Every OS process id that returned a corpus record, collected OUT OF BAND
    #: by the task runner so ``worker_pid`` is stripped before a record can ever
    #: reach a §6.3 writer — an execution detail must not be one new key away
    #: from leaking into an artifact of record.
    worker_pids: set[int] = field(default_factory=set)
    #: Amendment 1 regime, resolved by the ``operator_signature`` precondition.
    #: ``workers`` is set to the DECLARED W in :func:`run` before any check runs,
    #: so an early refusal records what the operator asked for; the amendment
    #: resolver then forces it to 1 when the amendment is not in force (and, for
    #: W > 1, refuses rather than silently downgrading), so from that point on it
    #: is the W the attempt actually ran under.
    workers: int = 1
    #: DISTINCT OS PROCESS IDS that returned a family record — 1 for a serial
    #: run. Deliberately not called "realized workers": a pool that loses a child
    #: replaces it, so this count can EXCEED the declared W, and a reader who took
    #: it for peak concurrency would draw a false conclusion from a true number.
    #: The W the operator declared, the concurrency this host actually offers, and
    #: — in ``workers`` above — the effective ``min`` of the two (Amendment 1
    #: §2.1's shortfall clause). All three ride the manifest: a run projected at a
    #: W the machine could not provision would be projecting a fiction.
    workers_declared: int = 1
    workers_available: int | None = None
    ceiling_hours: float = FEASIBILITY_CEILING_HOURS
    amendment: _AmendmentState = field(default_factory=lambda: _AmendmentState())
    #: Amendment 3 regime, resolved by the same ``operator_signature``
    #: precondition — but from a DETACHED sidecar, not a marker in a document.
    amendment_3: _Amendment3State = field(default_factory=_Amendment3State)
    identity_attestation: dict[str, Any] | None = None
    #: ``ov.clock()`` at the top of :func:`run`, and that clock. Amendment 1
    #: §2.2 (F24): the ceiling gates the PROJECTION only, and the realized wall
    #: clock is recorded after the fact — there is no runtime kill.
    started_at: float | None = None
    clock: Callable[[], float] = time.monotonic

    def elapsed(self) -> float:
        """Seconds since :func:`run` started, or 0.0 before it did."""
        return 0.0 if self.started_at is None else max(0.0, self.clock() - self.started_at)


# ============================================================================
# Frozen-surface access (the scripts-dir import precedent, rsi_gen_freeze_record)
# ============================================================================

_A7_DRIVER: ModuleType | None = None
_GEOMETRY_MODULE: ModuleType | None = None


def repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_script_module(name: str) -> ModuleType:
    """Load a sibling ``scripts/`` module by path, restoring ``sys.path``
    afterwards — ``rsi_a7_collect`` mutates it at import time (it strips ``""``
    and the scripts dir), and a driver that is also imported by tests must not
    leave that mutation behind."""
    spec = importlib.util.spec_from_file_location(name, repo_root() / "scripts" / f"{name}.py")
    if spec is None or spec.loader is None:  # pragma: no cover - unreachable in-tree
        raise StructuralRefusal(f"cannot load scripts/{name}.py", precondition="freeze_tripwire")
    mod = importlib.util.module_from_spec(spec)
    saved_path = list(sys.path)
    had = name in sys.modules
    prior = sys.modules.get(name)
    # registered for the duration of exec so any dataclass in the loaded module
    # can resolve its own string annotations; restored afterwards so a
    # by-path load never shadows a real import for the rest of the process.
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path[:] = saved_path
        if had:
            sys.modules[name] = prior  # type: ignore[assignment]
        else:
            sys.modules.pop(name, None)
    return mod


def a7_driver() -> ModuleType:
    """The frozen A7 launch driver, imported for its sha tables only. Cached:
    a preflight re-hashes 27 files, it should not also re-exec the module."""
    global _A7_DRIVER
    if _A7_DRIVER is None:
        _A7_DRIVER = _load_script_module("rsi_a7_collect")
    return _A7_DRIVER


def load_geometry(path: str) -> tuple[Any, Any]:
    """``rsi_build_geometry.load_geometry``, loaded lazily — that module imports
    ``sibyl.db`` at module scope, and a driver whose pure helpers are unit-tested
    must not drag a database dependency into every import."""
    global _GEOMETRY_MODULE
    if _GEOMETRY_MODULE is None:
        _GEOMETRY_MODULE = _load_script_module("rsi_build_geometry")
    return _GEOMETRY_MODULE.load_geometry(path)  # type: ignore[no-any-return]


# ============================================================================
# §4.3 seeds and index allocation
# ============================================================================


def _reduce_digest(text: str) -> int:
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big") % 2**32


def seed_for(r: int) -> int:
    """§4.3 verbatim: ``sha256("a9-c4|{master}|{r}")[:8] % 2**32``."""
    return _reduce_digest(f"a9-c4|{A9_MASTER_SEED}|{r}")


def bootstrap_seed() -> int:
    """§4.3: ``sha256("a9-c4-bootstrap|20260902")``, same reduction."""
    return _reduce_digest(f"a9-c4-bootstrap|{A9_MASTER_SEED}")


def _diagnostic_seed(label: str, *parts: object) -> int:
    """Report-only diagnostic RNG streams (tau-hat spread, permutation
    cross-check). §4.3 pins the corpus and bootstrap seeds; these derive from
    the same reduction so a diagnostic is reproducible without inventing a new
    registered parameter."""
    tail = "|".join(str(p) for p in parts)
    return _reduce_digest(f"a9-c4-{label}|{A9_MASTER_SEED}|{tail}")


def analysis_families(ov: _TestOverrides) -> dict[str, range]:
    """The three closed integer intervals of §4.3, with the sacrificial index
    ASSERTED out of every one of them (the spec asks for the assertion rather
    than trust in the allocation table)."""
    fams = {
        "h0": range(H0_START, H0_START + ov.r0),
        "h1": range(H1_START, H1_START + ov.r1),
        "h1_prime": range(H1_PRIME_START, H1_PRIME_START + ov.r1_prime),
    }
    for name, rng in fams.items():
        if SACRIFICIAL_INDEX in rng:
            raise StructuralRefusal(
                f"analysis family {name!r} = [{rng.start}, {rng.stop - 1}] contains the "
                f"sacrificial index {SACRIFICIAL_INDEX} — §4.3 excludes it from EVERY family",
                precondition="index_allocation",
            )
        if DERIVATION_INDEX in rng:
            raise StructuralRefusal(
                f"analysis family {name!r} contains the derivation index {DERIVATION_INDEX}",
                precondition="index_allocation",
            )
    return fams


def worst_case_corpus_count(ov: _TestOverrides) -> int:
    """§6.1.6 worst case, in generation-equivalents: derivation + sacrificial +
    H₀ dosed at BOTH the binding cell and 1.0× + H₁ + H₁′. A re-dose is priced
    as a full generation (conservative).

    This is the REGISTERED formula ``1 + 1 + 2R₀ + R₁ + R₁′ = 3,202``. It is the
    number the §6.1.6 ceiling gates on **for any attempt run WITHOUT Amendment
    1** — which is every attempt until that amendment is signed, and is why the
    function survives its own supersession rather than being deleted.

    Amendment 1 §2.3 supersedes it with the 3,204 of
    :func:`actual_worst_case_corpus_count`, on the ground that the 3,202 priced
    the derivation as one corpus while §3.1 step 5 doses it at three cells (an
    arithmetic error in the registered text). Neither number is the count of
    corpora a completed run really generated — that is ``_generated_count``."""
    return 1 + 1 + 2 * ov.r0 + ov.r1 + ov.r1_prime


def actual_worst_case_corpus_count(ov: _TestOverrides) -> int:
    """The generation plan's OWN worst case, DISCLOSED beside the registered
    formula and never in place of it.

    §6.1.6's ``1 + 1 + 2R₀ + R₁ + R₁′`` prices the derivation as ONE corpus, but
    §3.1 step 5 re-doses ``r = 0`` at each of the three nuisance cells, so the
    plan generates it THREE times: ``len(NUISANCE_CELLS) + 1 + 2R₀ + R₁ + R₁′ =
    3,204``, a **+2 corpus** delta (+0.06%, ~0.9 minutes against a 24 h ceiling
    at the registered scale).

    The registered formula stayed THE GATE for as long as it was the only
    registered one, deliberately: §7.5 forbids moving a registered parameter
    without a signed amendment, and the ceiling test is one of them; a driver
    that silently substituted its own arithmetic for a registered literal would
    be re-parameterizing the study to make it pass a fraction harder — the exact
    failure mode §6.1.6's "never a silent reduction" clause exists to block, run
    in reverse. The honest move was to publish both numbers in the artifact of
    record and let an amendment reconcile them.

    **Amendment 1 §2.3 is that amendment**, and it reconciles them in this
    direction: ``N_gen = len(NUISANCE_CELLS) + 1 + 2R₀ + R₁ + R₁′ = 3,204``
    supersedes 3,202 as the gate's input WHENEVER the amendment is in force. The
    correction only makes refusal MORE likely, which is why it can be registered
    alongside a ceiling raise without opening an identification hole.
    """
    return len(NUISANCE_CELLS) + 1 + 2 * ov.r0 + ov.r1 + ov.r1_prime


def gating_corpus_count(ov: _TestOverrides, *, amendment_in_force: bool) -> int:
    """The ONE number the §6.1.6 projection and ceiling test read.

    A single function so the regime choice is made in exactly one place and can
    be read off in one line: the registered 3,202 without Amendment 1, its §2.3
    correction to 3,204 with it.
    """
    return actual_worst_case_corpus_count(ov) if amendment_in_force else worst_case_corpus_count(ov)


# ---------------------------------------------------------------------------
# The A1/A2 LEGACY signature path: a marker on a STATUS line inside a Markdown
# section. `_heading_occurrences`, `_sole_heading`, `_STATUS_LINE_RE` and
# `_surface_signed` exist for Amendments 1 and 2 ONLY.
#
# Those two are already merged and operator-signed under the prose convention,
# and their resolution must not change: the hardening layered onto them across
# F33-F37 is strictly fail-closed, and they still resolve signed (verified by
# running against the real docs/preregistration directory).
#
# Amendment 3 does NOT use any of this. It parses no Markdown at all — its
# signature is a detached JSON sidecar that binds the document's sha256, so the
# whole class of "where in the text may a marker hide" questions is gone rather
# than answered one more time. See the Amendment 3 constants block above and
# :func:`_load_signature_sidecar`. Do not route a new amendment through the
# legacy path; route it through the sidecar.
# ---------------------------------------------------------------------------


def _heading_occurrences(text: str, section: str) -> list[int]:
    """Every offset at which ``section`` opens a line, in ANY Markdown context.

    A1/A2 legacy path only (see the block comment above).
    """
    pattern = re.compile(rf"^{re.escape(section)}(?:\s.*)?$", re.MULTILINE)
    return [m.start() for m in pattern.finditer(text)]


def _sole_heading(text: str, section: str, *, label: str, path: str) -> int:
    """Offset of the ONE heading opening with ``section``; -1 if there is none.
    TWO OR MORE IS A REFUSAL. A1/A2 legacy path only.

    F36 retires the fence-aware scanner, and with it the whole approach. Four
    consecutive review rounds each found a live false-sign in this code — an
    ``rfind`` substring search, then a line-anchored regex, then a one-boolean
    fence toggle, then a CommonMark-close scanner that still mis-read indented
    closers, blockquoted fences, and a §9 hidden inside a fence (which silently
    unbounded the §8 slice to EOF, the fail-OPEN direction). Every fix was
    correct about the case it was shown and wrong about the next one, because
    deciding "is this line a heading?" in full Markdown is a parser, and a parser
    is the wrong thing to put under a signature.

    So the question changes. These documents contain each section heading
    EXACTLY ONCE — verified across Amendments 1, 2 and 3, and it is inherent to
    the form, since a registration has one sign-off surface. A second occurrence,
    quoted or fenced or blockquoted or indented, is therefore not a boundary to
    disambiguate but a malformed document, and it REFUSES. That kills the entire
    attack class at once: there is no "last heading" to move, because more than
    one is an error. No Markdown context is examined, so no Markdown edge case
    can be got wrong.

    The cost is honest and small: an author who quotes this document's own
    section headings inside it gets a loud refusal telling them not to. That is
    the right trade for the one boolean that decides whether an operator signed.
    """
    occurrences = _heading_occurrences(text, section)
    if len(occurrences) > 1:
        raise StructuralRefusal(
            f"{label} document at {path}: {section!r} opens a line "
            f"{len(occurrences)} times (exactly 1 required) — a signature surface "
            "must be unambiguous, and a document that quotes its own section "
            "heading cannot be sliced without guessing which one is the surface",
            precondition="operator_signature",
        )
    return occurrences[0] if occurrences else -1


_STATUS_LINE_RE = re.compile(r"^STATUS:[ \t]*(.*)$", re.MULTILINE)


def _surface_signed(slice_text: str, *, label: str, path: str, surface: str) -> bool:
    """Is this signature surface signed? The marker must be ON the surface's own
    ``STATUS:`` line — not merely somewhere inside the slice. A1/A2 legacy path
    only: Amendment 3's signature is a detached sidecar and never reaches here.

    F37, and the third distinct root cause under this signature. The test used to
    be ``MARKER in text[anchor:stop]``: a substring search over a whole slice, so
    ANY occurrence signed it — in prose, in a fenced example, in a blockquoted
    illustration, or in a later section that the slice happened to reach. Two
    live false-signs were demonstrated: a visibly ``DRAFT`` document carrying a
    blockquoted ``> STATUS: <marker>`` example resolved SIGNED, and a §9 reading
    ``PENDING`` resolved signed with a sha supplied by a §10 further down.

    §7 had recorded marker-containment as a known weakness for two rounds. It was
    not theoretical, and documenting a hole honestly is not the same as closing
    it.

    Every registered surface here carries exactly ONE line-anchored ``STATUS:``
    line (verified across Amendments 1, 2 and 3). So: zero is unsigned, more than
    one refuses, and exactly one is signed iff the marker appears on that line.
    A quotation is indented or prefixed and is therefore not line-anchored; a
    fenced example is only reachable if it is inside the surface's own slice AND
    at column zero AND the surface's real STATUS line is absent — which refuses
    rather than signs.
    """
    statuses = _STATUS_LINE_RE.findall(slice_text)
    if len(statuses) > 1:
        raise StructuralRefusal(
            f"{label} document at {path}: the {surface} surface carries "
            f"{len(statuses)} line-anchored 'STATUS:' lines (exactly 1 required) — a "
            "surface with two status lines cannot be read without guessing which one "
            "the operator meant",
            precondition="operator_signature",
        )
    return bool(statuses) and AMENDMENT_1_SIGNATURE_MARKER in statuses[0]


def _amendment_absent_detail(directory: Path, names: Sequence[str], label: str) -> str:
    """The one sentence both resolvers use for "no document at all"."""
    return (
        f"no {label} document at {directory} under any of "
        f"{list(names)} — the pre-amendment regime applies"
    )


def _read_amendment_document(
    ov: _TestOverrides, *, names: Sequence[str], label: str
) -> tuple[str, Path, bytes, str] | None:
    """Locate an amendment document and return ``(name, path, raw, text)``.

    ``None`` means ABSENT — no accepted filename exists lexically — which is the
    quiet, legitimate pre-amendment state. Present-but-unreadable is not that: a
    document whose bytes cannot be read can neither be shown signed nor safely
    assumed unsigned, so it REFUSES.

    Several filenames are accepted (signed name FIRST) because the merge that
    effects a prose signature may or may not drop the ``DRAFT-`` prefix, and a
    driver that knew only one of them would keep applying the pre-amendment
    regime after the operator had signed — a silent downgrade, which is the
    failure direction this whole gate exists to avoid.

    F33: lexical presence, not ``path.exists()``. ``exists()`` FOLLOWS symlinks,
    so a dangling symlink at an accepted amendment path answers False and the
    loop skips to the next filename — silently downgrading a present-but-broken
    amendment to "absent" (or to a stale twin) instead of raising the
    present-but-unreadable refusal this function promises. Any entry that exists
    lexically must either yield regular-file UTF-8 bytes or refuse.

    RAW BYTES are returned alongside the decoded text because Amendment 3's
    signature binds ``sha256`` of the bytes on disk, and hashing a re-encoding
    of the decoded text would hash something the operator never signed.
    """
    directory = ov.resolved_amendment_dir()
    for name in names:
        path = directory / name
        if not os.path.lexists(path):
            continue
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise StructuralRefusal(
                f"{label} document at {path} exists but is not readable ({exc}) — a "
                "present amendment whose bytes cannot be read can neither be shown signed "
                "nor safely assumed unsigned",
                precondition="operator_signature",
            ) from exc
        return name, path, raw, text
    return None


def _resolve_amendment(
    ov: _TestOverrides,
    *,
    names: Sequence[str],
    section: str,
    label: str,
) -> tuple[_AmendmentState, str | None]:
    """Look for an amendment document and decide whether it is IN FORCE.

    A1/A2 LEGACY PATH, and the ONLY caller is :func:`resolve_amendment_1`
    (Amendment 2 is signed under the same prose convention but changes no
    quantity this driver reads). Amendment 3 does not call this: it reads a
    detached sidecar (:func:`resolve_amendment_3`) and never slices Markdown.

    The signature test is the registration's own, verbatim in shape: the marker
    must appear on the ``STATUS:`` line of the sign-off section. A bare
    containment test would be satisfied by the DRAFT's own front matter, by the
    marker quoted inside a narrative paragraph, or by a §3 discussion of what
    the marker means — so an unsigned draft that merely *discusses* being signed
    would license 336 h and 16-way parallelism.

    Absence is the quiet state; unreadable presence is a broken instrument and
    refuses (:func:`_read_amendment_document`).

    Returns the state AND the decoded text. The second element is retained
    because a caller may want the bytes it resolved against; a caller with
    nothing further to read discards it.
    """
    located = _read_amendment_document(ov, names=names, label=label)
    if located is None:
        return (
            _AmendmentState(
                detail=_amendment_absent_detail(ov.resolved_amendment_dir(), names, label)
            ),
            None,
        )
    name, path, raw, text = located
    sha = hashlib.sha256(raw).hexdigest()
    anchor = _sole_heading(text, section, label=label, path=str(path))
    if anchor < 0:
        return (
            _AmendmentState(
                name=name,
                path=str(path),
                signed=False,
                sha256=sha,
                detail=(
                    f"no {section!r} sign-off heading — the signature has nowhere to be recorded"
                ),
            ),
            text,
        )
    signed = _surface_signed(text[anchor:], label=label, path=str(path), surface=section)
    return (
        _AmendmentState(
            name=name,
            path=str(path),
            signed=signed,
            sha256=sha,
            detail=(
                "operator-signed"
                if signed
                else (
                    f"present but UNSIGNED: {AMENDMENT_1_SIGNATURE_MARKER!r} does not "
                    f"appear after the last {section!r} heading"
                )
            ),
        ),
        text,
    )


def resolve_amendment_1(ov: _TestOverrides) -> _AmendmentState:
    """Amendment 1's signature state (see :func:`_resolve_amendment`)."""
    return _resolve_amendment(
        ov,
        names=AMENDMENT_1_NAMES,
        section=AMENDMENT_1_SIGNATURE_SECTION,
        label="Amendment 1",
    )[0]


_INVISIBLE_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp", "Zs"})


def _has_visible_text(value: str) -> bool:
    """Does this string carry a character a person would SEE?

    F39 found the check was ``value.strip()`` — emptiness in CODE POINTS, so a
    ZERO-WIDTH SPACE satisfied "the operator's own word is the signature" while
    displaying nothing. F40 found the FIX was an enumerated denylist of about
    fifteen invisible code points, of which the tests pinned six: shrinking it to
    those six was a mutation no test caught, and every future invisible code
    point would have to be remembered and added by hand.

    So ask Unicode instead of listing. A character counts as visible unless it is
    whitespace or belongs to a category that renders nothing: Cc (control), Cf
    (format — the zero-width and directional-override family), Cs (surrogate), or
    Zl/Zp/Zs (line/paragraph/space separators). Co (private use) is deliberately
    NOT excluded: it may render in the operator's own font, and refusing a word a
    person can actually see would be the wrong direction for a rule whose whole
    purpose is that the signature is legible.
    """
    return any(
        not char.isspace() and unicodedata.category(char) not in _INVISIBLE_CATEGORIES
        for char in value
    )


def _reject_json_constant(literal: str) -> Any:
    """Refuse ``NaN`` / ``Infinity`` / ``-Infinity``.

    F39: Python's ``json`` accepts these by default, but they are NOT JSON — no
    other reader is obliged to parse them, so a sidecar carrying one is a file
    that this driver reads and a conforming validator rejects. In a scheme whose
    integrity rests on a human and their tools reading the same file the driver
    reads, that divergence is the defect, however harmless the field looks.
    """
    raise ValueError(f"{literal!r} is not JSON")


class _DuplicateJSONKey(ValueError):
    """A signature sidecar named the same key twice."""


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``object_pairs_hook`` that REFUSES a repeated key at any nesting level.

    F38, and the same defect the six Markdown rounds kept producing in a new
    costume: a file that reads one way to a person and another to the machine.
    ``json.loads`` silently keeps the LAST of any duplicated key, so a sidecar
    whose visible text says ``"operator_word": "TEMPLATE ONLY — NOT A SIGNATURE"``
    with every question ``PENDING`` — and which then repeats those keys further
    down with ``CONFIRMED`` — resolves IN FORCE. Verified end-to-end against the
    real amendment's bytes before this fix.

    The realistic path is not an attacker. It is someone completing a template by
    APPENDING the real values instead of replacing the placeholders, which is an
    ordinary way to edit a file. In a scheme whose whole integrity rests on a
    human reading the sidecar before merging it, "what the reviewer sees is what
    the driver sees" is the property being defended, and duplicate keys break it.
    """
    seen: set[str] = set()
    for key, _value in pairs:
        if key in seen:
            raise _DuplicateJSONKey(key)
        seen.add(key)
    return dict(pairs)


def _amendment_sidecar_path(amendment_path: Path, surface: str) -> Path:
    """Where the detached signature for ``surface`` must live.

    ``<dir>/signatures/<amendment filename with .md replaced>``. Deriving the
    name from the document means a sidecar written for one amendment cannot be
    dropped beside another and adopted by it; the sidecar's own ``amendment``
    field is checked against that name as well, so the binding is stated twice
    and agreeing is not optional.
    """
    suffix = SIGNATURE_SIDECAR_SUFFIXES[surface]
    name = amendment_path.name
    stem = name[: -len(".md")] if name.endswith(".md") else name
    return amendment_path.parent / AMENDMENT_3_SIGNATURE_DIR / f"{stem}{suffix}"


def _load_signature_sidecar(
    amendment_path: Path,
    *,
    surface: str,
    amendment_name: str,
    amendment_sha256: str,
    label: str,
) -> dict[str, Any] | None:
    """Read and fully validate one detached signature sidecar.

    Returns the parsed object when the surface is VALIDLY SIGNED, ``None`` when
    the sidecar is lexically absent — and raises otherwise. Every refusal is
    ``operator_signature`` and names what was wrong (which key, which sha, which
    question), because these messages are the operator's only diagnostic.

    The rules, in the order they are applied, are the operator ruling's 1-10:

    1. **Absent → ``None``.** Not an error: that is the pre-signature state, and
       it is the ONLY quiet outcome.
    2. Present but unreadable, not parseable JSON, or not a JSON object →
       REFUSE. Presence is tested with ``os.path.lexists``, not
       ``Path.exists``: ``exists()`` follows symlinks, so a DANGLING symlink at
       a sidecar path would answer False and be read as "no signature yet" —
       present-but-unreadable silently downgraded to absent, the F33 fix.
    3. The key set must be EXACTLY the registered set; missing AND extra keys
       are both named.
    4. ``format`` / ``format_version`` / ``surface`` must equal the registered
       constants. ``format_version`` is checked as an ``int`` that is not a
       ``bool``, since ``True == 1`` in Python and a JSON ``true`` would
       otherwise pass for version 1.
    5. ``amendment`` must name the document being resolved.
    6. **``amendment_sha256`` must equal sha256 of the amendment's BYTES.** This
       is the binding and the whole point of the scheme: under the retired prose
       convention the document's sha was recorded and never checked, so an
       operator could sign §8 and the text could then be edited — the field
       allowlist, the compare rule, the custody regime — without a refusal. The
       hash is taken over ``Path.read_bytes()`` (:func:`_read_amendment_document`
       hands the raw bytes along for exactly this), never over a re-encoding of
       decoded text: a re-encode can normalise a byte the operator signed, and
       what was signed is bytes.
    7. Every registered question present and exactly ``CONFIRMED``. A missing
       question, an unregistered question, and any other value all refuse —
       ``PENDING`` is not a signature.
    8. ``operator_word`` and ``signed_by`` must be non-empty strings. A
       signature with no operator word is the A8 identification failure
       repeated: the operator's word IS the signature.
    10. On the addendum surface, ``identity_baseline_manifest_sha256`` must be
        64 lowercase hex.

    ``signed_at`` is REQUIRED to be present by rule 3 and its content is
    deliberately not validated — it is provenance for a reader, and the ruling
    registers no format for it. Stated rather than left to be discovered.

    (Rule 9 — an addendum sidecar without a sign-off sidecar — spans both
    surfaces and so lives in :func:`resolve_amendment_3`, not here. Rule 11 is
    the recorder's, in :func:`_apply_amendment_3`.)
    """
    path = _amendment_sidecar_path(amendment_path, surface)
    what = f"{label} {surface} signature sidecar at {path}"
    if not os.path.lexists(path):
        return None
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise StructuralRefusal(
            f"{what} exists but is not readable ({exc}) — a signature that is present and "
            "unreadable is never read as absent",
            precondition="operator_signature",
        ) from exc
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except _DuplicateJSONKey as exc:
        raise StructuralRefusal(
            f"{what} names the key {str(exc)!r} more than once. json.loads keeps the LAST "
            "occurrence, so such a file can read as an unsigned template to a person and as "
            "a signature to this driver — the sidecar is refused rather than resolved",
            precondition="operator_signature",
        ) from exc
    except (UnicodeDecodeError, ValueError) as exc:
        raise StructuralRefusal(
            f"{what} is not parseable JSON ({exc}) — a signature that is present and "
            "unreadable is never read as absent",
            precondition="operator_signature",
        ) from exc
    if not isinstance(parsed, dict):
        raise StructuralRefusal(
            f"{what} parses to a {type(parsed).__name__}, not a JSON object — the registered "
            f"format is an object carrying {sorted(SIGNATURE_SIDECAR_KEYS[surface])}",
            precondition="operator_signature",
        )
    expected_keys = SIGNATURE_SIDECAR_KEYS[surface]
    present = frozenset(parsed)
    if present != expected_keys:
        missing = sorted(expected_keys - present)
        extra = sorted(present - expected_keys)
        raise StructuralRefusal(
            f"{what} carries the wrong key set: missing {missing}, unregistered {extra} "
            f"(exactly {sorted(expected_keys)} is the registered set) — a missing key leaves "
            "the surface unanswered and an unregistered key is content nobody reviewed",
            precondition="operator_signature",
        )
    if parsed["format"] != SIGNATURE_SIDECAR_FORMAT:
        raise StructuralRefusal(
            f"{what}: 'format' is {parsed['format']!r}, not the registered "
            f"{SIGNATURE_SIDECAR_FORMAT!r}",
            precondition="operator_signature",
        )
    version = parsed["format_version"]
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version != (SIGNATURE_SIDECAR_FORMAT_VERSION)
    ):
        raise StructuralRefusal(
            f"{what}: 'format_version' is {version!r}, not the registered integer "
            f"{SIGNATURE_SIDECAR_FORMAT_VERSION!r}",
            precondition="operator_signature",
        )
    if parsed["surface"] != surface:
        raise StructuralRefusal(
            f"{what}: 'surface' is {parsed['surface']!r}, but this file is the {surface!r} "
            "surface — a sidecar may not answer for a surface it was not written for",
            precondition="operator_signature",
        )
    if parsed["amendment"] != amendment_name:
        raise StructuralRefusal(
            f"{what}: 'amendment' is {parsed['amendment']!r}, but the document being resolved "
            f"is {amendment_name!r} — a signature written for another document does not sign "
            "this one",
            precondition="operator_signature",
        )
    claimed_sha = parsed["amendment_sha256"]
    if claimed_sha != amendment_sha256:
        raise StructuralRefusal(
            f"{what}: 'amendment_sha256' is {claimed_sha!r}, but {amendment_path} hashes to "
            f"{amendment_sha256!r} — the signature binds the exact bytes it signed, so a "
            "document edited after signing is UNSIGNED until it is signed again",
            precondition="operator_signature",
        )
    questions = parsed["questions"]
    if not isinstance(questions, dict):
        raise StructuralRefusal(
            f"{what}: 'questions' is a {type(questions).__name__}, not a JSON object mapping "
            f"each of {list(AMENDMENT_3_QUESTIONS)} to {SIGNATURE_CONFIRMED!r}",
            precondition="operator_signature",
        )
    asked = frozenset(AMENDMENT_3_QUESTIONS)
    answered = frozenset(questions)
    if answered != asked:
        raise StructuralRefusal(
            f"{what}: 'questions' answers the wrong set — missing "
            f"{sorted(asked - answered)}, unregistered {sorted(answered - asked)} (the "
            f"registered questions are {list(AMENDMENT_3_QUESTIONS)})",
            precondition="operator_signature",
        )
    for question in AMENDMENT_3_QUESTIONS:
        answer = questions[question]
        if answer != SIGNATURE_CONFIRMED:
            raise StructuralRefusal(
                f"{what}: question {question} answers {answer!r}, not {SIGNATURE_CONFIRMED!r} "
                "— every registered question must be confirmed for the surface to be signed, "
                "and PENDING is not a signature",
                precondition="operator_signature",
            )
    for key in ("operator_word", "signed_by"):
        value = parsed[key]
        if not isinstance(value, str) or not _has_visible_text(value):
            raise StructuralRefusal(
                f"{what}: {key!r} is {value!r} — it must carry a VISIBLE word. A signature "
                "with no operator word is the A8 identification failure repeated: the "
                "operator's own word is the signature, the file is only its carrier",
                precondition="operator_signature",
            )
    if surface == ADDENDUM_SURFACE:
        manifest_sha = parsed[SIGNATURE_MANIFEST_SHA_KEY]
        if not isinstance(manifest_sha, str) or not _SHA256_HEX_RE.fullmatch(manifest_sha):
            raise StructuralRefusal(
                f"{what}: {SIGNATURE_MANIFEST_SHA_KEY!r} is {manifest_sha!r}, which is not 64 "
                "lowercase hex — the addendum's whole content is the identity of the recording "
                "it authenticates",
                precondition="operator_signature",
            )
    return parsed


def resolve_amendment_3(ov: _TestOverrides) -> _Amendment3State:
    """Amendment 3's TWO surfaces, both DETACHED JSON SIDECARS.

    **No Markdown is parsed here.** The amendment document is read only to be
    hashed and named; ``## §8`` and ``## §9`` are not looked for, and the
    signature marker string appearing anywhere in the .md means nothing. That is
    the whole change: six review rounds of Markdown-boundary fixes were treating
    a symptom, which is that a text document was being asked to carry an
    authentication token.

    Three states, and only lexical absence is quiet:

    * no sign-off sidecar → not in force, the pre-amendment digest regime runs;
    * sign-off sidecar only → in force, recording licensed, ``W > 1`` refuses;
    * both sidecars → in force and a manifest sha256 is named.

    Rule 9, the one refusal that spans both surfaces: an addendum sidecar
    present while the sign-off sidecar is ABSENT refuses. The registered order
    is sign-off, then the re-record, then the addendum naming its manifest sha.
    Resolving that state quietly — as "addendum signed, amendment not in force"
    — would be inert only until the sign-off arrived, at which point a
    pre-existing addendum would silently become live. (An addendum present while
    the sign-off sidecar is present-but-INVALID never reaches this test: the
    sign-off's own validation raises first.)

    The addendum is NOT proof of chronology — a 64-hex string can be typed at
    any time. What the launch check proves is eventual agreement between the
    signed sha and the bytes on disk.
    """
    located = _read_amendment_document(ov, names=AMENDMENT_3_NAMES, label="Amendment 3")
    if located is None:
        directory = ov.resolved_amendment_dir()
        return _Amendment3State(
            doc=_AmendmentState(
                detail=_amendment_absent_detail(directory, AMENDMENT_3_NAMES, "Amendment 3")
            ),
            addendum_detail=(
                "no Amendment 3 document — there is nothing for an addendum sidecar to name"
            ),
        )
    name, path, raw, _text = located
    sha = hashlib.sha256(raw).hexdigest()
    signoff = _load_signature_sidecar(
        path,
        surface=SIGNOFF_SURFACE,
        amendment_name=name,
        amendment_sha256=sha,
        label="Amendment 3",
    )
    signoff_path = _amendment_sidecar_path(path, SIGNOFF_SURFACE)
    doc = _AmendmentState(
        name=name,
        path=str(path),
        signed=signoff is not None,
        sha256=sha,
        detail=(
            f"present but UNSIGNED: no sign-off sidecar at {signoff_path}"
            if signoff is None
            else (
                f"operator-signed by {signoff['signed_by']!r} at {signoff['signed_at']!r} in "
                f"the detached sidecar {signoff_path}, which binds amendment_sha256 {sha}"
            )
        ),
    )
    addendum = _load_signature_sidecar(
        path,
        surface=ADDENDUM_SURFACE,
        amendment_name=name,
        amendment_sha256=sha,
        label="Amendment 3",
    )
    addendum_path = _amendment_sidecar_path(path, ADDENDUM_SURFACE)
    if addendum is None:
        return _Amendment3State(
            doc=doc,
            addendum_detail=(
                f"no addendum sidecar at {addendum_path} — the recorded baseline's manifest "
                "sha256 is not named, so no W > 1 launch is authorized"
            ),
        )
    if signoff is None:
        raise StructuralRefusal(
            f"Amendment 3 at {path}: the addendum sidecar {addendum_path} is signed while "
            f"there is NO sign-off sidecar at {signoff_path} — the registered order is "
            "sign-off, then the re-record, then the addendum naming its manifest sha. An "
            "addendum cannot precede the signature that authorizes the recording it names",
            precondition="operator_signature",
        )
    manifest_sha = addendum[SIGNATURE_MANIFEST_SHA_KEY]
    return _Amendment3State(
        doc=doc,
        addendum_signed=True,
        addendum_manifest_sha256=manifest_sha,
        addendum_detail=(
            f"addendum sidecar {addendum_path} signed by {addendum['signed_by']!r} at "
            f"{addendum['signed_at']!r}, naming manifest sha256 {manifest_sha}"
        ),
    )


def available_concurrency() -> int:
    """How many worker processes this host can actually run at once.

    ``sched_getaffinity`` is the honest answer wherever it exists (Linux, hence
    gmk): it reflects cgroup and ``taskset`` restriction, which ``cpu_count``
    does not — a 32-core box pinned to 4 CPUs reports 4 here and 32 there.
    macOS has no affinity call, so the fallbacks are ``process_cpu_count``
    (3.13+, itself affinity-aware where the OS exposes it) and then
    ``cpu_count``. Never returns less than 1: a projection divided by zero
    workers is not a smaller number, it is a crash.
    """
    getaffinity = getattr(os, "sched_getaffinity", None)
    if getaffinity is not None:
        try:
            return max(1, len(getaffinity(0)))
        except OSError:  # pragma: no cover - platform dependent
            pass
    process_cpu_count = getattr(os, "process_cpu_count", None)
    if process_cpu_count is not None:  # pragma: no branch - present on 3.13
        counted = process_cpu_count()
        if counted:
            return max(1, int(counted))
    return max(1, os.cpu_count() or 1)  # pragma: no cover - last-resort fallback


def _apply_amendment_1(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> None:
    """Resolve the amendment and set the regime this attempt runs under.

    Without a signed amendment nothing moves: ``W`` is forced to 1 and the 24 h
    / 3,202 gate applies unchanged, so this driver is mergeable BEFORE the
    signature without altering one registered behaviour. ``W > 1`` in that state
    REFUSES rather than quietly running serially — a 14-day study silently
    started at 1/16 of the declared parallelism would be discovered by its wall
    clock, days later, and an operator who declared 16 workers is entitled to be
    told that the flag did not take.

    Amendment 3 is resolved from HERE, at the tail, on every non-refusing path.
    It is an operator signature like Amendment 1's, it reads Amendment 1's
    resolved state (it amends Amendment 1 §2.1 and has no meaning without it),
    and it reads the EFFECTIVE ``W`` this function just settled — so it cannot
    run before this one finishes.
    """
    st.amendment = resolve_amendment_1(ov)
    st.workers_declared = st.workers
    st.workers_available = available_concurrency()
    if cfg.record_identity_baseline and st.workers > 1:
        raise StructuralRefusal(
            f"--record-identity-baseline records the W=1 side of the Amendment 1 §2.1 "
            f"identity check, so it cannot itself run at --workers {st.workers}: the "
            "digests it sealed would be the very thing they are supposed to be compared "
            "against",
            precondition="worker_declaration",
        )
    if not st.amendment.in_force:
        if cfg.record_identity_baseline:
            raise StructuralRefusal(
                "--record-identity-baseline is Amendment 1 §2.1 machinery — it records the "
                "W=1 side of a gate only a parallel run consults — and the amendment is not "
                f"in force: {st.amendment.detail}. An unsigned tree does not acquire a new "
                "corpus-generating mode",
                precondition="worker_declaration",
            )
        if st.workers > 1:
            raise StructuralRefusal(
                f"--workers {st.workers} requires Amendment 1 (parallel corpus generation), "
                f"which is not in force: {st.amendment.detail}. §7.5 — an execution regime "
                "the registration does not carry needs a signed amendment; the driver will "
                "not silently downgrade to W=1",
                precondition="worker_declaration",
            )
        st.workers = 1
        st.ceiling_hours = FEASIBILITY_CEILING_HOURS
    else:
        st.ceiling_hours = AMENDMENT_1_CEILING_HOURS
        # Amendment 1 §2.1: one corpus per task, and the derivation's three cells
        # are ONE serial island — so there are never more than N_gen − S poolable
        # corpora, and a W above that is a declaration the study cannot honour.
        n_gen = gating_corpus_count(ov, amendment_in_force=True)
        max_workers = n_gen - AMENDMENT_1_SERIAL_ISLAND_CORPORA
        if st.workers > max_workers:
            raise StructuralRefusal(
                f"--workers {st.workers} exceeds the poolable corpus count "
                f"{max_workers} = N_gen {n_gen} - the "
                f"{AMENDMENT_1_SERIAL_ISLAND_CORPORA}-corpus "
                "serial island (Amendment 1 §2.1: the derivation's nuisance cells run on ONE "
                "registered bootstrap stream and are never pool tasks). A W the plan cannot "
                "provision would make the §2.2 projection describe a run that cannot happen",
                precondition="worker_declaration",
            )
        # Amendment 1 §2.1's shortfall clause. W is a DECLARATION, and a host that
        # cannot provision it does not make the declaration true: 16 tasks on 4 CPUs
        # take four times as long as the §2.2 projection says. So the EFFECTIVE W is
        # the smaller of the two, and it is what the projection, the pool and the
        # manifest all use. The re-projection's ceiling test happens at the probe,
        # which is the first point t_corpus is known; what is decided here is which W
        # that projection is computed at.
        effective = min(st.workers_declared, st.workers_available)
        if st.workers_declared > 1 and effective <= 1:
            # A declared W>1 that degraded to serial would ALSO skip the §2.1
            # identity gate, which only runs at W>1 — a launch precondition
            # bypassed by a property of the host rather than by a decision. The
            # command line keeps one meaning: if it cannot be honoured, it refuses.
            raise StructuralRefusal(
                f"cannot honour --workers {st.workers_declared} on this host: "
                f"{st.workers_available} effective worker. Running it serially would also "
                "skip the Amendment 1 §2.1 byte-identity gate, which only runs at W > 1 — a "
                "launch precondition silently bypassed by the size of the machine. Declare "
                "--workers 1 to run serially on purpose",
                precondition="worker_declaration",
            )
        if effective < st.workers_declared:
            print(
                f"WORKER SHORTFALL: --workers {st.workers_declared} declared, this host offers "
                f"{st.workers_available} — re-projecting the §6.1.6 ceiling test at the "
                f"EFFECTIVE W={effective}",
                file=sys.stderr,
            )
        st.workers = effective
    _apply_amendment_3(cfg, ov, st)


def _apply_amendment_3(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> None:
    """Resolve Amendment 3 and refuse every incoherent combination of its two
    signature surfaces with the operator's flags.

    Nothing here changes a registered quantity: Amendment 3 moves no parameter,
    no ceiling, no count and no seed. What it changes is WHICH artifact the
    §2.1 comparison reads, and the whole of that change is gated on
    ``st.amendment_3.in_force``. With no sign-off sidecar this function's only
    effect is to refuse ``--identity-baseline-dir`` as unlicensed, so the
    deployed digest path is reached with the preflight state untouched.

    The W > 1 refusals mirror the early-read condition in
    :func:`_pre_operator_signature`, ``--feasibility-only`` exemption included:
    the probe never opens a pool and never reaches the gate, so demanding a
    7.4 h stored-row baseline before a 74-minute go/no-go probe would invert the
    point of having a probe — and would silently remove the ability to price a
    W = 16 projection, which Amendment 1 registers.
    """
    st.amendment_3 = resolve_amendment_3(ov)
    a3 = st.amendment_3
    if not a3.in_force:
        if cfg.identity_baseline_dir is not None:
            raise StructuralRefusal(
                "--identity-baseline-dir names the Amendment 3 §4 stored-row custody "
                f"location, and Amendment 3 is not in force: {a3.doc.detail}. An unsigned "
                "tree does not acquire a new comparison subject for the §2.1 gate",
                precondition="operator_signature",
            )
        return
    if not st.amendment.in_force:
        raise StructuralRefusal(
            f"Amendment 3 is signed ({a3.doc.detail}) but Amendment 1 is not in force: "
            f"{st.amendment.detail}. Amendment 3 amends Amendment 1 §2.1 — it replaces the "
            "subject of a comparison that only exists under Amendment 1 — so it has no "
            "meaning in the pre-amendment regime and the driver will not invent one",
            precondition="operator_signature",
        )
    if cfg.identity_baseline is not None:
        raise StructuralRefusal(
            "Amendment 3 is in force: the digest file named by --identity-baseline is no "
            "longer the §2.1 reference (its digests hash instrument_sha, a stamp of this "
            "driver's own bytes, so they refuse on a deploy rather than on a content "
            "change). Use --identity-baseline-dir",
            precondition="operator_signature",
        )
    if cfg.record_identity_baseline:
        if cfg.identity_baseline_dir is None:
            raise StructuralRefusal(
                "recording a stored-row baseline under Amendment 3 requires "
                "--identity-baseline-dir: §4 gives the custody location no default, because "
                "six full corpora that must outlive the run are not something a driver may "
                "guess a home for",
                precondition="operator_signature",
            )
        if a3.addendum_signed:
            # Ruling rule 11 (§6, unchanged): the recorder refuses to seal while
            # the addendum sidecar exists.
            raise StructuralRefusal(
                f"Amendment 3's addendum sidecar is ALREADY present and valid "
                f"({a3.addendum_detail}), so it names a manifest recorded before this run — "
                "and an addendum cannot precede the artifact it names. File a fresh addendum "
                "sidecar naming THIS recording's manifest sha instead of re-recording under "
                "the old one",
                precondition="operator_signature",
            )
        return
    if st.workers > 1 and not cfg.feasibility_only:
        if cfg.identity_baseline_dir is None:
            raise StructuralRefusal(
                f"a W={st.workers} launch under Amendment 3 requires --identity-baseline-dir: "
                "the §2.1 gate compares this run's freshly generated rows against the stored "
                "rows in that directory, and §4 gives it no default location",
                precondition="operator_signature",
            )
        if not a3.addendum_signed:
            raise StructuralRefusal(
                f"Amendment 3's addendum sidecar is absent ({a3.addendum_detail}), so no "
                "manifest sha256 is registered and the stored-row baseline is "
                "unauthenticated. Record the baseline with --record-identity-baseline, then "
                "file the addendum sidecar naming the manifest sha it prints — a W > 1 launch "
                "may not begin before that",
                precondition="operator_signature",
            )


# ============================================================================
# §2.6 statistic seam
# ============================================================================


def argmax_keys(
    dv: dict[tuple[str, str], float], *, rtol: float = ARGMAX_RTOL
) -> frozenset[tuple[str, str]]:
    """The ``(stream, class)`` cells attaining ``d_max``, with ULP ties counted
    as the max (Ruling 9). ``d_max == 0`` degenerates correctly: the tolerance
    window collapses to exact equality, and all-zero d's are all argmax."""
    top = max(dv.values())
    return frozenset(k for k, v in dv.items() if abs(v - top) <= rtol * abs(top))


def detail_split_half_keys(detail: str) -> frozenset[tuple[str, str]]:
    """The ``(stream, class)`` cells the FROZEN check itself reports as
    split-half breaches, read off its ``CeilingResult.detail``.

    The frozen format is ``"{stream}/{class}: split-half |…| > …"`` joined by
    ``"; "``; the monotone prong's problems share the separator but not the
    ``": split-half"`` marker, so they are dropped here. Parsing the frozen
    check's own output is the point: it is the second, independent witness that
    Ruling 9 requires the driver's recomputed breaching set to agree with.
    """
    out: set[tuple[str, str]] = set()
    for part in detail.split("; "):
        head, sep, _rest = part.partition(": split-half")
        if not sep:
            continue
        stream, slash, cls = head.partition("/")
        if slash and stream in A7_STREAMS and cls in A7_COMPOSITION_CLASSES:
            out.add((stream, cls))
    return frozenset(out)


def seam_round_trip(corpus: A7Corpus, *, index: int, family: str, cell: float) -> dict[str, Any]:
    """§2.6, executed not asserted. ``d_max`` must be EXACTLY the band value at
    which the frozen check flips, and the cells breaching just below it must be
    exactly the argmax set — pinned twice (Ruling 9): once against the driver's
    own recomputation and once against the frozen check's own reported set."""
    rates = parity_rates(corpus)
    dv = d_values(rates)
    d_max = max(dv.values())
    lo_pp = 100.0 * d_max - EPS_PP
    hi_pp = 100.0 * d_max + EPS_PP
    lo = check_a7_composition(corpus, {**A7_CONSTANTS, "composition_band_pp": lo_pp})
    hi = check_a7_composition(corpus, {**A7_CONSTANTS, "composition_band_pp": hi_pp})
    fires_below = "split-half" in lo.detail
    fires_above = "split-half" in hi.detail
    where = f"{family} r={index} cell={cell}"
    if not fires_below:
        raise StructuralRefusal(
            f"seam round-trip ({where}): the frozen check reports no split-half breach at "
            f"d_max - eps ({lo_pp} pp); detail={lo.detail!r}",
            precondition="seam_round_trip",
        )
    if fires_above:
        raise StructuralRefusal(
            f"seam round-trip ({where}): the frozen check STILL reports a split-half breach at "
            f"d_max + eps ({hi_pp} pp); detail={hi.detail!r}",
            precondition="seam_round_trip",
        )
    wanted = argmax_keys(dv)
    recomputed = breaching_keys(rates, lo_pp / 100.0)
    if recomputed != wanted:
        raise StructuralRefusal(
            f"seam round-trip ({where}): breaching set at d_max - eps {sorted(recomputed)} != "
            f"argmax set {sorted(wanted)}",
            precondition="seam_round_trip",
        )
    frozen_set = detail_split_half_keys(lo.detail)
    if frozen_set != wanted:
        raise StructuralRefusal(
            f"seam round-trip ({where}): the frozen check's own fired split-half set "
            f"{sorted(frozen_set)} != argmax set {sorted(wanted)}",
            precondition="seam_round_trip",
        )
    return {
        "family": family,
        "index": index,
        "cell": cell,
        "d_max": d_max,
        "eps_pp": EPS_PP,
        "fires_below": fires_below,
        "fires_above": fires_above,
        "argmax_keys": sorted([list(k) for k in wanted]),
    }


def composite_fired_at(corpus: A7Corpus, *, tau: float) -> bool:
    """The COMPOSITE (split-half OR strictly-monotone) check at the adopted τ.

    ``composite_fired`` takes PERCENTAGE POINTS — the frozen constants'
    convention — while τ and every other quantity in this driver is a rate, so
    the ``100.0 *`` is load-bearing (Ruling 10) and lives in exactly one place.
    """
    return composite_fired(corpus, band_pp=100.0 * tau)


# ============================================================================
# Report-only numerics
# ============================================================================


def wilson_ci(k: int, n: int, *, z: float = _Z95) -> tuple[float, float]:
    """Wilson score interval — the report-side binomial CI §3.3/§3.6 attach to
    every measured rate. An empty family returns the vacuous ``(0, 1)`` rather
    than a fabricated point."""
    if n <= 0:
        return (0.0, 1.0)
    p = k / n
    denom = 1.0 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def _quantile(values: Sequence[float], p: float) -> float:
    """The pinned floor-index convention ``a9_stats.q90`` uses, generalized to
    an arbitrary ``p`` so the density estimate below straddles q90 with the same
    convention it is a density AT."""
    ordered = sorted(values)
    idx = min(len(ordered) - 1, math.floor(p * len(ordered)))
    return ordered[idx]


def ecdf_density_at_q90(boots: Sequence[float]) -> float | None:
    """The §3.1 anchor check: the REALIZED density of the bootstrap ECDF at its
    own q90, estimated by the central difference ``0.10 / (q95 - q85)``.

    Returns ``None`` — never a fabricated number — when the two quantiles
    coincide (a degenerate bootstrap, e.g. a single-trajectory arm), which is
    unmeasurable rather than infinite.
    """
    if len(boots) < 2:
        return None
    span = _quantile(boots, 0.95) - _quantile(boots, 0.85)
    if span <= 0.0:
        return None
    return 0.10 / span


def finite_or_none(v: float) -> float | None:
    """Map a non-finite float to ``None``.

    ``cross_stream_class_corr`` returns NaN when a correlation is undefined
    (fewer than two corpora, or zero variance in a series) — that is
    UNMEASURABLE, and an artifact of record must say so in a way a strict JSON
    reader can consume. ``json.dumps`` would otherwise emit a bare ``NaN``
    token, which is not JSON and which any non-Python reader rejects.
    """
    return None if not math.isfinite(v) else v


def summarize(values: Sequence[float]) -> dict[str, float | None]:
    if not values:
        return {"n": 0, "mean": None, "p50": None, "p90": None, "p95": None, "max": None}
    return {
        "n": len(values),
        "mean": sum(values) / len(values),
        "p50": _quantile(values, 0.50),
        "p90": _quantile(values, 0.90),
        "p95": _quantile(values, 0.95),
        "max": max(values),
    }


def block_icc(corpus: A7Corpus) -> dict[str, Any]:
    """§6.3 / §8(5): the realized block-grain ICC of the ``ineligible``
    indicator, plus its design effect.

    Grouping is ``(stream, world_block_id)`` — a block WITHIN a stream, 20 slots
    — because that is the grain at which the forensic reported ICC 0.6611 with
    design effect 13.56 at m = 20. The class is ``ineligible`` because §2.2's
    clustering argument is about ``ineligible_tail_floor`` being a world
    property. Report-only: nothing reads this.

    A negative ICC is returned as measured (it is the honest one-way ANOVA
    answer when between-block variance is nil), never clamped.
    """
    groups: dict[tuple[str, str], list[int]] = {}
    for row in corpus.rows:
        key = (row["stream"], row["world_block_id"])
        groups.setdefault(key, []).append(1 if _cls(row["status"]) == "ineligible" else 0)
    sizes = [len(g) for g in groups.values()]
    k = len(groups)
    n = sum(sizes)
    if k < 2 or n == 0:
        return {"icc": None, "design_effect": None, "m": None, "class": "ineligible", "k": k}
    m = n / k
    grand = sum(sum(g) for g in groups.values()) / n
    ss_between = sum(len(g) * (sum(g) / len(g) - grand) ** 2 for g in groups.values())
    ss_within = sum(sum((v - sum(g) / len(g)) ** 2 for v in g) for g in groups.values())
    df_within = n - k
    if df_within <= 0:
        return {"icc": None, "design_effect": None, "m": m, "class": "ineligible", "k": k}
    ms_between = ss_between / (k - 1)
    ms_within = ss_within / df_within
    denom = ms_between + (m - 1) * ms_within
    if denom <= 0:
        return {"icc": None, "design_effect": None, "m": m, "class": "ineligible", "k": k}
    icc = (ms_between - ms_within) / denom
    return {
        "icc": icc,
        "design_effect": 1.0 + (m - 1) * icc,
        "m": m,
        "class": "ineligible",
        "k": k,
    }


# ============================================================================
# §7.5 parameter set
# ============================================================================


def parameter_set(ov: _TestOverrides) -> dict[str, Any]:
    """The §7.5 parameter set, whose canonical-JSON sha is the attempt identity.

    Constituents are exactly what §7.5 enumerates: every §4.1 table value, all
    §4.3 seeds and the index allocation, ``Δ_detect``, the ``FF_gate``
    acceptance interval, and the POW floor. The **binding cell is excluded** —
    it is an output of the derivation (``a9_artifacts.parameter_set_sha``
    enforces that independently).

    Four entries go BEYOND that enumeration, covering three
    verdict-affecting implementation choices §7.5's list does not name:

    * ``drift_bernoulli_key_recipe`` — the H₁/H₁′ per-slot substitution key
      (``a9_seam._C4NuisanceDriftGenerator._normal_proposal``). It selects
      WHICH slots are dosed, hence the realized between-half gap, hence POW.
    * ``drift_eligible_redraw_key_recipe`` + ``max_drift_redraws`` — the
      eligible-forcing redraw stream and its bound
      (``a9_seam._eligible_proposal`` / ``_MAX_DRIFT_REDRAWS``). A different
      bound is a different instrument: it changes which slots reach
      ``A9DriftRefusal`` instead of a forced-eligible substitution.
    * ``tau_min_argmax_tie_rule`` — ``a9_stats.derive_tau``'s pinned tie-break
      toward the LARGER cell. On an exact tie it picks which nuisance cell the
      whole §3.3 H₀ family is dosed at. (Named for the argmax, not for its
      output: §7.5 excludes the token ``binding_cell`` from the parameter set.)

    Adding them makes attempt identity STRICTLY stricter — the sha can only
    refuse re-runs it used to accept, never accept ones it used to refuse — so
    it cannot launder a parameter change past §7.5. The two key templates are
    copied verbatim from ``a9_seam.py`` as TEMPLATES (placeholders intact),
    never as a rendered per-slot instance, so the recorded value is a property
    of the recipe rather than of one arbitrary slot.
    """
    return {
        "statistic": "family_wise_d_max_over_18_stream_class_pairs",
        "cluster_unit": "trajectory",
        "split_rule": "even_odd_collection_index_parity",
        "confidence_level_one_sided": 0.90,
        "b_resamples": ov.b_resamples,
        "corpus_geometry": {
            "k_pairs": ov.k_pairs,
            "h_blocks": ov.h_blocks,
            "slots_per_block": ov.slots_per_block,
            "n_rounds": ov.n_rounds,
        },
        "r0": ov.r0,
        "r1": ov.r1,
        "r1_prime": ov.r1_prime,
        "nuisance_centres": {
            "p_abstain": NUISANCE_CENTRES.p_abstain,
            "p_error": NUISANCE_CENTRES.p_error,
            "p_dup": NUISANCE_CENTRES.p_dup,
            "p_invalid": NUISANCE_CENTRES.p_invalid,
        },
        "nuisance_cells": list(NUISANCE_CELLS),
        "nuisance_aggregation": "max_over_cells",
        "tau_max": TAU_MAX,
        "validity_band": list(VALIDITY_BAND),
        "ff_gate_interval": list(FF_GATE_INTERVAL),
        "delta_detect": DELTA_DETECT,
        "drift_stream": DRIFT_STREAM,
        "drift_bernoulli_key_recipe": (
            "a9-drift|{corpus_seed}|{stream}|{rnd}|{cidx}|{block}|{slot}"
        ),
        "drift_eligible_redraw_key_recipe": (
            "a9-drift-redraw|{corpus_seed}|{stream}|{rnd}|{cidx}|{block}|{slot}|{k}"
        ),
        "max_drift_redraws": _MAX_DRIFT_REDRAWS,
        "pow_floor": POW_FLOOR,
        "rounding": "ceil_3dp",
        # named for the ARGMAX rather than for its output: §7.5 forbids the
        # token "binding_cell" anywhere in the parameter set (the cell is a
        # derivation output), and a key merely CONTAINING that token would make
        # every textual reading of that rule ambiguous even though the
        # structural guard in `parameter_set_sha` matches whole keys only
        "tau_min_argmax_tie_rule": "larger",
        "master_seed": A9_MASTER_SEED,
        "seed_recipe": "sha256('a9-c4|{master_seed}|{r}')[:8] % 2**32",
        "bootstrap_seed_recipe": "sha256('a9-c4-bootstrap|{master_seed}')[:8] % 2**32",
        "index_allocation": {
            "derivation": DERIVATION_INDEX,
            "sacrificial": SACRIFICIAL_INDEX,
            "h0": [H0_START, H0_START + ov.r0 - 1],
            "h1": [H1_START, H1_START + ov.r1 - 1],
            "h1_prime": [H1_PRIME_START, H1_PRIME_START + ov.r1_prime - 1],
        },
        "feasibility_ceiling_hours": FEASIBILITY_CEILING_HOURS,
        "eps_pp": EPS_PP,
    }


def exit_code_for(v: str) -> int:
    """§6.2 exit contract. Unknown verdicts raise rather than defaulting — a
    verdict this driver cannot map must never be rendered as a clean run."""
    if v not in _EXIT_CODES:
        raise ValueError(f"no exit code for verdict {v!r}")
    return _EXIT_CODES[v]


def feasibility_record(
    *,
    probe_seconds: float,
    n_corpora: int,
    n_corpora_actual: int,
    workers: int = 1,
    workers_declared: int | None = None,
    workers_available: int | None = None,
    serial_island: int = 0,
    contingency: float = 1.0,
    probe_corpora: int = 0,
    ceiling_hours: float = FEASIBILITY_CEILING_HOURS,
    amendment: str | None = None,
) -> dict[str, Any]:
    """§6.1.6: time ONE full corpus, project across the worst-case count, and
    refuse above the ceiling. The resolution to a refusal is a signed amendment
    raising the budget — never a silent reduction of R₀/R₁/R₁′, which is why
    this function still has no scale knob.

    ``n_corpora`` is the GATING count — §6.1.6's registered ``1 + 1 + 2R₀ + R₁ +
    R₁′`` without Amendment 1, its §2.3 correction to ``len(NUISANCE_CELLS) + 1 +
    2R₀ + R₁ + R₁′`` with it (see :func:`gating_corpus_count`).
    ``n_corpora_actual`` is the generation plan's own worst case, recorded beside
    it in both regimes so a reader can always see both numbers.

    The projection is Amendment 1 §2.2's, and its shape is load-bearing::

        wall = ((N_gen - S)/W + S) x contingency x t_corpus

    ``S`` is the serial island — the derivation's three nuisance cells, which run
    sequentially on the single §4.3-registered bootstrap stream and can never be
    divided by ``W``. Dividing the WHOLE count by ``W`` would under-project (it
    would price the island as parallel), and under-projection is the one
    direction a feasibility gate must never fail in. At the defaults (``W = 1``,
    ``S = 0``, ``contingency = 1.0``) this reduces EXACTLY to the pre-amendment
    ``probe_seconds x n_corpora / 3600``, which is what makes a W=1 run
    byte-identical to a pre-amendment one.

    The ceiling gates this PROJECTION and nothing else: there is no runtime kill,
    and the realized wall clock is recorded after the fact
    (``wall_seconds_elapsed`` in the manifest metadata).
    """
    poolable = max(0, n_corpora - serial_island)
    study_hours = (poolable / workers + serial_island) * contingency * probe_seconds / 3600.0
    # The §2.1 byte-identity gate's own corpora are WALL CLOCK the registered
    # formula does not price, and under-projection is the one direction a
    # feasibility gate must never fail in. They are added as a SEPARATE term
    # rather than folded into N_gen, so the registered formula is still computed
    # as registered and both numbers are legible in the artifact. Priced as
    # fully SERIAL even though half of them run in the pool — being stricter
    # than the registered formula is the allowed direction.
    if workers_declared is None:
        if workers > 1:
            # workers_declared is a load-bearing disclosure field: defaulting
            # it to the EFFECTIVE W would erase a shortfall from the record
            # (GLM F26). Unambiguous only at W=1.
            raise ValueError("feasibility_record: workers_declared is required when workers > 1")
        workers_declared = workers
    identity_probe_hours = probe_corpora * contingency * probe_seconds / 3600.0
    projected_hours = study_hours + identity_probe_hours
    rec = {
        "probe_seconds": probe_seconds,
        "n_corpora_worst_case": n_corpora,
        "n_corpora_actual_worst_case": n_corpora_actual,
        "workers": workers,
        "workers_declared": workers_declared,
        "workers_available": workers_available,
        "serial_island_corpora": serial_island,
        "contingency": contingency,
        "study_projected_hours": study_hours,
        "identity_probe_corpora": probe_corpora,
        "identity_probe_projected_hours": identity_probe_hours,
        "projected_hours": projected_hours,
        "ceiling_hours": ceiling_hours,
        "amendment": amendment,
    }
    if projected_hours > ceiling_hours:
        shortfall = ""
        if workers_declared is not None and workers_declared > workers:
            shortfall = (
                f" This is a RE-PROJECTION at the EFFECTIVE W={workers}, not at the declared "
                f"W={workers_declared}: this host offers {workers_available} concurrent "
                "workers, and Amendment 1 §2.1 registers parallelism the machine can actually "
                "provide, not a declaration it cannot honour."
            )
        # only spell out the two terms when there ARE two: "= 4324.00 h =
        # 4324.00 h" reads like a defect to the operator diagnosing the refusal
        total = (
            f"{study_hours:.2f} h + {probe_corpora} identity-probe corpora "
            f"({identity_probe_hours:.2f} h) = {projected_hours:.2f} h"
            if probe_corpora
            else f"{projected_hours:.2f} h"
        )
        raise StructuralRefusal(
            f"feasibility: ({poolable}/{workers} + {serial_island}) corpora x {contingency} x "
            f"{probe_seconds:.3f}s = {total} "
            f"exceeds the {ceiling_hours} h "
            f"ceiling (§6.1.6 / A9-Q3"
            + (f", as amended by {amendment}" if amendment else "")
            + ") — the resolution is a signed amendment, never a smaller study."
            + shortfall,
            precondition="feasibility_probe",
        )
    return rec


# ============================================================================
# §2.7 corpus runner
# ============================================================================


def assert_error_rows_are_modeled(corpus: A7Corpus, *, index: int, cell: float) -> None:
    """Every ERROR-status row must be §2.4's INJECTED error and nothing else.

    Defence-in-depth behind :class:`SeamIdentityError`'s ``InstrumentRefusal``
    base, and the POSITIVE half of the same argument: the frozen collector's
    per-slot ladder ends in ``except Exception -> ERROR row``, so ANY
    unmodeled defect on the proposal path (a seam bug, an environment
    failure, a drifted frozen surface) is silently rendered as data — a code
    bug scored as science, which §7.5 forbids. The collector stamps
    ``"error: {ExcName}: {msg}"`` into ``invalid_text``, so the modeled class
    is checkable by name; anything else refuses the whole corpus.

    Matched as the frozen PREFIX ``"error: {MODELED_ERROR_SIGNATURE}: "``,
    never by containment. The collector truncates its rendering at 200
    characters, so the class name and its trailing ``": "`` always survive —
    while a containment test would also accept a DIFFERENT class whose name
    merely embeds the modeled one (``A9InjectedErrorSomethingElse``), or an
    unmodeled exception whose message happens to quote it.
    """
    wanted = f"error: {MODELED_ERROR_SIGNATURE}: "
    for row in corpus.rows:
        if row.get("status") != SlotStatus.ERROR.value:
            continue
        text = row.get("invalid_text") or ""
        if not text.startswith(wanted):
            raise StructuralRefusal(
                f"corpus r={index} cell={cell}: ERROR row at "
                f"{row.get('stream')}/{row.get('collection_index')}/{row.get('block')}/"
                f"{row.get('slot')} is not the modeled {MODELED_ERROR_SIGNATURE} injection — "
                f"invalid_text={text!r}. §7.5: an unmodeled pipeline defect rendered as an "
                "ERROR data row would be scored as a scientific verdict",
                precondition="unmodeled_error_row",
            )


def _row_sort_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """The canonical row ordering, defined ONCE.

    :func:`make_corpus` writes its snapshot in this order,
    :func:`corpus_digest` hashes in it, and Amendment 3's
    :func:`canonical_content_bytes` canonicalizes in it — so the byte-identity
    gate cannot drift from the thing it certifies by three sort keys growing
    apart.
    """
    return (row["stream"], row["round"], row["collection_index"], row["block"], row["slot"])


def make_corpus(
    *,
    index: int,
    cell: float,
    drift: DriftSpec | None,
    ov: _TestOverrides,
    geom: Any,
    base_batch: Any,
    persist_dir: Path | None = None,
) -> A7Corpus:
    """One full-geometry C4 corpus at the round cap, through the FROZEN
    collection path with only the generator argument substituted.

    The ledger lives in a throwaway directory that is deleted afterwards unless
    ``persist_dir`` is given (§4.3's r=0 and r=1001 are the only corpora kept).
    A fresh generator factory is built per round because ``collect_a7_round``'s
    factory callback carries no round argument (Ruling 1).

    The snapshot is written and re-read through the STRICT ``A7Corpus.load``
    with ``expected_rounds`` pinned — §2.7's round-trip. A corpus the frozen
    loader refuses is a structural refusal, never a calibration datum.
    """
    corpus_seed = seed_for(index)
    rates = NUISANCE_CENTRES.scaled(cell)
    keep = persist_dir is not None
    work = Path(persist_dir) if persist_dir is not None else Path(tempfile.mkdtemp(prefix="a9c4-"))
    work.mkdir(parents=True, exist_ok=True)
    ledger_path = work / "corpus.jsonl"
    snapshot_path = work / "corpus_snapshot.jsonl"
    # no partial resume: a persisted corpus from an interrupted attempt is
    # discarded and regenerated whole (the seed protocol makes it identical)
    ledger_path.unlink(missing_ok=True)
    snapshot_path.unlink(missing_ok=True)
    cc = A7CollectionConfig(
        master_seed=corpus_seed,
        k_pairs=ov.k_pairs,
        h_blocks=ov.h_blocks,
        slots_per_block=ov.slots_per_block,
        model_id=_MODEL_ID,
        instrument_sha=_driver_sha()[:16],
        ledger_path=ledger_path,
    )

    def batch_builder(seed: int) -> Any:
        return incumbent_generated(base_batch, seed=seed)

    try:
        for rnd in range(ov.n_rounds):
            factory = make_c4_generator_factory(
                geom,
                corpus_seed=corpus_seed,
                rnd=rnd,
                rates=rates,
                drift=drift,
                slots_per_block=ov.slots_per_block,
                h_blocks=ov.h_blocks,
            )
            collect_a7_round(rnd, cc, batch_builder=batch_builder, generator_factory=factory)
        rows = A7CorpusLedger(ledger_path).load()
        ordered = sorted(rows.values(), key=_row_sort_key)
        snapshot_path.write_text("".join(json.dumps(r) + "\n" for r in ordered), encoding="utf-8")
        corpus = A7Corpus.load(
            str(snapshot_path),
            k_pairs=ov.k_pairs,
            h_blocks=ov.h_blocks,
            slots_per_block=ov.slots_per_block,
            expected_rounds=ov.n_rounds,
        )
        assert_error_rows_are_modeled(corpus, index=index, cell=cell)
        return corpus
    except InstrumentRefusal as exc:
        # A9DriftRefusal and every frozen-collector refusal land here: a
        # refusal aborts the round loudly and must never become a data row.
        raise StructuralRefusal(
            f"corpus r={index} cell={cell}: instrument refusal — {exc}",
            precondition="corpus_generation",
        ) from exc
    except Exception as exc:  # noqa: BLE001 — loader/IO defects are structural
        if isinstance(exc, StructuralRefusal):
            raise
        raise StructuralRefusal(
            f"corpus r={index} cell={cell}: {type(exc).__name__}: {exc}",
            precondition="corpus_generation",
        ) from exc
    finally:
        if not keep:
            shutil.rmtree(work, ignore_errors=True)


_DRIVER_SHA: str | None = None


def _driver_sha() -> str:
    global _DRIVER_SHA
    if _DRIVER_SHA is None:
        _DRIVER_SHA = sha256_file(Path(__file__).resolve())
    return _DRIVER_SHA


def _driver_sha_uncached() -> str:
    """Re-hash this file from disk, ignoring the cache.

    Amendment 3 §6 refuses to seal a baseline if the driver moved DURING the
    ~7.4 h recording — the 2026-09-05 19:11:57 event, where a ``git pull``
    landed under a running process. :func:`_driver_sha` cannot witness that: it
    caches, so calling it at the start and at the end returns the same string by
    construction and the check would be vacuous. Resolves ``__file__`` exactly
    as the cached twin does, so the two hash the same file.
    """
    return sha256_file(Path(__file__).resolve())


_A9_MODULE_SHAS: dict[str, str] | None = None


def _a9_module_shas() -> dict[str, str]:
    """sha256 of every :data:`A9_COMPUTING_MODULES` file, resolved through its
    own imported ``__file__`` — the same imported-bytes discipline
    :func:`_assert_imported_bytes` uses for the frozen A7 surfaces, applied to
    the modules that carry it. Only ``_driver_sha`` rode the manifest before;
    the seam generator, the stats, and the artifact sealer did not, so an
    artifact could not say what computed IT.

    Keyed by the path relative to :func:`repo_root`, matching the convention
    ``frozen_surface_sha256`` already uses — falling back to the absolute path
    for the (untested-in-tree) case of a module resolving from outside the
    repo, so that oddity is visible in the artifact rather than swallowed by
    a ``ValueError``. Cached: nothing under ``sibyl.research.rsi_experiment``
    is reloaded mid-process, so re-hashing it per attempt buys nothing.
    """
    global _A9_MODULE_SHAS
    if _A9_MODULE_SHAS is None:
        _A9_MODULE_SHAS = _a9_module_shas_uncached()
    return _A9_MODULE_SHAS


def _a9_module_shas_uncached() -> dict[str, str]:
    """:func:`_a9_module_shas` without the cache — the same loop, no global.

    The cached reader's whole justification ("nothing under
    ``sibyl.research.rsi_experiment`` is reloaded mid-process") is a statement
    about IMPORTS, not about the bytes on disk, and Amendment 3 §6's mid-record
    check is about the bytes on disk. Called twice around a recording, the
    cached reader can never differ from itself; this one can.
    """
    root = repo_root()
    out: dict[str, str] = {}
    for name in A9_COMPUTING_MODULES:
        mod = importlib.import_module(name)
        loaded = getattr(mod, "__file__", None)
        if loaded is None:  # pragma: no cover - unreachable for a file-backed module
            continue
        path = Path(loaded).resolve()
        try:
            key = path.relative_to(root).as_posix()
        except ValueError:
            key = str(path)
        out[key] = sha256_file(path)
    return out


# ============================================================================
# Per-corpus reduction + families
# ============================================================================


def reduce_corpus(
    corpus: A7Corpus, *, tau: float, index: int, family: str, cell: float
) -> dict[str, Any]:
    """Everything A9 keeps from one corpus. The corpus itself is released
    immediately afterwards — 1,000 full corpora cannot be held in memory, and
    every registered quantity is a reduction."""
    seam = seam_round_trip(corpus, index=index, family=family, cell=cell)
    rates = parity_rates(corpus)
    return {
        "index": index,
        "cell": cell,
        "d_max": seam["d_max"],
        "fired": seam["d_max"] > tau,
        "seam": seam,
        "icc": block_icc(corpus),
        "rates": rates,
        "d_values": d_values(rates),
        "monotone_fired": monotone_null_fired(corpus),
        "composite_fired": composite_fired_at(corpus, tau=tau),
    }


# ============================================================================
# Amendment 1 §2.1 — one corpus per task, W workers, index-ordered reassembly
# ============================================================================


@dataclass(frozen=True)
class _CorpusTask:
    """ONE corpus's worth of work: generate it, reduce it, release it.

    Amendment 1 §2.1 registers parallelism at exactly this grain — "one corpus
    per task" — and the task carries only PLAIN DATA so it can cross a process
    boundary unchanged. Everything that varies per corpus is here; everything
    shared (the geometry, the batch, the collection geometry) is in the
    :class:`_WorkerContext` a worker is initialized with ONCE.

    ``tau_hat_b > 0`` asks the worker to also compute the §6.3 τ̂-spread
    diagnostic for this corpus. It is done IN the worker because the alternative
    is shipping a full 11,520-row corpus back to the parent for a report-only
    number, and the diagnostic's RNG is a per-corpus derived stream
    (``_diagnostic_seed("tau-hat", r)``) so where it runs cannot change it.
    """

    index: int
    cell: float
    family: str
    tau: float
    drift: DriftSpec | None = None
    tau_hat_b: int = 0
    #: Amendment 1 §2.1's byte-identity probe: also return this corpus's
    #: :func:`corpus_digest`. Set only by :func:`identity_probe_plan`; an
    #: analysis-family task never carries it, so the ~11,520-row hash is paid
    #: exactly six times per parallel attempt and never 3,200 times.
    digest: bool = False
    #: Amendment 3 §5.1's comparison subject: also return this corpus's
    #: :func:`canonical_content_bytes`, its row count, its distinct
    #: ``instrument_sha`` values and its ``ts`` bounds. Set only by
    #: :func:`identity_probe_plan` under Amendment 3; False everywhere else, so
    #: an unamended attempt ships exactly the record it always shipped.
    content_bytes: bool = False


@dataclass(frozen=True)
class _WorkerContext:
    """The shared, read-only inputs a corpus generation needs, as plain data.

    The four collection-geometry integers rather than the whole
    :class:`_TestOverrides`, because that dataclass carries CALLABLES
    (``geometry_loader``, ``clock``) which a test supplies as lambdas and which
    are not picklable — and because those four are provably the only fields
    :func:`make_corpus` reads. Rebuilding a ``_TestOverrides`` from them inside
    the worker keeps the call site identical to the serial one.

    ``geom`` and ``base_batch`` are never mutated by the generation path
    (``incumbent_generated`` returns a new batch; the gate only reads), so
    shipping one copy per worker is safe as well as cheap.
    """

    k_pairs: int
    h_blocks: int
    slots_per_block: int
    n_rounds: int
    geom: Any
    base_batch: Any

    def overrides(self) -> _TestOverrides:
        return _TestOverrides(
            k_pairs=self.k_pairs,
            h_blocks=self.h_blocks,
            slots_per_block=self.slots_per_block,
            n_rounds=self.n_rounds,
        )


#: A runner turns a task list into the matching record list, IN TASK ORDER.
_TaskRunner = Callable[[Sequence[_CorpusTask]], list[dict[str, Any]]]


def reduce_task(task: _CorpusTask, corpus: A7Corpus) -> dict[str, Any]:
    """The per-corpus reduction a task owns, wherever it runs.

    The §2.6 seam round-trip runs HERE — inside the worker, on the corpus that
    worker generated — so a seam violation refuses at the corpus that produced
    it rather than being deferred to a parent that no longer holds the corpus.

    ``worker_pid`` rides the record so the parent can count the OS processes
    that actually returned work (Amendment 1 §2.1 records realized concurrency
    beside the declared ``W``: "provisioned 16 workers" is a claim about the
    machine, not about the flag). It reaches no sealed artifact — every §6.3
    writer reads named keys off these records, never the whole dict.
    """
    rec = reduce_corpus(corpus, tau=task.tau, index=task.index, family=task.family, cell=task.cell)
    if task.tau_hat_b > 0:
        rng = random.Random(_diagnostic_seed("tau-hat", task.index))
        boots = stratified_cluster_bootstrap(corpus, b=task.tau_hat_b, rng=rng)
        # the same ceil-after-float-dust class `a9_stats.derive_tau` de-dusts:
        # report-only here, but it is the SAME quantity read off the same
        # artifact, so it must be quantized the same way or the spread
        # diagnostic disagrees with the τ it is a spread AROUND
        rec["tau_hat"] = math.ceil(_dedust(q90(boots)) * 1000) / 1000
    if task.digest:
        rec["digest"] = corpus_digest(corpus)
    if task.content_bytes:
        # RETURNED, never raised. `StructuralRefusal.__init__` takes
        # keyword-only arguments, and an exception with keyword-only init args
        # is not guaranteed to survive the pickle round trip a pool uses to
        # ship a worker failure home — the refusal would arrive as an
        # unpickling error and be sealed as `corpus_generation`, blaming the
        # generator for a schema fault. The parent re-raises it verbatim.
        try:
            rec["content_bytes"] = canonical_content_bytes(
                corpus.rows,
                where=f"fresh {task.family} r={task.index} cell={task.cell}",
            )
        except StructuralRefusal as exc:
            rec["content_bytes"] = None
            rec["content_error"] = str(exc)
        rec["row_count"] = len(corpus.rows)
        rec["instrument_shas"] = sorted(corpus.instrument_shas())
        rec["ts_min"], rec["ts_max"] = _row_ts_bounds(corpus.rows)
    rec["worker_pid"] = os.getpid()
    return rec


def _take_worker_pid(rec: dict[str, Any], observed: set[int]) -> dict[str, Any]:
    """Move ``worker_pid`` out of the record and into the runner's tally.

    The pid has to ride the record to cross a process boundary at all, but no
    §6.3 writer should be one new key away from leaking an execution detail into
    an artifact of record. So it leaves the runner in the tally and never in the
    record: after this, a record simply has no pid to leak.
    """
    pid = rec.pop("worker_pid", None)
    if pid is not None:
        observed.add(int(pid))
    return rec


def serial_task_runner(
    make: Callable[..., A7Corpus], *, observed_pids: set[int] | None = None
) -> _TaskRunner:
    """The W=1 runner: generate and reduce each task in the calling process, in
    task order, through the caller's own ``make``.

    This is the REGRESSION BASELINE. It goes through the injected ``make``
    closure rather than :func:`make_corpus` directly, so the persist-dir policy,
    the ``_TestOverrides`` instance and every monkeypatchable seam are exactly
    what they were before Amendment 1 — a W=1 run is not a special case of the
    parallel path, it is the original path.
    """

    observed = observed_pids if observed_pids is not None else set()

    def run(tasks: Sequence[_CorpusTask]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for task in tasks:
            corpus = make(task.index, cell=task.cell, drift=task.drift)
            out.append(_take_worker_pid(reduce_task(task, corpus), observed))
            del corpus
        return out

    return run


_WORKER_CONTEXT: _WorkerContext | None = None


def _worker_init(ctx: _WorkerContext) -> None:
    """Pool-worker initializer: pin the thread pools and stash the context.

    ``OMP_NUM_THREADS=1`` is also exported by the PARENT for the duration of the
    parallel phase (:func:`_parallel_environment`), because a spawned child
    imports numpy while UNPICKLING these very initargs — before this function's
    body runs — and BLAS reads the variable at import. Setting it here too costs
    nothing and documents the intent at the place a reader looks for it.
    """
    global _WORKER_CONTEXT
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    _WORKER_CONTEXT = ctx


def _worker_task(task: _CorpusTask) -> dict[str, Any]:
    """The pool entry point. Generates into the worker's OWN ``mkdtemp`` ledger
    (``persist_dir=None``, so :func:`make_corpus` allocates and removes one) and
    returns a plain record dict.

    A worker writes NO shared artifact — not the manifest, not a persisted
    corpus, not a sealed json. The only two persisted corpora (§4.3's r=0 and
    r=1001) are generated in the parent's serial islands and never reach a task.
    """
    ctx = _WORKER_CONTEXT
    if ctx is None:  # pragma: no cover - the initializer always runs first
        raise StructuralRefusal(
            "parallel worker started without a context — the pool initializer did not run",
            precondition="corpus_generation",
        )
    corpus = make_corpus(
        index=task.index,
        cell=task.cell,
        drift=task.drift,
        ov=ctx.overrides(),
        geom=ctx.geom,
        base_batch=ctx.base_batch,
    )
    try:
        return reduce_task(task, corpus)
    finally:
        del corpus


@contextlib.contextmanager
def _parallel_environment() -> Iterator[None]:
    """Make the parent's environment safe for spawned workers, then restore it.

    Two mutations, both reverted on exit:

    * ``OMP_NUM_THREADS=1`` — the work is scalar-Python-bound, so BLAS
      oversubscription (W processes x N threads) buys nothing and adds
      contention. A spawned child inherits ``os.environ``, and it imports numpy
      while unpickling its initargs, so the variable has to be set in the PARENT
      to be in place early enough.
    * this script's own directory on ``sys.path`` — ``spawn`` re-imports the
      module that defines the submitted callable BY NAME, and this driver is a
      ``scripts/`` file that tests load by path. ``multiprocessing`` copies the
      parent's ``sys.path`` into every child, so adding the directory here is
      what makes ``rsi_a9_c4`` importable there. Appended, never prepended, so
      nothing in ``scripts/`` can shadow an installed module.
    """
    scripts_dir = str(Path(__file__).resolve().parent)
    added_path = scripts_dir not in sys.path
    prior_omp = os.environ.get("OMP_NUM_THREADS")
    if added_path:
        sys.path.append(scripts_dir)
    os.environ["OMP_NUM_THREADS"] = "1"
    try:
        yield
    finally:
        if added_path and scripts_dir in sys.path:
            sys.path.remove(scripts_dir)
        if prior_omp is None:
            os.environ.pop("OMP_NUM_THREADS", None)
        else:
            os.environ["OMP_NUM_THREADS"] = prior_omp


def _new_executor(workers: int, ctx: _WorkerContext) -> Executor:
    """The pool. A named seam so a test can substitute a completion-order
    scrambler and prove the reassembly is ordered by INDEX, not by arrival.

    ``spawn`` rather than ``fork``: a forked child inherits the parent's whole
    address space including any partially-initialized module state, and this
    parent has already imported scipy, numpy and the frozen instrument. Spawn
    costs a fresh interpreter per worker and buys a worker whose imported bytes
    are the ones the freeze tripwire verified.
    """
    return ProcessPoolExecutor(
        max_workers=workers,
        mp_context=multiprocessing.get_context("spawn"),
        initializer=_worker_init,
        initargs=(ctx,),
    )


def parallel_task_runner(
    ctx: _WorkerContext, workers: int, *, observed_pids: set[int] | None = None
) -> _TaskRunner:
    """The W>1 runner: one corpus per pool task, records reassembled in TASK
    order regardless of completion order.

    A FRESH ProcessPoolExecutor is constructed per run() call (gate + each
    family) — pool reuse across families was considered and REJECTED: a shared
    pool would couple one family's worker failures to the next family's
    scheduling, and 4 spawns x W interpreter births are negligible against
    3,200 x 74-minute corpora (GLM F26).

    Two properties are structural rather than hoped for:

    * **Order.** Results are collected into a position-keyed dict and read back
      in sorted position order. The task list is built in index order, so this
      is index order — which the §3.3 discordant-pair count REQUIRES, because it
      zips the binding-cell and 1.0× records POSITIONALLY. (Position-keyed, not
      index-keyed: H₀ submits the same index twice, once per dose, so an
      index-keyed dict would collide and silently drop half the family.)
    * **Failure.** Futures are awaited in that same order, so the failure that
      wins is the LOWEST-POSITION one — exactly the one a serial run would have
      hit first. Awaiting by completion instead would make the sealed refusal
      message depend on scheduling. Remaining futures are cancelled immediately.

    One consequence worth stating because it is visible in the wall clock: a
    refusal at position k cancels only the futures that have not STARTED. The
    executor's ``__exit__`` then waits for the up-to-``W`` corpora already in
    flight before the refusal is sealed, so a parallel refusal can take one
    corpus-generation longer to appear than a serial one. Nothing those in-flight
    corpora produce is read or recorded.
    """

    observed = observed_pids if observed_pids is not None else set()

    def run(tasks: Sequence[_CorpusTask]) -> list[dict[str, Any]]:
        ordered = list(tasks)
        results: dict[int, dict[str, Any]] = {}
        try:
            with _parallel_environment(), _new_executor(workers, ctx) as ex:
                futures: list[Future[dict[str, Any]]] = [
                    ex.submit(_worker_task, task) for task in ordered
                ]
                for pos, fut in enumerate(futures):
                    try:
                        results[pos] = fut.result()
                    except BaseException:
                        for later in futures[pos + 1 :]:
                            later.cancel()
                        raise
        except StructuralRefusal:
            # a worker's own refusal, sealed exactly as a serial run would
            raise
        except KeyboardInterrupt:
            # the operator interrupting the PARENT is not a scientific outcome
            # and §7.5's no-partial-resume rule leaves nothing to seal
            raise
        except BaseException as exc:
            # Deliberately BaseException and not Exception. CPython's
            # `_process_worker` catches BaseException in the child and ships it
            # back, so a worker `SystemExit` — or anything else off the Exception
            # tree — is re-raised HERE, out of `fut.result()`, and would
            # otherwise escape unsealed and exit 1 with no verdict.json. The pool
            # is part of the instrument; an instrument failure is a refusal.
            raise StructuralRefusal(
                f"corpus generation failed — {type(exc).__name__}: {exc}",
                precondition="corpus_generation",
            ) from exc
        return [_take_worker_pid(results[pos], observed) for pos in sorted(results)]

    return run


def run_task_batch(tasks: Sequence[_CorpusTask], run: _TaskRunner) -> list[dict[str, Any]]:
    """Run a batch and check the runner returned one record per task.

    Deliberately does NOT wrap exceptions. Sealing a stray ``ValueError`` as a
    ``corpus_generation`` refusal is right for the POOL — where a dead child or
    an unpicklable payload really is an instrument failure — and
    :func:`parallel_task_runner` does it there. Doing it HERE would change the
    serial path too: pre-Amendment-1 an unexpected exception inside a family
    reached ``run()``'s wrapper and sealed as ``internal_error``, and a W=1 run
    must stay byte-for-byte the study it was before the amendment, refusal
    taxonomy included. Gating machinery has to be inert when it is not gating.
    """
    records = run(tasks)
    if len(records) != len(tasks):  # pragma: no cover - defensive
        raise StructuralRefusal(
            f"corpus runner returned {len(records)} records for {len(tasks)} tasks",
            precondition="corpus_generation",
        )
    return records


def _assert_task_alignment(
    records: Sequence[dict[str, Any]], tasks: Sequence[_CorpusTask], *, what: str
) -> None:
    """Amendment 1 §2.1's reassembly invariant, ASSERTED on the reassembled
    family rather than trusted from the runner.

    The §3.3 discordant-pair statistic zips the two dose families positionally,
    so a family that came back in completion order would pair corpus r with
    corpus r′ and produce a number that is not the registered one — silently,
    since every value involved is a plausible rate. Cheap check, catastrophic
    failure mode.
    """
    got = [(int(rec["index"]), float(rec["cell"])) for rec in records]
    want = [(task.index, float(task.cell)) for task in tasks]
    if got != want:
        raise StructuralRefusal(
            f"{what} came back out of index order: got {got[:6]}... want {want[:6]}... "
            "— §3.3's discordant-pair count zips the dose families POSITIONALLY, so an "
            "out-of-order family silently pairs the wrong corpora",
            precondition="family_reassembly",
        )


def collect_h0_family(
    indices: Iterable[int],
    *,
    binding_cell: float,
    tau: float,
    run: _TaskRunner,
    b_resamples: int = 0,
    tau_hat_corpora: int = 0,
) -> dict[str, Any]:
    """§3.3. Every index is dosed at the BINDING cell (which gates) and — when
    the binding cell is not 1.0× — re-dosed at the deployed-null 1.0× cell under
    the SAME corpus seed (common random numbers), which gates nothing but is
    the number §7.2's A10 amendment must carry.

    §6.1.6 is explicit that when the binding cell != 1.0× BOTH dose families are
    mandatory: a run that cannot produce ``FF_1.0×`` is a STRUCTURAL_REFUSAL,
    never a silently smaller study. That is why the re-dose is not wrapped in a
    tolerant ``try`` — a failure propagates.

    The family is expressed as a TASK LIST handed to ``run`` (Amendment 1 §2.1,
    one corpus per task) and the tasks are emitted in the order the serial
    driver visited them — binding dose then re-dose, index by index — so the W=1
    runner reproduces the previous order of operations exactly. The two doses
    are then split back out by their submission slot, and BOTH are asserted to
    be in index order before the positional discordant-pair zip.
    """
    idx = list(indices)
    same = binding_cell == 1.0
    tasks: list[_CorpusTask] = []
    slots: list[str] = []
    for i, r in enumerate(idx):
        tasks.append(
            _CorpusTask(
                index=r,
                cell=binding_cell,
                family="h0",
                tau=tau,
                tau_hat_b=b_resamples if (i < tau_hat_corpora and b_resamples > 0) else 0,
            )
        )
        slots.append("binding")
        if not same:
            tasks.append(_CorpusTask(index=r, cell=1.0, family="h0_1.0x", tau=tau))
            slots.append("one_x")
    records = run_task_batch(tasks, run)
    binding_recs = [rec for rec, slot in zip(records, slots, strict=True) if slot == "binding"]
    # when the binding cell IS 1.0x no re-dose was generated, and the 1.0x arm
    # is the SAME record objects — the aliasing the artifact writer reads off
    # `re_dosed` to avoid sealing them twice
    one_x_recs = (
        list(binding_recs)
        if same
        else [rec for rec, slot in zip(records, slots, strict=True) if slot == "one_x"]
    )
    # index AND dose: H0 submits each index twice, so an alignment check that
    # pinned the index alone would accept a family whose binding and 1.0x
    # records had been swapped WITHIN each pair — every index still ascending,
    # every discordant pair inverted.
    binding_tasks = [t for t, slot in zip(tasks, slots, strict=True) if slot == "binding"]
    _assert_task_alignment(binding_recs, binding_tasks, what="the H0 binding-cell family")
    if not same:
        one_x_tasks = [t for t, slot in zip(tasks, slots, strict=True) if slot == "one_x"]
        _assert_task_alignment(one_x_recs, one_x_tasks, what="the H0 1.0x re-dose family")
    if len(one_x_recs) != len(binding_recs):  # pragma: no cover - defensive
        raise StructuralRefusal(
            f"H0 re-dose family is short ({len(one_x_recs)} of {len(binding_recs)}) — "
            "§6.1.6 makes both dose families mandatory",
            precondition="h0_re_dose",
        )
    tau_hats = [rec["tau_hat"] for rec in binding_recs if "tau_hat" in rec]
    n = len(binding_recs)
    k_binding = sum(1 for rec in binding_recs if rec["fired"])
    k_one_x = sum(1 for rec in one_x_recs if rec["fired"])
    binding_only = sum(
        1 for a, b in zip(binding_recs, one_x_recs, strict=True) if a["fired"] and not b["fired"]
    )
    one_x_only = sum(
        1 for a, b in zip(binding_recs, one_x_recs, strict=True) if b["fired"] and not a["fired"]
    )
    return {
        "n_binding": n,
        "n_one_x": len(one_x_recs),
        "binding_cell": binding_cell,
        "ff_gate": (k_binding / n) if n else 0.0,
        "ff_gate_ci": wilson_ci(k_binding, n),
        "ff_one_x": (k_one_x / n) if n else 0.0,
        "ff_one_x_ci": wilson_ci(k_one_x, n),
        "discordant_pairs": {"binding_only": binding_only, "one_x_only": one_x_only},
        "binding": binding_recs,
        "one_x": one_x_recs,
        "tau_hats": tau_hats,
        "re_dosed": not same,
    }


def collect_drift_family(
    indices: Iterable[int],
    *,
    tau: float,
    drift: DriftSpec,
    family: str,
    run: _TaskRunner,
) -> dict[str, Any]:
    """§3.5 (H₁, parity-asymmetric) and §3.6 (H₁′, parity-symmetric). Both are
    pinned at the 1.0× deployed-null cell: POW is the DEPLOYED check's power,
    and τ is the adopted constant regardless of which cell derived it.

    One task per index, reassembled and asserted in index order — the family's
    records key ``c4_power.json``'s ``d_max`` list by corpus index, so an
    out-of-order family would mislabel every entry in it.
    """
    idx = list(indices)
    tasks = [_CorpusTask(index=r, cell=1.0, family=family, tau=tau, drift=drift) for r in idx]
    recs = run_task_batch(tasks, run)
    _assert_task_alignment(recs, tasks, what=f"the {family} family")
    n = len(recs)
    k = sum(1 for rec in recs if rec["fired"])
    return {
        "n": n,
        "rate": (k / n) if n else 0.0,
        "ci": wilson_ci(k, n),
        "records": recs,
        "drift": {"kind": drift.kind, "stream": drift.stream, "delta": drift.delta},
    }


# ============================================================================
# Amendment 1 §2.1 — the byte-identity gate
# ============================================================================


def corpus_digest(corpus: A7Corpus) -> str:
    """sha256 over the corpus's canonical row dump with ``ts`` stripped.

    **PROVENANCE-BEARING BY CONSTRUCTION, and this is the pre-Amendment-3
    comparison.** ``ts`` is the only field stripped, so the digest also hashes
    ``instrument_sha`` — which :func:`make_corpus` stamps as ``_driver_sha()
    [:16]``, a hash of THIS FILE. Any edit to this script therefore moves every
    row's stamp and every digest with zero draws moved, and a gate built on this
    digest refuses whenever the driver was deployed between recording and
    launch. (It said "``ts`` is the ONLY field that legitimately differs
    between two generations of the same corpus" until 2026-09-07; that was
    false whenever the driver had changed, and Attempt 4 refused on exactly it.)
    Amendment 3 replaces the comparison with :func:`canonical_content_bytes`
    over a registered content allowlist; this function is retained unchanged as
    the comparison every attempt run WITHOUT that amendment makes.

    Rows are sorted by :func:`_row_sort_key` — the same ordering
    :func:`make_corpus` writes its snapshot in — so the digest is a property of
    the corpus's CONTENT, not of ledger arrival order.
    """
    h = hashlib.sha256()
    for row in sorted(corpus.rows, key=_row_sort_key):
        payload = {k: v for k, v in row.items() if k != "ts"}
        h.update(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Amendment 3 §2/§3.3 — the registered projection and canonicalization
# ---------------------------------------------------------------------------


def _grid_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """The row's coordinates in the collection grid, for refusal messages. Uses
    ``.get`` because a row that FAILED the schema check is exactly the row whose
    coordinates a reader needs, and it may be missing keys."""
    return tuple(row.get(k) for k in ("stream", "round", "collection_index", "block", "slot"))


def _project_content(row: Mapping[str, Any], *, where: str) -> dict[str, Any]:
    """Amendment 3 §2.3, FAIL-CLOSED: the row's key set must be EXACTLY the 22
    content fields plus the 2 provenance fields, and the projection keeps the
    content fields in registered order.

    There is deliberately no denylist. A field added to the frozen collector
    refuses here rather than being silently swept into the comparison (making
    an unregistered quantity gate a launch) or silently dropped from it (making
    the gate blind to a real content change). Either direction is a change to
    what "byte-identical" means, and §2.3 registers that as an amendment-level
    decision, not an implementation one.
    """
    keys = set(row)
    if keys != _ROW_KEY_SET:
        raise StructuralRefusal(
            f"{where}: row key set != CONTENT_FIELDS ∪ PROVENANCE_FIELDS at grid key "
            f"{_grid_key(row)} — missing {sorted(_ROW_KEY_SET - keys)!r}, "
            f"extra {sorted(keys - _ROW_KEY_SET)!r}. §2.3 is fail-closed: a row schema this "
            "amendment does not register cannot be compared under it",
            precondition="byte_identity",
        )
    return {k: row[k] for k in CONTENT_FIELDS}


def canonical_content_bytes(rows: Sequence[Mapping[str, Any]], *, where: str) -> bytes:
    """Amendment 3 §3.3's canonicalization, named by :data:`CANONICALIZATION_ID`.

    Rows sorted by :func:`_row_sort_key` (the ONE sort key this driver has),
    each projected to :data:`CONTENT_FIELDS`, each serialized with EVERY
    ``json.dumps`` keyword stated explicitly and terminated by a newline.

    Both sides of the §5.1 comparison are produced by this one function from
    rows one loader (``A7Corpus.load``) parsed, so the stored side's on-disk
    encoding — which is ``make_corpus``'s default-separator snapshot, not this
    compact one — never enters the comparison. That asymmetry is why the gate
    never hashes or compares snapshot BYTES.

    ``allow_nan=False`` makes a NaN a refusal rather than a bare ``NaN`` token
    that no strict JSON reader accepts; ``ensure_ascii=True`` is stated rather
    than inherited so a future default change cannot silently move both sides
    of a comparison that claims to be byte identity.
    """
    out: list[bytes] = []
    for row in sorted(rows, key=_row_sort_key):
        payload = _project_content(row, where=where)
        out.append(
            json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
                ensure_ascii=True,
            ).encode("utf-8")
            + b"\n"
        )
    return b"".join(out)


def _first_content_difference(a: bytes, b: bytes) -> str:
    """Name the FIRST place two canonical content dumps disagree — the row's
    grid key and the field, with both values — so a refusal is diagnosable
    without re-running a 7.4 h recording."""
    la, lb = a.split(b"\n"), b.split(b"\n")
    if len(la) != len(lb):
        return f"row-count {len(la) - 1} (baseline) != {len(lb) - 1} (fresh)"
    for i, (x, y) in enumerate(zip(la, lb, strict=True)):
        if x == y:
            continue
        rx, ry = json.loads(x), json.loads(y)
        key = _grid_key(rx)
        for f in sorted(set(rx) | set(ry)):
            if rx.get(f) != ry.get(f):
                return (
                    f"row {i} {key}: field {f!r} baseline={rx.get(f)!r:.80} != "
                    f"fresh={ry.get(f)!r:.80}"
                )
    return "bytes differ but no line differs (impossible; report this)"


def _row_ts_bounds(rows: Sequence[Mapping[str, Any]]) -> tuple[str | None, str | None]:
    """The earliest and latest ``ts`` in a corpus, read off the UNPROJECTED
    rows. Amendment 3 §5.3's wall-clock witness: the projection drops ``ts``
    (it is provenance, not content), so the bounds have to be taken before it.

    ``(None, None)`` when any row lacks the field, which is a schema refusal's
    business — this function never raises, so a diagnostic cannot pre-empt the
    refusal that actually explains the corpus.
    """
    stamps: list[str] = []
    for row in rows:
        value = row.get("ts")
        if not isinstance(value, str):
            return (None, None)
        stamps.append(value)
    if not stamps:
        return (None, None)
    stamps.sort()
    return (stamps[0], stamps[-1])


def _expected_rows(ov: _TestOverrides) -> int:
    """The FULL collection grid's cardinality — the same Cartesian product
    ``A7Corpus._validate`` builds, derived from the registered geometry rather
    than typed as a literal (11,520 at registered scale)."""
    return len(A7_STREAMS) * ov.n_rounds * (2 * ov.k_pairs) * ov.h_blocks * ov.slots_per_block


def identity_probe_plan(
    ov: _TestOverrides, *, content_bytes: bool = False
) -> tuple[list[_CorpusTask], list[_CorpusTask]]:
    """The pinned probe corpora, split into ``(serial_island, poolable)``.

    The serial island is §3.1's FULL three-cell derivation block at ``r = 0``,
    which Amendment 1 §2.1 requires the identity check to cover. Be precise about
    WHAT it proves: the island is generated serially in the baseline and serially
    again in the gate, so its three digests are a serial-vs-serial REPRODUCIBILITY
    check — they certify the island is deterministic across runs, not that it
    survives parallelism, which §2.1 never asks because the island is never
    pooled. The poolable half is one corpus per analysis family
    — H₀'s first index, H₁'s first (parity-asymmetric drift), H₁′'s first
    (parity-symmetric) — so every generator configuration the run will use
    crosses a process boundary at least once before the run commits to 3,200 of
    them.

    ``tau`` is a dummy: the probe compares corpus DIGESTS, and the reduction it
    also performs is exercised for its own sake (a seam refusal in a worker must
    surface here, not 200 hours in) with its numeric output discarded.

    ``content_bytes`` additionally asks each task for its Amendment 3 canonical
    content dump. It defaults False, so the plan an unamended attempt builds is
    the plan it always built; only the A3 recorder and the A3 launch gate set
    it, and an analysis-family task never carries it at any regime.
    """
    serial = [
        _CorpusTask(
            index=DERIVATION_INDEX,
            cell=cell,
            family="derivation",
            tau=0.0,
            digest=True,
            content_bytes=content_bytes,
        )
        for cell in NUISANCE_CELLS
    ]
    poolable = [
        _CorpusTask(
            index=H0_START,
            cell=1.0,
            family="h0",
            tau=0.0,
            digest=True,
            content_bytes=content_bytes,
        ),
        _CorpusTask(
            index=H1_START,
            cell=1.0,
            family="h1",
            tau=0.0,
            drift=DriftSpec(kind="parity_asymmetric", stream=DRIFT_STREAM, delta=DELTA_DETECT),
            digest=True,
            content_bytes=content_bytes,
        ),
        _CorpusTask(
            index=H1_PRIME_START,
            cell=1.0,
            family="h1_prime",
            tau=0.0,
            drift=DriftSpec(kind="parity_symmetric", stream=DRIFT_STREAM, delta=DELTA_DETECT),
            digest=True,
            content_bytes=content_bytes,
        ),
    ]
    return serial, poolable


def identity_probe_corpus_count(ov: _TestOverrides) -> int:
    """How many corpora the §2.1 gate spends. Derived from the plan, never a
    typed literal, so a probe that grew a corpus cannot silently go unpriced in
    the §6.1.6 projection."""
    serial, poolable = identity_probe_plan(ov)
    return len(serial) + len(poolable)


def _probe_stem(index: int, cell: float) -> str:
    """The per-corpus directory and filename stem of the probe plan's six slots.

    ONE definition, used by the recorder's staging closure and by its published
    filenames alike, so a stored file can never be attributed to a directory it
    did not come from. The six plan slots are index-unique except for the
    derivation island's three cells, which the cell disambiguates; the family is
    deliberately absent because the generator closure
    (``make(index, *, cell, drift)``) never sees one.
    """
    return f"r{index}_cell{cell}"


def _probe_slot(task: _CorpusTask, *, serial: bool) -> dict[str, Any]:
    """WHICH corpus a probe position is — the slot identity checked
    positionally, in both the Amendment 1 digest gate and the Amendment 3
    stored-row gate, before anything is compared."""
    return {
        "family": task.family,
        "index": task.index,
        "cell": task.cell,
        "drift": None if task.drift is None else task.drift.kind,
        "serial_island": serial,
    }


def _identity_probe_slots(ov: _TestOverrides) -> list[dict[str, Any]]:
    """The six probe positions' slot identities, in plan order."""
    serial, poolable = identity_probe_plan(ov)
    return [_probe_slot(task, serial=True) for task in serial] + [
        _probe_slot(task, serial=False) for task in poolable
    ]


def _probe_entry(task: _CorpusTask, rec: dict[str, Any], *, serial: bool) -> dict[str, Any]:
    """One comparable row of the identity probe: WHICH corpus, and what was
    measured of it.

    F34: ``content_sha256``/``row_count`` are OMITTED on the pre-Amendment-3
    path rather than written as ``None``. The digest baseline is an artifact the
    pre-amendment regime already defines, and emitting two null keys into it
    changed that artifact's shape under a regime that never asked for them.
    "the unsigned path is what ``2690f293e`` ships" is this amendment's
    load-bearing claim, and F29 blocked its predecessor for exactly this class of
    unconditional change. Under Amendment 3 the keys are present and populated.
    The RAW canonical bytes never appear here: they are megabytes per corpus and
    this row is sealed into artifacts of record.
    """
    entry = {
        **_probe_slot(task, serial=serial),
        "digest": rec["digest"],
    }
    if "content_sha256" in rec or "row_count" in rec:
        entry["content_sha256"] = rec.get("content_sha256")
        entry["row_count"] = rec.get("row_count")
    return entry


def _run_identity_probe_records(
    ov: _TestOverrides,
    *,
    serial_run: _TaskRunner,
    poolable_run: _TaskRunner,
    content_bytes: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Generate the probe corpora and return ``(rows, records)``.

    ``rows`` is the sealed, comparable probe listing :func:`run_identity_probe`
    has always returned. ``records`` is the RAW reduced record per corpus, in
    the same order — serial island first — which the Amendment 3 recorder and
    launch gate need because it is where the canonical content bytes ride.
    Callers must drop those bytes before anything is sealed.

    ``serial_run`` always executes in the calling process — that is the point of
    the serial island. ``poolable_run`` is the runner under test: the serial one
    when recording the W=1 baseline, the real pool when gating a W>1 attempt.
    The two halves are concatenated in a fixed order so the recorded and the
    re-run row lists are positionally comparable.
    """
    serial_tasks, poolable_tasks = identity_probe_plan(ov, content_bytes=content_bytes)
    serial_recs = run_task_batch(serial_tasks, serial_run)
    poolable_recs = run_task_batch(poolable_tasks, poolable_run)
    # the probe rows are compared POSITIONALLY against the recorded baseline, so
    # a pooled half that came back in completion order would compare corpus r
    # against corpus r' — three mismatched digests, and a refusal blaming
    # parallelism for what was really a reassembly bug
    _assert_task_alignment(serial_recs, serial_tasks, what="the identity probe's serial island")
    _assert_task_alignment(
        poolable_recs, poolable_tasks, what="the identity probe's pooled corpora"
    )
    records = [*serial_recs, *poolable_recs]
    for rec in records:
        raw = rec.get("content_bytes")
        if raw is not None:
            rec["content_sha256"] = hashlib.sha256(raw).hexdigest()
    rows = [
        _probe_entry(task, rec, serial=True)
        for task, rec in zip(serial_tasks, serial_recs, strict=True)
    ]
    rows += [
        _probe_entry(task, rec, serial=False)
        for task, rec in zip(poolable_tasks, poolable_recs, strict=True)
    ]
    return rows, records


def run_identity_probe(
    ov: _TestOverrides, *, serial_run: _TaskRunner, poolable_run: _TaskRunner
) -> list[dict[str, Any]]:
    """The Amendment 1 digest probe: the rows half of
    :func:`_run_identity_probe_records`, with no content bytes requested."""
    return _run_identity_probe_records(ov, serial_run=serial_run, poolable_run=poolable_run)[0]


def identity_baseline_payload(
    ov: _TestOverrides, st: _Preflight, rows: list[dict[str, Any]]
) -> dict[str, Any]:
    """The sealed W=1 baseline: what was measured, and of WHICH study.

    The header fields are the ones that decide whether a recorded digest is even
    comparable to a fresh one. They are checked on read; the provenance block
    (driver / module / frozen-surface shas) is recorded but NOT checked, because
    the digests themselves are the test — a frozen surface that moved changes
    the corpora, and the comparison catches that directly instead of by proxy.
    """
    return {
        "recorded_at_workers": 1,
        "param_sha": st.param_sha,
        "geometry_sha256": st.geometry_sha,
        "corpus_geometry": {
            "k_pairs": ov.k_pairs,
            "h_blocks": ov.h_blocks,
            "slots_per_block": ov.slots_per_block,
            "n_rounds": ov.n_rounds,
        },
        # Amendment 1 §2.1 + panel F25: this mode does NOT run the §6.1.6
        # feasibility probe, because the ceiling gates studies and this is not
        # one. What replaces a projection is a fixed, disclosed cost, recorded
        # here so the skip is legible from the artifact rather than only from
        # the code that made it.
        "cost": {
            "corpora_generated": len(rows),
            "preconditions_skipped": list(BASELINE_MODE_SKIPS),
            "why_skipped": (
                "the §6.1.6 ceiling gates STUDIES; this mode collects no analysis family, "
                "reaches no verdict, exits off-contract, and generates exactly the corpora "
                "listed in 'probe' — a bounded cost that needs no projection to bound it. "
                "Gating it on the study projection would deadlock: baseline mode is W=1, the "
                "W=1 study projection always refuses at registered scale, and W>1 cannot "
                "launch without this file"
            ),
        },
        "provenance": {
            "driver_sha256": _driver_sha(),
            "a9_module_shas": dict(_a9_module_shas()),
            "frozen_surface_sha256": dict(st.frozen_sha),
        },
        "probe": rows,
    }


def _read_identity_baseline(
    path: Path, ov: _TestOverrides, st: _Preflight, *, require_geometry_sha: bool = True
) -> dict[str, Any]:
    """Load the baseline and refuse unless it describes THIS study, recorded
    serially.

    ``require_geometry_sha=False`` is the EARLY call: it runs in the
    ``operator_signature`` precondition, where ``param_sha`` is known but the
    geometry has not been hashed yet. Everything a missing or wrong-study
    baseline can be caught by is caught there, so it costs no corpus; the
    geometry comparison and the digests wait for :func:`identity_gate`.
    """
    if not path.exists():
        raise StructuralRefusal(
            f"Amendment 1 §2.1 byte-identity gate: no W=1 baseline at {path}. A parallel run "
            "may not begin until its output has been shown identical to a recorded serial "
            "one — record it with --record-identity-baseline (which runs at W=1), or point "
            "--identity-baseline at an existing file",
            precondition="byte_identity",
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("probe"), list):
            raise ValueError("baseline must be an object carrying a 'probe' list")
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise StructuralRefusal(
            f"Amendment 1 §2.1 byte-identity gate: baseline at {path} is unreadable ({exc})",
            precondition="byte_identity",
        ) from exc
    # A baseline recorded under parallelism is not a W=1 reference: it would
    # compare the parallel path against itself and pass by construction. The
    # writer stamps this field; nothing checked it on read until now.
    recorded_at = payload.get("recorded_at_workers")
    if recorded_at != 1:
        raise StructuralRefusal(
            f"Amendment 1 §2.1 byte-identity gate: the baseline at {path} records "
            f"recorded_at_workers={recorded_at!r}, not 1 — a reference recorded under "
            "parallelism cannot be the serial side of a serial-vs-parallel comparison",
            precondition="byte_identity",
        )
    want_geometry = {
        "k_pairs": ov.k_pairs,
        "h_blocks": ov.h_blocks,
        "slots_per_block": ov.slots_per_block,
        "n_rounds": ov.n_rounds,
    }
    checks = [
        ("param_sha", payload.get("param_sha"), st.param_sha),
        ("corpus_geometry", payload.get("corpus_geometry"), want_geometry),
    ]
    if require_geometry_sha:
        checks.append(("geometry_sha256", payload.get("geometry_sha256"), st.geometry_sha))
    for field_name, got, want in checks:
        if got != want:
            raise StructuralRefusal(
                f"Amendment 1 §2.1 byte-identity gate: the baseline at {path} was recorded for "
                f"a different study — {field_name} {got!r} != {want!r}. A digest is only "
                "comparable within one parameter set and one geometry; re-record",
                precondition="byte_identity",
            )
    return payload


def identity_gate(
    cfg: _RunConfig,
    ov: _TestOverrides,
    st: _Preflight,
    *,
    serial_run: _TaskRunner,
    poolable_run: _TaskRunner,
) -> dict[str, Any]:
    """Amendment 1 §2.1's acceptance test, run as a LAUNCH GATE at W > 1.

    The amendment's identity argument is analytic — every draw on the generation
    path is keyed per corpus, so bytes cannot depend on scheduling — and §2.1
    nevertheless names the byte-identity harness as "the acceptance test, run
    per deploy". This is that test, promoted from a working note to a
    precondition: the probe corpora are regenerated NOW and compared against
    digests recorded at W = 1.

    Only the THREE family corpora cross this attempt's pool; the three
    derivation-island corpora are generated serially here exactly as they were in
    the baseline, so they contribute a reproducibility check rather than a
    statement about parallelism (see :func:`identity_probe_plan`). That is the
    whole of what §2.1 asks, because the island is never pooled — but the
    distinction matters to anyone reading this gate as evidence.

    A mismatch is a STRUCTURAL_REFUSAL and not a warning. The failure it guards
    against — a parallel run whose corpora differ from the serial ones — would
    produce a complete, plausible, fully-sealed set of §6.3 artifacts describing
    a study nobody registered.

    Cost, stated because it is not free: six full corpora (the three-cell
    derivation island plus one per family), i.e. roughly 2% of the registered
    run at W = 16. The baseline costs the same six, serially, once.
    """
    path = _identity_baseline_path(cfg)
    baseline = _read_identity_baseline(path, ov, st)
    rows = run_identity_probe(ov, serial_run=serial_run, poolable_run=poolable_run)
    recorded = baseline["probe"]
    if len(recorded) != len(rows):
        raise StructuralRefusal(
            f"Amendment 1 §2.1 byte-identity gate: the baseline at {path} carries "
            f"{len(recorded)} probe corpora, this run measured {len(rows)} — the probe plan "
            "moved, so the two are not comparable; re-record",
            precondition="byte_identity",
        )
    mismatches: list[str] = []
    for want, got in zip(recorded, rows, strict=True):
        subject = f"{got['family']} r={got['index']} cell={got['cell']}"
        for key in ("family", "index", "cell", "drift", "serial_island"):
            if want.get(key) != got[key]:
                mismatches.append(f"{subject}: probe slot {key} {want.get(key)!r} != {got[key]!r}")
        if want.get("digest") != got["digest"]:
            mismatches.append(
                f"{subject}: digest {want.get('digest')} (W=1) != {got['digest']} (W={st.workers})"
            )
    if mismatches:
        raise StructuralRefusal(
            f"Amendment 1 §2.1 byte-identity gate FAILED at W={st.workers}: "
            + "; ".join(mismatches)
            + ". Parallel generation is registered ONLY as an execution property that "
            "cannot move corpus bytes; a run whose bytes moved is not the registered study",
            precondition="byte_identity",
        )
    return {
        "baseline_path": str(path),
        "baseline_sha256": sha256_file(path),
        "workers": st.workers,
        "n_probe_corpora": len(rows),
        "result": "match",
        "probe": rows,
    }


def _identity_baseline_path(cfg: _RunConfig) -> Path:
    return (
        cfg.identity_baseline
        if cfg.identity_baseline is not None
        else cfg.out_dir / IDENTITY_BASELINE_FILE_NAME
    )


# ============================================================================
# Amendment 3 §3-§6 — the stored-row baseline: record it, read it, gate on it
# ============================================================================

#: Every key Amendment 3 §3.2 makes REQUIRED. A manifest missing one is not a
#: manifest this driver knows how to read, and reading it partially would mean
#: silently dropping whichever check the missing field feeds.
_IDENTITY_BASELINE_MANIFEST_KEYS: tuple[str, ...] = (
    "format",
    "format_version",
    "canonicalization_id",
    "content_fields",
    "provenance_fields",
    "recorded_at_workers",
    "param_sha",
    "geometry_sha256",
    "corpus_geometry",
    "expected_rows_per_corpus",
    "corpora",
    "driver_sha256_start",
    "driver_sha256_end",
    "a9_module_shas_start",
    "a9_module_shas_end",
    "frozen_surface_sha256",
    "amendment_1_sha256",
    "amendment_3_sha256_at_recording",
    "addendum_signed_at_recording",
    "environment",
    "recorded_at",
    "cost",
    # F34: registered in §3.2 as REQUIRED, so the launch gate must actually
    # require it — a §3.2 "all required" list with an unchecked member is a
    # promise the code does not keep.
    "instrument_sha_provenance",
)

#: The slot identity of one probe position, checked POSITIONALLY against the
#: plan before anything is compared (the Amendment 1 gate's own field list).
_PROBE_SLOT_FIELDS: tuple[str, ...] = ("family", "index", "cell", "drift", "serial_island")


def _identity_baseline_dir(cfg: _RunConfig) -> Path:
    """Amendment 3 §4(a): the custody location, which has no default.

    ``_identity_baseline_path`` may fall back to ``out_dir`` because the digest
    baseline is one small file this driver owns. This one holds six full corpora
    that must OUTLIVE the run and sit outside ``out_dir``, so there is nowhere
    the driver could honestly guess. ``_apply_amendment_3`` already refuses
    every reachable path that would arrive here with ``None``; this is the
    structural backstop, not the operator-facing message.
    """
    if cfg.identity_baseline_dir is None:  # pragma: no cover - refused upstream
        raise StructuralRefusal(
            "Amendment 3 §4: no --identity-baseline-dir. The stored-row custody location has "
            "no default and the driver never guesses one",
            precondition="operator_signature",
        )
    return cfg.identity_baseline_dir


def _load_baseline_corpus(path: Path, ov: _TestOverrides, *, subject: str) -> A7Corpus:
    """Parse a stored corpus through the STRICT loader — the same
    ``A7Corpus.load`` call :func:`make_corpus` makes on its own snapshot.

    Never a hand parser: a second parser is a second definition of what a row
    is, and the strict loader IS a gate layer (it is what makes a dropped,
    duplicated or foreign row a refusal rather than a shorter corpus). Its
    failures are ``byte_identity``, not ``corpus_generation`` — nothing was
    generated here, an artifact was read.
    """
    try:
        return A7Corpus.load(
            str(path),
            k_pairs=ov.k_pairs,
            h_blocks=ov.h_blocks,
            slots_per_block=ov.slots_per_block,
            expected_rounds=ov.n_rounds,
        )
    except StructuralRefusal:  # pragma: no cover - the loader raises A7CorpusError
        raise
    except Exception as exc:  # noqa: BLE001 — a stored artifact that will not parse
        raise StructuralRefusal(
            f"Amendment 3 §5: the stored baseline corpus {subject} does not load through the "
            f"strict A7 loader — {type(exc).__name__}: {exc}",
            precondition="byte_identity",
        ) from exc


def _identity_baseline_manifest(
    directory: Path,
    ov: _TestOverrides,
    *,
    slots: Sequence[Mapping[str, Any]],
    param_sha: str,
    geometry_sha256: str,
    frozen_surface_sha256: Mapping[str, str],
    driver_sha256_start: str,
    driver_sha256_end: str,
    a9_module_shas_start: Mapping[str, str],
    a9_module_shas_end: Mapping[str, str],
    amendment_1_sha256: str | None,
    amendment_3_sha256_at_recording: str | None,
    recorded_at: str,
) -> dict[str, Any]:
    """Amendment 3 §3.2's manifest, built by RE-READING every file in
    ``directory``.

    Each ``corpora`` entry's ``sha256``, ``row_count``, ``content_sha256`` and
    ``instrument_shas`` are recomputed here from the bytes actually on disk,
    through the strict loader and the registered canonicalizer — never copied
    from whatever the generating worker reported. A manifest that merely
    restated the recorder's own beliefs would agree with a corrupted directory.

    ``slots`` carries the six probe positions' identity (family / index / cell /
    drift / serial_island) plus the ``file`` each was written to, in plan order.
    """
    corpora: list[dict[str, Any]] = []
    for position, slot in enumerate(slots):
        name = str(slot["file"])
        path = directory / name
        data = path.read_bytes()
        subject = f"probe{position:02d} {name}"
        corpus = _load_baseline_corpus(path, ov, subject=subject)
        content = canonical_content_bytes(corpus.rows, where=f"baseline {subject}")
        corpora.append(
            {
                "position": position,
                **{key: slot[key] for key in _PROBE_SLOT_FIELDS},
                "file": name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "row_count": len(corpus.rows),
                "content_sha256": hashlib.sha256(content).hexdigest(),
                "instrument_shas": sorted(corpus.instrument_shas()),
            }
        )
    return {
        "format": IDENTITY_BASELINE_FORMAT,
        "format_version": IDENTITY_BASELINE_FORMAT_VERSION,
        "canonicalization_id": CANONICALIZATION_ID,
        "content_fields": list(CONTENT_FIELDS),
        "provenance_fields": list(PROVENANCE_FIELDS),
        "recorded_at_workers": 1,
        "param_sha": param_sha,
        "geometry_sha256": geometry_sha256,
        "corpus_geometry": {
            "k_pairs": ov.k_pairs,
            "h_blocks": ov.h_blocks,
            "slots_per_block": ov.slots_per_block,
            "n_rounds": ov.n_rounds,
        },
        "expected_rows_per_corpus": _expected_rows(ov),
        "corpora": corpora,
        "driver_sha256_start": driver_sha256_start,
        "driver_sha256_end": driver_sha256_end,
        "a9_module_shas_start": dict(a9_module_shas_start),
        "a9_module_shas_end": dict(a9_module_shas_end),
        "frozen_surface_sha256": dict(frozen_surface_sha256),
        "amendment_1_sha256": amendment_1_sha256,
        "amendment_3_sha256_at_recording": amendment_3_sha256_at_recording,
        # Recording under an ALREADY-signed addendum is refused (§6); this field
        # is that refusal's sealed witness. It is NOT evidence that the addendum
        # was written second — a sha can be typed before its artifact exists —
        # only that no signed addendum was present when this baseline was sealed.
        "addendum_signed_at_recording": False,
        "environment": {"python": sys.version, "platform": sys.platform},
        "recorded_at": recorded_at,
        "cost": {
            "corpora_generated": len(corpora),
            "preconditions_skipped": list(BASELINE_MODE_SKIPS),
            "why_skipped": (
                "the §6.1.6 ceiling gates STUDIES; this mode collects no analysis family, "
                "reaches no verdict, exits off-contract, and generates exactly the corpora "
                "listed in 'corpora' — a bounded cost that needs no projection to bound it"
            ),
        },
        # v2 §6: the per-row `instrument_sha` is `_driver_sha()[:16]`, and that
        # reader CACHES. It is a true statement about the driver this process
        # IMPORTED and is therefore not a witness to a mid-record deploy — only
        # the uncached start/end pair above is. Stated here so a reader of the
        # artifact cannot mistake row-level uniformity for that guarantee.
        "instrument_sha_provenance": (
            "per-row instrument_sha is the CACHED _driver_sha()[:16]; it cannot witness a "
            "mid-record deploy. driver_sha256_start/end are uncached reads and can"
        ),
    }


def _read_identity_baseline_manifest(
    directory: Path,
    ov: _TestOverrides,
    st: _Preflight,
    *,
    require_geometry_sha: bool = True,
) -> tuple[dict[str, Any], str]:
    """Authenticate and validate the stored-row baseline's manifest.

    The FIRST thing checked is the manifest's own sha256 against the one the
    signed addendum sidecar names, and it is checked over the RAW FILE BYTES — not
    over a re-serialization of the parsed object, which would accept a byte
    tamper that happens to parse identically. Everything after that is a check
    that the artifact describes THIS study.

    ``require_geometry_sha=False`` is the EARLY call, hoisted into the
    ``operator_signature`` precondition exactly as the digest baseline's is:
    ``param_sha`` is known there but the geometry has not been hashed yet, so a
    missing or wrong-study baseline costs a file read rather than a 74-minute
    sacrificial corpus. Called a second time by the gate with the geometry in
    hand — the manifest is read at most twice, both times authenticated; the
    rows are read once.
    """
    path = directory / IDENTITY_BASELINE_MANIFEST_NAME
    if not path.exists():
        raise StructuralRefusal(
            f"Amendment 3 §2.1 stored-row identity gate: no baseline manifest at {path}. A "
            "parallel run may not begin until its corpora have been shown identical to rows "
            "recorded at W=1 — record them with --record-identity-baseline "
            "--identity-baseline-dir, then file the addendum sidecar naming the manifest sha",
            precondition="byte_identity",
        )
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise StructuralRefusal(
            f"Amendment 3 §2.1 stored-row identity gate: baseline manifest at {path} exists "
            f"but is not readable ({exc})",
            precondition="byte_identity",
        ) from exc
    manifest_sha = hashlib.sha256(raw).hexdigest()
    want_sha = st.amendment_3.addendum_manifest_sha256
    if manifest_sha != want_sha:
        raise StructuralRefusal(
            f"Amendment 3 §2.1 stored-row identity gate: the baseline manifest at {path} "
            f"hashes to {manifest_sha}, but the signed addendum sidecar names {want_sha}. The "
            "addendum is the operator's authentication of WHICH recording gates this launch; "
            "a directory that does not match it is not that recording",
            precondition="byte_identity",
        )
    try:
        # F40: the SAME duplicate-key guard the sidecar parser uses. The operator
        # reads this manifest before signing its sha256 into the addendum, so a
        # manifest that reads one way to a person and another to the driver
        # defeats that review exactly as a duplicated sidecar key would.
        manifest = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
        if not isinstance(manifest, dict):
            raise ValueError("the baseline manifest must be a JSON object")
    except _DuplicateJSONKey as exc:
        raise StructuralRefusal(
            f"Amendment 3 §2.1 stored-row identity gate: baseline manifest at {path} names "
            f"the key {str(exc)!r} more than once. json.loads keeps the LAST occurrence, so "
            "such a manifest reads one way to the operator who signs its sha256 into the §9 "
            "addendum and another way to this gate — it is refused rather than parsed",
            precondition="byte_identity",
        ) from exc
    except (ValueError, UnicodeDecodeError) as exc:
        raise StructuralRefusal(
            f"Amendment 3 §2.1 stored-row identity gate: baseline manifest at {path} is "
            f"unreadable ({exc})",
            precondition="byte_identity",
        ) from exc
    missing = [key for key in _IDENTITY_BASELINE_MANIFEST_KEYS if key not in manifest]
    if missing:
        raise StructuralRefusal(
            f"Amendment 3 §3.2 requires every manifest field; {path} is missing {missing!r}. "
            "A partially-read manifest silently drops whichever check the absent field feeds",
            precondition="byte_identity",
        )
    recorded_at = manifest["recorded_at_workers"]
    if recorded_at != 1:
        raise StructuralRefusal(
            f"Amendment 3 §5.3: the baseline at {path} records "
            f"recorded_at_workers={recorded_at!r}, not 1 — a reference recorded under "
            "parallelism cannot be the serial side of a serial-vs-parallel comparison",
            precondition="byte_identity",
        )
    want_geometry = {
        "k_pairs": ov.k_pairs,
        "h_blocks": ov.h_blocks,
        "slots_per_block": ov.slots_per_block,
        "n_rounds": ov.n_rounds,
    }
    checks: list[tuple[str, Any, Any]] = [
        ("format", manifest["format"], IDENTITY_BASELINE_FORMAT),
        ("format_version", manifest["format_version"], IDENTITY_BASELINE_FORMAT_VERSION),
        ("canonicalization_id", manifest["canonicalization_id"], CANONICALIZATION_ID),
        ("content_fields", manifest["content_fields"], list(CONTENT_FIELDS)),
        ("provenance_fields", manifest["provenance_fields"], list(PROVENANCE_FIELDS)),
        ("param_sha", manifest["param_sha"], st.param_sha),
        ("corpus_geometry", manifest["corpus_geometry"], want_geometry),
        ("expected_rows_per_corpus", manifest["expected_rows_per_corpus"], _expected_rows(ov)),
        (
            "len(corpora)",
            len(manifest["corpora"]) if isinstance(manifest["corpora"], list) else None,
            identity_probe_corpus_count(ov),
        ),
        ("driver_sha256_end", manifest["driver_sha256_end"], manifest["driver_sha256_start"]),
    ]
    if require_geometry_sha:
        checks.append(("geometry_sha256", manifest["geometry_sha256"], st.geometry_sha))
    for field_name, got, want in checks:
        if got != want:
            raise StructuralRefusal(
                f"Amendment 3 §5.3: the baseline at {path} does not describe this run — "
                f"{field_name} {got!r} != {want!r}. Stored rows are only comparable within one "
                "parameter set, one geometry, one canonicalization and one probe plan; "
                "re-record",
                precondition="byte_identity",
            )
    # Every later reader joins `file` onto a directory path — the custody
    # directory to hash it, and the run-local verified copy to parse it. A
    # `corpora` entry that is not an object, or whose `file` is not a BARE
    # filename, would therefore aim a read or a write somewhere this driver
    # never meant to touch, and would arrive at `run`'s `except Exception` as
    # `internal_error` — "the instrument broke" rather than "the artifact is
    # not one this driver can read", which is the finding. Fail closed here,
    # named, before either path is built.
    for position, entry in enumerate(manifest["corpora"]):
        if not isinstance(entry, Mapping):
            raise StructuralRefusal(
                f"Amendment 3 §3.2: the baseline at {path} lists a non-object corpora entry at "
                f"position {position} ({type(entry).__name__})",
                precondition="byte_identity",
            )
        name = entry.get("file")
        if not isinstance(name, str) or name in ("", ".", "..") or Path(name).name != name:
            raise StructuralRefusal(
                f"Amendment 3 §3.2: the baseline at {path} names corpora[{position}].file "
                f"{name!r}, which is not a bare filename. Every stored corpus lives directly "
                "in the custody directory and is copied by that name into the run-local "
                "verified directory; a path is not a name",
                precondition="byte_identity",
            )
    return manifest, manifest_sha


def _refuse_writable_artifacts(directory: Path, manifest: Mapping[str, Any]) -> None:
    """Amendment 3 §4(d): the published baseline is read-only, and a file with
    a write bit set is a custody breach whether or not its bytes still match.

    Checked BEFORE any parse: the sha comparison proves what the bytes were at
    the moment they were hashed, and a writable artifact is one that can change
    after that.
    """
    targets = [directory / IDENTITY_BASELINE_MANIFEST_NAME]
    targets += [directory / str(entry["file"]) for entry in manifest["corpora"]]
    for path in targets:
        try:
            mode = path.stat().st_mode
        except OSError as exc:  # pragma: no cover - the sha read already opened these
            raise StructuralRefusal(
                f"Amendment 3 §4: cannot stat the baseline artifact {path} ({exc})",
                precondition="byte_identity",
            ) from exc
        if mode & 0o222:
            raise StructuralRefusal(
                f"Amendment 3 §4(d): the baseline artifact {path} is WRITABLE "
                f"(st_mode={mode & 0o777:#o}). A custody artifact that can still be edited "
                "cannot certify what a launch was gated against; the recorder seals these "
                "0o444 and a write bit means something re-opened them",
                precondition="byte_identity",
            )


def _load_stored_baseline(
    directory: Path,
    ov: _TestOverrides,
    manifest: Mapping[str, Any],
    *,
    verified_root: Path,
) -> list[dict[str, Any]]:
    """Verify, copy, parse and canonicalize the six stored corpora — and
    generate NOTHING.

    Order is load → verify → project, and every step refuses before the next
    one runs, so a tampered artifact is answered by a file read rather than by
    six full corpus generations:

    1. each file's sha256 against the manifest, checked BEFORE a byte is parsed;
    2. the slot identity (family/index/cell/drift/serial_island) against the
       probe plan, positionally;
    3. the bytes copied to a run-local ``verified_root`` and parsed only from
       there — the custody path is never read a second time, so nothing the
       parser sees can differ from what was hashed;
    4. the row count against both the manifest and the registered grid;
    5. **the canonical content sha against the manifest's** — Amendment 3
       §5 (v2 §5), and the one check that binds THIS process's canonicalizer to
       the one that recorded. Both sides of the §5.1 comparison otherwise run
       through the current canonicalizer, so a projection edit that dropped a
       field would move both sides identically and the compare would pass on 21
       fields while the manifest claimed 22. Costs nothing and forces a
       re-record on a canonicalization change, which is what registering
       ``canonicalization_id`` is for.
    """
    slots = _identity_probe_slots(ov)
    expected_rows = int(manifest["expected_rows_per_corpus"])
    out: list[dict[str, Any]] = []
    for position, (entry, slot) in enumerate(zip(manifest["corpora"], slots, strict=True)):
        name = str(entry["file"])
        subject = (
            f"probe{position:02d} {name} ({slot['family']} r={slot['index']} cell={slot['cell']})"
        )
        source = directory / name
        if not source.exists():
            raise StructuralRefusal(
                f"Amendment 3 §5: the baseline manifest lists {name} at position {position} "
                f"but no such file exists in {directory}",
                precondition="byte_identity",
            )
        data = source.read_bytes()
        got_sha = hashlib.sha256(data).hexdigest()
        if got_sha != entry.get("sha256"):
            raise StructuralRefusal(
                f"Amendment 3 §5.3: the stored corpus {subject} does not match the sha256 the "
                f"signed manifest records — manifest {entry.get('sha256')!r}, file "
                f"{got_sha!r}. The artifact was altered after it was sealed; nothing has been "
                "regenerated",
                precondition="byte_identity",
            )
        for key in _PROBE_SLOT_FIELDS:
            if entry.get(key) != slot[key]:
                raise StructuralRefusal(
                    f"Amendment 3 §5.1: {subject}: probe slot {key} "
                    f"{entry.get(key)!r} != {slot[key]!r} — the probe plan moved, so the "
                    "recorded corpora and this run's are not positionally comparable; "
                    "re-record",
                    precondition="byte_identity",
                )
        copy = verified_root / name
        copy.write_bytes(data)
        corpus = _load_baseline_corpus(copy, ov, subject=subject)
        if len(corpus.rows) != expected_rows or len(corpus.rows) != entry.get("row_count"):
            raise StructuralRefusal(
                f"Amendment 3 §5.3: {subject} holds {len(corpus.rows)} rows; the manifest "
                f"records row_count={entry.get('row_count')!r} and the registered grid is "
                f"{expected_rows}",
                precondition="byte_identity",
            )
        content = canonical_content_bytes(corpus.rows, where=f"baseline {subject}")
        content_sha = hashlib.sha256(content).hexdigest()
        if content_sha != entry.get("content_sha256"):
            raise StructuralRefusal(
                f"Amendment 3 §5.3: canonicalizing {subject} under "
                f"{CANONICALIZATION_ID!r} yields content_sha256 {content_sha}, but the signed "
                f"manifest records {entry.get('content_sha256')!r}. The bytes are intact, so "
                "what moved is the CANONICALIZATION — this driver's projection or serializer "
                "is not the one that recorded, and a comparison run through it would move "
                "both sides identically and prove nothing. Re-record",
                precondition="byte_identity",
            )
        ts_min, ts_max = _row_ts_bounds(corpus.rows)
        out.append(
            {
                "subject": subject,
                "content": content,
                "content_sha256": content_sha,
                "row_count": len(corpus.rows),
                "instrument_shas": sorted(corpus.instrument_shas()),
                "ts_min": ts_min,
                "ts_max": ts_max,
            }
        )
    return out


def _parse_row_timestamp(value: str | None, *, subject: str) -> datetime:
    """Parse a row's ``ts`` for the §5.3 wall-clock witness. Unparseable is a
    refusal, never a pass: an unreadable timestamp cannot witness anything, and
    the witness is the thing that distinguishes a regeneration from a reload."""
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError) as exc:
        raise StructuralRefusal(
            f"Amendment 3 §5.3: {subject} carries an unreadable row timestamp {value!r} "
            f"({exc}) — the wall-clock witness cannot be evaluated",
            precondition="byte_identity",
        ) from exc
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def identity_gate_stored_rows(
    cfg: _RunConfig,
    ov: _TestOverrides,
    st: _Preflight,
    *,
    serial_run: _TaskRunner,
    poolable_run: _TaskRunner,
) -> dict[str, Any]:
    """Amendment 3 §5: Amendment 1 §2.1's acceptance test, with the comparison
    subject replaced.

    The gate this supersedes hashed ``instrument_sha`` — a stamp of the driver
    file's own bytes — so it refused whenever the driver had been deployed
    between recording and launch, with no draw moved. This one compares the
    registered 22-field CONTENT of stored rows against the same projection of
    freshly generated ones, and reports the driver difference instead of
    enforcing it (§5.2, non-blocking).

    Three checks keep that non-blocking stamp from turning the gate vacuous —
    the failure mode of trusting an artifact to prove its own freshness:

    * **§5.3 wall-clock witness (BLOCKING).** Every fresh corpus's earliest row
      timestamp must be at or after the instant this gate started. A gate that
      quietly compared the stored rows against themselves would fail it.
    * **§5.3 process witness (BLOCKING, pooled positions only).** At least one
      OS process other than this one must have returned work. The serial island
      is generated in the parent by construction, so this covers positions 3-5 —
      which are exactly the ones §2.1 asks a question about.
    * **the canonicalization binding**, done in :func:`_load_stored_baseline`
      before anything is generated.

    A mismatch is a STRUCTURAL_REFUSAL and not a warning: a parallel run whose
    corpora differ from the serial ones would produce a complete, plausible,
    fully-sealed set of §6.3 artifacts describing a study nobody registered.
    """
    directory = _identity_baseline_dir(cfg)
    manifest, manifest_sha = _read_identity_baseline_manifest(directory, ov, st)
    _refuse_writable_artifacts(directory, manifest)
    verified_root = cfg.out_dir / IDENTITY_VERIFIED_DIR
    try:
        shutil.rmtree(verified_root, ignore_errors=True)
        verified_root.mkdir(parents=True)
        stored = _load_stored_baseline(directory, ov, manifest, verified_root=verified_root)

        # ---- nothing above generated anything; from here it does ------------
        gate_started_at = datetime.now(UTC)
        rows, records = _run_identity_probe_records(
            ov, serial_run=serial_run, poolable_run=poolable_run, content_bytes=True
        )
        try:
            _assert_regeneration_happened(st, stored, records, gate_started_at=gate_started_at)
            mismatches: list[str] = []
            for want, rec in zip(stored, records, strict=True):
                fresh = rec.get("content_bytes")
                if not isinstance(fresh, bytes) or not fresh or not want["content"]:
                    raise StructuralRefusal(
                        f"Amendment 3 §5.1: {want['subject']}: one side of the comparison is "
                        f"not non-empty bytes (baseline {len(want['content'])} bytes, fresh "
                        f"{type(fresh).__name__}). A comparison of nothing against nothing is "
                        "not a passed gate",
                        precondition="byte_identity",
                    )
                if want["content"] != fresh:
                    mismatches.append(
                        f"{want['subject']}: {_first_content_difference(want['content'], fresh)}"
                    )
            if mismatches:
                raise StructuralRefusal(
                    f"Amendment 3 §5.1 stored-row identity gate FAILED at W={st.workers}: "
                    + "; ".join(mismatches)
                    + ". Parallel generation is registered ONLY as an execution property that "
                    "cannot move corpus bytes; a run whose bytes moved is not the registered "
                    "study",
                    precondition="byte_identity",
                )
            stamp = _identity_stamp(manifest, stored)
        finally:
            # megabytes per corpus, and they must never reach a sealed artifact
            for rec in records:
                rec.pop("content_bytes", None)
    finally:
        shutil.rmtree(verified_root, ignore_errors=True)
    print(stamp["line"])
    return {
        "baseline_dir": str(directory),
        "baseline_manifest_sha256": manifest_sha,
        "addendum_manifest_sha256": st.amendment_3.addendum_manifest_sha256,
        "workers": st.workers,
        "n_probe_corpora": len(rows),
        "result": "match",
        "regime": "stored_rows",
        "stamp": stamp,
        "probe": rows,
    }


def _assert_regeneration_happened(
    st: _Preflight,
    stored: Sequence[Mapping[str, Any]],
    records: Sequence[Mapping[str, Any]],
    *,
    gate_started_at: datetime,
) -> None:
    """Amendment 3 §5.3's anti-vacuity witnesses, BLOCKING.

    The registered comparison is only evidence if the fresh side really was
    generated by this process, now. The obvious test — "every fresh row's
    ``instrument_sha`` equals this driver's" — is TAUTOLOGICAL in the registered
    steady state: after the re-record on the merged driver the stored rows carry
    that very sha, so reloading them would satisfy it, and for the three serial
    positions it is doubly vacuous (same process, same cached value on both
    sides by construction). It rides the §5.2 stamp instead, reported and not
    enforced.

    What is enforced is what a reload CANNOT fake:

    * every fresh corpus's earliest ``ts`` is at or after the instant the gate
      started, and strictly after the stored side's latest ``ts``;
    * at least one process other than this one returned work.

    The process witness covers the POOLED half only — the serial island is
    generated in the parent by definition, and its runner is deliberately built
    without a pid tally. Stated rather than overclaimed.
    """
    for want, rec in zip(stored, records, strict=True):
        subject = want["subject"]
        error = rec.get("content_error")
        if error:
            raise StructuralRefusal(str(error), precondition="byte_identity")
        if rec.get("row_count") != want["row_count"]:
            raise StructuralRefusal(
                f"Amendment 3 §5.3: {subject}: the regenerated corpus holds "
                f"{rec.get('row_count')!r} rows, the stored one {want['row_count']}",
                precondition="byte_identity",
            )
        fresh_min = _parse_row_timestamp(rec.get("ts_min"), subject=f"regenerated {subject}")
        if fresh_min < gate_started_at:
            raise StructuralRefusal(
                f"Amendment 3 §5.3 wall-clock witness: {subject}: the 'regenerated' corpus's "
                f"earliest row timestamp {rec.get('ts_min')!r} PRECEDES the instant this gate "
                f"started ({gate_started_at.isoformat()}). Those rows were not generated by "
                "this gate — a comparison of a recorded artifact against itself passes by "
                "construction and certifies nothing",
                precondition="byte_identity",
            )
        stored_max = want.get("ts_max")
        if stored_max is not None:
            baseline_max = _parse_row_timestamp(stored_max, subject=f"stored {subject}")
            if baseline_max >= fresh_min:
                raise StructuralRefusal(
                    f"Amendment 3 §5.3 wall-clock witness: {subject}: the stored corpus's "
                    f"latest row timestamp {stored_max!r} is not strictly before the "
                    f"regenerated corpus's earliest {rec.get('ts_min')!r} — the two row sets "
                    "overlap in time and cannot be two separate generations",
                    precondition="byte_identity",
                )
    foreign = st.worker_pids - {os.getpid()}
    if not foreign:
        raise StructuralRefusal(
            f"Amendment 3 §5.3 process witness: no OS process other than this one "
            f"({os.getpid()}) returned a probe corpus, yet the launch declares W={st.workers}. "
            "The three POOLED probe positions are the serial-vs-parallel half of the "
            "comparison; if none of them crossed a process boundary, the gate compared this "
            "process against itself",
            precondition="byte_identity",
        )


def _identity_stamp(
    manifest: Mapping[str, Any], stored: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Amendment 3 §5.2's driver stamp — REGISTERED AS NON-BLOCKING.

    This is the honest replacement for the check Amendment 1's digest gate made
    by accident. A driver that differs from the one that recorded is a FACT
    worth putting in the artifact and on stdout; it is not, on its own, evidence
    that a corpus moved — the content comparison answers that question directly,
    and it is the only thing that decides. ``blocking`` is carried in the record
    so a reader never has to infer it.
    """
    baseline_driver = str(manifest.get("driver_sha256_start"))
    current_driver = _driver_sha()
    same = baseline_driver == current_driver
    observed = sorted({sha for entry in stored for sha in entry["instrument_shas"]})
    uniform = len(observed) == 1
    line = (
        f"IDENTITY STAMP: baseline driver_sha256={baseline_driver[:16]} "
        f"current={current_driver[:16]} ({'same' if same else 'DIFFERENT'}); "
        f"stored instrument_sha uniform={uniform} {observed}"
    )
    return {
        "line": line,
        "driver_sha256_baseline": baseline_driver,
        "driver_sha256_current": current_driver,
        "same_driver": same,
        "stored_instrument_sha_uniform": uniform,
        "stored_instrument_shas": observed,
        "blocking": False,
    }


# ============================================================================
# §6.1 preconditions
# ============================================================================


def assert_drift_stream_exists() -> None:
    """§3.5's drift stream must NAME a stream the collector actually collects.

    ``DriftSpec.stream`` is matched against the live stream name inside
    ``a9_seam._C4NuisanceDriftGenerator._normal_proposal``
    (``drift.stream != self._stream`` -> no substitution), so a typo does not
    fail: it makes the drift layer a no-op on every slot. H₁ then measures the
    NULL, POW collapses to roughly FF_gate, and the run seals
    ``VALID_BUT_VACUOUS`` — a quiet scientific outcome produced by a spelling
    mistake, and one §7.3 says "licenses nothing and confirms §1.4", i.e. it
    looks exactly like the finding A9 exists to test for.

    Nothing downstream can distinguish that from a genuinely blind check, so it
    is asserted here, before any generation. Refuse-only: it can never change a
    verdict, only prevent a fictional one.
    """
    if DRIFT_STREAM not in A7_STREAMS:
        raise StructuralRefusal(
            f"drift stream {DRIFT_STREAM!r} is not one of the collected streams "
            f"{list(A7_STREAMS)} — §3.5's injection would silently no-op and H1 would "
            "measure the null, sealing VALID_BUT_VACUOUS on a typo",
            precondition="parameter_identity",
        )


def _pre_parameter_identity(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> None:
    assert_drift_stream_exists()
    st.param_set = parameter_set(ov)
    st.param_sha = parameter_set_sha(st.param_set)
    # §4.3's sacrificial-index exclusion is a fact about the parameter set's own
    # index allocation, so it is asserted HERE rather than at first use — an
    # allocation that swallowed r=1001 must refuse before a single corpus is
    # generated, not after the sacrificial one has already been spent.
    analysis_families(ov)
    manifest_path = cfg.out_dir / MANIFEST_FILE_NAME
    if manifest_path.exists():
        try:
            raw_attempts = json.loads(manifest_path.read_text())["attempts"]
            # A manifest that PARSES but whose "attempts" is not a list of
            # per-attempt objects (a dict, a list of scalars, ...) must be
            # exactly as unusable for the §7.5 identity check as unreadable
            # bytes — validated HERE, inside the try, so it becomes the SAME
            # preserving refusal rather than an uncaught KeyError/
            # AttributeError escaping run() from the subscript below.
            if not isinstance(raw_attempts, list) or not all(
                isinstance(a, dict) for a in raw_attempts
            ):
                raise ValueError(f"'attempts' must be a list of objects, got {raw_attempts!r}")
            st.prior_attempts = raw_attempts
        # TypeError/AttributeError belong in this tuple as much as KeyError
        # does: a manifest whose TOP-LEVEL value is a list, number or string
        # parses fine and then makes `[...]["attempts"]` a TypeError (list
        # indices must be integers) — uncaught, that propagated out of run(),
        # so the ONE refusal whose whole job is to preserve the manifest's
        # bytes crashed unsealed instead of preserving them.
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            raise StructuralRefusal(
                f"manifest at {manifest_path} is unreadable ({exc}) — a lineage whose "
                "attempt record cannot be read cannot be shown parameter-identical. "
                "The unreadable bytes are PRESERVED at that path: they are the evidence "
                "this refusal is about, and rewriting them would destroy it",
                precondition="parameter_identity",
                preserved_path=str(manifest_path),
            ) from exc
    st.attempt = len(st.prior_attempts) + 1
    if st.prior_attempts:
        first = st.prior_attempts[0].get("param_sha")
        if first != st.param_sha:
            raise StructuralRefusal(
                f"parameter drift across attempts: attempt 1 recorded {first}, this attempt "
                f"computes {st.param_sha}. §7.5 — a re-run after a refusal must be "
                "parameter-identical; a parameter change requires a new signed amendment",
                precondition="parameter_identity",
            )


def _pre_operator_signature(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> None:
    """§6.1.1, ANCHORED to §9 rather than merely contained in the document.

    ``UnicodeDecodeError`` is caught beside ``OSError``: it is a ``ValueError``,
    not an ``OSError``, so a pre-registration whose bytes are not UTF-8 used to
    escape ``run()`` as a bare traceback instead of a sealed refusal.

    The prereg's sha256 is recorded on the preflight for the manifest. It is an
    ARTIFACT OF RECORD, not a tripwire: an amendment to a registered document is
    legitimate (§7.5 requires one for a parameter change), so refusing on a
    changed prereg would refuse the very mechanism the protocol prescribes. What
    the sha buys is that a reader of two attempts' manifests can SEE whether the
    document moved between them.
    """
    path = ov.resolved_prereg()
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise StructuralRefusal(
            f"pre-registration not readable at {path} ({exc}) — §6.1.1 refuses without it",
            precondition="operator_signature",
        ) from exc
    anchor = text.rfind(PREREG_SIGNATURE_SECTION)
    if anchor < 0:
        raise StructuralRefusal(
            f"pre-registration at {path} carries no {PREREG_SIGNATURE_SECTION!r} heading — "
            "§6.1.1 records the operator signature IN §9, so a document without that "
            "section has nowhere for the signature to be",
            precondition="operator_signature",
        )
    if PREREG_SIGNATURE_MARKER not in text[anchor:]:
        raise StructuralRefusal(
            f"pre-registration at {path} does not carry the status line "
            f"{PREREG_SIGNATURE_MARKER!r} after its last {PREREG_SIGNATURE_SECTION!r} "
            "heading — §6.1.1 records the operator signature in §9, and a marker "
            "appearing only earlier in the document is front-matter or prose, not a "
            "signature",
            precondition="operator_signature",
        )
    st.prereg_sha = hashlib.sha256(raw).hexdigest()
    # The SECOND signature this attempt depends on. Amendment 1 is an operator
    # signature like §9's, so it is resolved by the precondition that checks
    # operator signatures — which also puts the W > 1 refusal BEFORE
    # `seam_round_trip_sacrificial`, the only generating precondition. An
    # operator who mistyped --workers is told so before spending a corpus.
    _apply_amendment_1(cfg, ov, st)
    # The CHEAP half of the Amendment 1 §2.1 gate, hoisted here for the same
    # reason the worker declaration is: `seam_round_trip_sacrificial` spends a
    # full corpus (~74 minutes on gmk), and a missing or wrong-study baseline is
    # answerable from a file read. The digests still wait for `identity_gate`.
    # `--feasibility-only` is exempt: it never opens a pool and never reaches
    # the gate, so demanding a 7.4 h baseline before a 74-minute go/no-go probe
    # would invert the point of having a probe at all.
    #
    # Under Amendment 3 the same hoist reads the same things off the stored-row
    # MANIFEST instead — its authentication against the signed addendum sidecar
    # included, which is the cheapest and most decisive of them.
    if st.workers > 1 and not cfg.record_identity_baseline and not cfg.feasibility_only:
        if st.amendment_3.in_force:
            _read_identity_baseline_manifest(
                _identity_baseline_dir(cfg), ov, st, require_geometry_sha=False
            )
        else:
            _read_identity_baseline(
                _identity_baseline_path(cfg), ov, st, require_geometry_sha=False
            )


def _assert_catalog_owner(a7: ModuleType, root: Path) -> str:
    """The freeze CATALOG is itself pinned, against the A7 freeze record.

    Every ``want`` the tripwire compares a surface against is read out of
    ``rsi_a7_collect.py``'s own tables, so an edited catalog makes the tripwire
    pass by construction — it would be re-verifying the tree against whatever
    the tree currently says. The catalog is not a member of its own tables, so
    the pin has to come from outside them: :data:`A7_CATALOG_SHA256`, the full
    digest recorded in the A7 freeze record (the prereg cites its
    ``de1e0718…`` prefix in §2.5/§6.1.2).

    Hashes the file the module was ACTUALLY loaded from
    (``a7.__file__``), not ``root / A7_CATALOG_REL``, for the same reason
    :func:`_assert_imported_bytes` exists — the bytes that ran are the bytes
    that matter.
    """
    loaded = getattr(a7, "__file__", None)
    if loaded is None:  # pragma: no cover - a path-loaded module always has one
        raise StructuralRefusal(
            f"freeze tripwire: the loaded {A7_CATALOG_REL} has no __file__, so the "
            "catalog owner's bytes cannot be identified",
            precondition="freeze_tripwire",
        )
    path = Path(loaded).resolve()
    if not path.is_relative_to(root):
        raise StructuralRefusal(
            f"freeze tripwire: the freeze catalog loaded from {path}, which is OUTSIDE "
            f"the hashed repo root {root} — the hash table this run would verify against "
            "is not the one in this tree",
            precondition="freeze_tripwire",
        )
    got = sha256_file(path)
    if got != A7_CATALOG_SHA256:
        raise StructuralRefusal(
            f"freeze tripwire: the freeze CATALOG itself has drifted: {path}\n"
            f"  want {A7_CATALOG_SHA256}\n  got  {got}\n"
            "Every frozen-surface hash is read out of this file, so a drifted catalog "
            "makes the tripwire vacuous",
            precondition="freeze_tripwire",
        )
    return got


def _assert_imported_bytes(root: Path, observed: dict[str, str]) -> None:
    """Bind the tripwire to the bytes this process actually IMPORTED.

    Hashing files under ``repo_root()`` certifies a TREE. What a run executes is
    whatever ``import`` resolved to, and a shadowing ``PYTHONPATH`` entry, an
    editable install pointing elsewhere, or a stale ``sibyl`` in site-packages
    makes those two different sets of bytes — the tripwire would then pass on
    files the process never ran.

    So each module in :data:`IMPORTED_FROZEN_MODULES` is resolved through its
    own ``__file__``, required to sit under the same resolved repo root, and
    required to be one of the surfaces just hashed. A module resolving anywhere
    else refuses: not because the other copy is necessarily wrong, but because
    NOTHING has verified it.
    """
    for name in IMPORTED_FROZEN_MODULES:
        mod = importlib.import_module(name)
        loaded = getattr(mod, "__file__", None)
        if loaded is None:
            raise StructuralRefusal(
                f"freeze tripwire: imported module {name} has no __file__, so the bytes "
                "this run executes cannot be identified",
                precondition="freeze_tripwire",
            )
        path = Path(loaded).resolve()
        if not path.is_relative_to(root):
            raise StructuralRefusal(
                f"freeze tripwire: {name} was imported from {path}, OUTSIDE the hashed "
                f"repo root {root} — the tripwire hashed the tree while the process runs "
                "these bytes, so the frozen-surface check certifies files nothing executed",
                precondition="freeze_tripwire",
            )
        rel = path.relative_to(root).as_posix()
        if rel not in observed:
            raise StructuralRefusal(
                f"freeze tripwire: {name} was imported from {rel}, which is not one of the "
                "hashed frozen surfaces — an in-tree shadow copy is still unverified bytes",
                precondition="freeze_tripwire",
            )
        got = sha256_file(path)
        if got != observed[rel]:  # pragma: no cover - same path, hashed twice
            raise StructuralRefusal(
                f"freeze tripwire: {name} at {path} changed between the tree hash and the "
                f"imported-bytes check\n  want {observed[rel]}\n  got  {got}",
                precondition="freeze_tripwire",
            )


def _pre_freeze_tripwire(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> None:
    a7 = a7_driver()
    merged: dict[str, str] = {**a7.FROZEN_HASHES, **a7.INSTRUMENT_HASHES}
    missing = [rel for rel in REQUIRED_FROZEN_SURFACES if rel not in merged]
    if missing:
        raise StructuralRefusal(
            f"freeze tripwire: §6.1.2 surfaces absent from the A7 tables: {missing}",
            precondition="freeze_tripwire",
        )
    root = ov.resolved_repo_root().resolve()
    observed: dict[str, str] = {}
    for rel, want in merged.items():
        path = root / rel
        if not path.exists():
            raise StructuralRefusal(
                f"freeze tripwire: frozen surface missing from the tree: {rel}",
                precondition="freeze_tripwire",
            )
        got = sha256_file(path)
        if got != want:
            raise StructuralRefusal(
                f"freeze tripwire: {rel}\n  want {want}\n  got  {got}",
                precondition="freeze_tripwire",
            )
        observed[rel] = got
    observed[A7_CATALOG_REL] = _assert_catalog_owner(a7, root)
    _assert_imported_bytes(root, observed)
    st.frozen_sha = observed


def _pre_geometry_sha(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> None:
    want = ov.resolved_geometry_sha()
    path = cfg.geometry
    if not path.exists():
        raise StructuralRefusal(f"geometry artifact missing: {path}", precondition="geometry_sha")
    try:
        got = sha256_file(path)
    except OSError as exc:
        # exists() answers a stat, not a read: a permission-denied file, a
        # dangling symlink, a directory at that path, or an I/O error all reach
        # here. The generic internal_error wrapper in run() would seal this
        # too, but "geometry_sha" is the precondition the operator has to fix.
        raise StructuralRefusal(
            f"geometry artifact at {path} exists but is not readable ({exc}) — "
            "§6.1.3's pinned-geometry check cannot be evaluated",
            precondition="geometry_sha",
        ) from exc
    if got != want:
        raise StructuralRefusal(
            f"GEOMETRY MISMATCH: {path}\n  want {want}\n  got  {got}",
            precondition="geometry_sha",
        )
    st.geometry_sha = got
    loader = ov.geometry_loader if ov.geometry_loader is not None else load_geometry
    st.base_batch, st.geom = loader(str(path))


def _pre_sealed_corpus_isolation(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> None:
    """§4.4, stated as an operational invariant: the sealed run-4 corpus is
    never an input. The driver takes no path argument that could reach it, and
    this refuses outright if the directory is readable from the process's
    working set."""
    sealed = ov.resolved_sealed_root() / SEALED_CORPUS_REL
    if sealed.exists():
        raise StructuralRefusal(
            f"SEALED-CORPUS ISOLATION: {sealed} is readable from this process's working set. "
            "§4.4 — the sealed run-4 corpus is never an input, is not re-read, is not "
            "re-scored and is not pooled. Move or unmount it before launching A9",
            precondition="sealed_corpus_isolation",
        )


def validate_paths(cfg: _RunConfig, ov: _TestOverrides) -> None:
    """§4.4 as a PATH invariant, decided before a single directory is created.

    ``_pre_sealed_corpus_isolation`` refuses when the sealed corpus is
    READABLE; that is the reading half. This is the writing half, and it has
    to run earlier than any precondition, because ``run()`` must ``mkdir``
    the out-dir before the preflight (a refusal outcome has to be able to
    persist). An ``--out-dir`` pointed at — or under — the sealed root would
    therefore deposit ``verdict.json`` and ``manifest.json`` INSIDE
    ``data/research/rsi_run4_a7`` on the refusal path, mutating the very
    corpus §4.4 seals shut.

    ``--identity-baseline`` is checked for the SAME reason and is the same kind
    of hazard: ``_identity_baseline_outcome`` does ``mkdir(parents=True)`` on it
    and writes, so a baseline pointed under the sealed root would CREATE
    ``data/research/rsi_run4_a7`` — and every later launch would then refuse at
    ``sealed_corpus_isolation``, which is a readable-sealed-corpus check that
    cannot tell a real corpus from a directory this driver made.

    Pure path computation: ``Path.resolve()`` + ``is_relative_to``, no
    ``exists()`` test, so an out-dir under a not-yet-created sealed root
    refuses too (that is exactly the case that would CREATE it). Nothing is
    written on this refusal — writing is the thing being refused.
    """
    sealed = (ov.resolved_sealed_root() / SEALED_CORPUS_REL).resolve()
    targets: list[tuple[str, Path]] = [("out_dir", cfg.out_dir), ("geometry", cfg.geometry)]
    if cfg.identity_baseline is not None:
        targets.append(("identity_baseline", cfg.identity_baseline))
    if cfg.identity_baseline_dir is not None:
        targets.append(("identity_baseline_dir", cfg.identity_baseline_dir))
    for label, raw in targets:
        path = Path(raw).resolve()
        if path == sealed or path.is_relative_to(sealed):
            raise StructuralRefusal(
                f"SEALED-CORPUS ISOLATION: --{label.replace('_', '-')} {path} resolves to or "
                f"under the sealed run-4 corpus at {sealed}. §4.4 — the sealed corpus is never "
                "an input and is never written to; nothing has been created",
                precondition="path_isolation",
            )
    # Amendment 3 §4(b): the stored-row baseline must not overlap the run's own
    # working set in either direction. Under `out_dir` it would be published
    # into a tree the run rewrites, sha'd as a persisted corpus, or removed with
    # it; containing `out_dir` it would put a run's mutable artifacts inside a
    # directory the recorder seals 0o555 and the gate refuses write bits on.
    if cfg.identity_baseline_dir is not None:
        baseline_dir = Path(cfg.identity_baseline_dir).resolve()
        out_dir = Path(cfg.out_dir).resolve()
        overlap = (
            "resolves to or under --out-dir"
            if baseline_dir == out_dir or baseline_dir.is_relative_to(out_dir)
            else ("contains --out-dir" if out_dir.is_relative_to(baseline_dir) else None)
        )
        if overlap is not None:
            raise StructuralRefusal(
                f"CUSTODY ISOLATION: --identity-baseline-dir {baseline_dir} {overlap} "
                f"{out_dir}. Amendment 3 §4(b) keeps the stored-row baseline OUTSIDE the "
                "run's working set — it has to outlive the run, stay read-only while the run "
                "writes, and never be sealed as this attempt's own evidence; nothing has been "
                "created",
                precondition="path_isolation",
            )


def _pre_seam_round_trip(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> None:
    """§6.1.4: the SACRIFICIAL corpus at reserved index 1001, generated FIRST,
    at the FIXED 1.0× cell so the precondition cannot depend on the not-yet-
    known binding cell. It is excluded from every analysis family and its
    ``d_max``/argmax are never compared to τ."""
    persist = cfg.out_dir / "corpora" / f"r{SACRIFICIAL_INDEX}_cell1.0x"
    started = ov.clock()
    corpus = make_corpus(
        index=SACRIFICIAL_INDEX,
        cell=1.0,
        drift=None,
        ov=ov,
        geom=st.geom,
        base_batch=st.base_batch,
        persist_dir=persist,
    )
    elapsed = ov.clock() - started
    st.seam = seam_round_trip(corpus, index=SACRIFICIAL_INDEX, family="sacrificial", cell=1.0)
    st.seam["probe_seconds"] = elapsed
    st.seam["icc"] = block_icc(corpus)


def _pre_feasibility_probe(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> None:
    """§6.1.6, in whichever regime :func:`_apply_amendment_1` established.

    The probe still times ONE corpus SERIALLY (Amendment 1 §2.2 keeps that
    verbatim — it is the sacrificial corpus the preceding precondition already
    generated in this process), and only the PROJECTION learns about ``W``.
    """
    in_force = st.amendment.in_force
    st.feasibility = feasibility_record(
        probe_seconds=float(st.seam["probe_seconds"]),
        n_corpora=gating_corpus_count(ov, amendment_in_force=in_force),
        n_corpora_actual=actual_worst_case_corpus_count(ov),
        workers=st.workers,
        workers_declared=st.workers_declared,
        workers_available=st.workers_available,
        serial_island=AMENDMENT_1_SERIAL_ISLAND_CORPORA if in_force else 0,
        contingency=AMENDMENT_1_CONTINGENCY if in_force else 1.0,
        # the gate runs iff this attempt is parallel, so its corpora are priced
        # iff they will actually be spent
        probe_corpora=identity_probe_corpus_count(ov) if st.workers > 1 else 0,
        ceiling_hours=st.ceiling_hours,
        amendment=st.amendment.name if in_force else None,
    )


_PRECONDITIONS: dict[str, Callable[[_RunConfig, _TestOverrides, _Preflight], None]] = {
    "parameter_identity": _pre_parameter_identity,
    "operator_signature": _pre_operator_signature,
    "freeze_tripwire": _pre_freeze_tripwire,
    "geometry_sha": _pre_geometry_sha,
    "sealed_corpus_isolation": _pre_sealed_corpus_isolation,
    "seam_round_trip_sacrificial": _pre_seam_round_trip,
    "feasibility_probe": _pre_feasibility_probe,
}


def _preflight(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight | None = None) -> _Preflight:
    """Run every precondition in :data:`PRECONDITION_ORDER`, recording the ones
    that ran. The trace is the artifact a reordering test reads: a refusal at
    step k leaves every later name absent, and the only generating step is the
    second-to-last.

    ``st`` is filled IN PLACE (and returned) rather than constructed here, so a
    refusal leaves the caller holding everything the ladder had already
    established — in particular the attempt lineage read by the first
    precondition. A caller that lost that on the exception path would rewrite
    ``manifest.json`` with a single attempt and erase the very history §7.5
    requires the refusal to be checkable against.
    """
    st = st if st is not None else _Preflight()
    skip = frozenset(BASELINE_MODE_SKIPS) if cfg.record_identity_baseline else frozenset()
    for name in PRECONDITION_ORDER:
        if name in skip:
            # recorded, never silent: `preconditions_run` means "ran", so a
            # skipped check must not appear there — and an artifact of record
            # must still say which check did not run, and that it was by design
            st.preconditions_skipped.append(name)
            continue
        st.trace.append(name)
        _PRECONDITIONS[name](cfg, ov, st)
    return st


# ============================================================================
# Launch contract (§6.2)
# ============================================================================


def launch_block() -> str:
    """The launch command, GENERATED not remembered (§6.2). ``legacy_detected
    _code=2`` is A9's exit contract: a non-adoption verdict exits 2 and a
    transient ``systemd-run`` unit inherits no ``SuccessExitStatus``, so without
    it a scientific verdict is rendered as a crash and buried — the recorded
    LAUNCH DEVIATION №1 root cause, and the third occurrence in this
    programme."""
    return render_launch_block(
        unit="sibyl-a9-c4",
        command=[".venv/bin/python", "scripts/rsi_a9_c4.py"],
        legacy_detected_code=2,
    )


# ============================================================================
# Orchestration
# ============================================================================


def seal_parameter_file(cfg: _RunConfig, param_set: dict[str, Any]) -> dict[str, str]:
    """Write §7.5's parameter FILE of record and return the manifest's record
    of it (path + sha256).

    ``write_sealed`` hashes exactly ``canonical_json(param_set)`` and so does
    ``parameter_set_sha`` — the two are definitionally the same digest, which
    is what makes the file a CHECK rather than a second, drifting claim. That
    identity is pinned by test rather than assumed.

    The dict is routed through ``parameter_set_sha`` BEFORE the write, so the
    §7.5 binding-cell exclusion guards the FILE too and not merely the sha
    recorded beside it: ``write_sealed`` is a general-purpose sealer that would
    happily put an inadmissible parameter set on disk under the name the
    manifest records as the attempt's identity, and this is the one call site
    where that name is claimed. The ``ValueError`` it raises is deliberately
    not caught — a parameter set carrying an output of the derivation is a
    programming error in the caller, not a refusal outcome to be sealed.
    """
    guarded = parameter_set_sha(param_set)
    path = cfg.out_dir / PARAMETER_FILE_NAME
    written = write_sealed(path, param_set)
    if written != guarded:  # pragma: no cover - the two hash the same bytes
        raise StructuralRefusal(
            f"parameter file {path}: sealed bytes hash to {written} but the parameter-set "
            f"sha is {guarded} — the file cannot serve as the attempt-identity check",
            precondition="parameter_identity",
        )
    return {"path": str(path), "sha256": written}


def _write_outcome(
    cfg: _RunConfig,
    *,
    verdict_obj: dict[str, Any],
    artifacts: dict[str, str],
    binding_cell: float | None,
    param_set: dict[str, Any],
    param_sha: str,
    attempt: int,
    prior_attempts: list[dict[str, Any]],
    metadata: dict[str, Any],
    preserve_manifest: bool = False,
) -> None:
    """Seal the attempt's outcome: the parameter file of record, ``verdict.json``
    and the appended ``manifest.json`` lineage.

    ``preserve_manifest`` (Ruling 19) suppresses ONLY the manifest write. It is
    set when the refusal being sealed is a refusal ABOUT the manifest's own
    bytes — an unreadable lineage — where the ordinary append would replace the
    evidence with a fresh single-attempt record and leave the operator nothing
    to diagnose. ``verdict.json`` and the parameter file are still written (they
    are the outcome, at their own paths), and the verdict names the preserved
    path, so a suppressed manifest is legible rather than silent.
    """
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    artifacts = dict(artifacts)
    param_file = seal_parameter_file(cfg, param_set)
    artifacts[PARAMETER_FILE_NAME] = param_file["sha256"]
    artifacts["verdict.json"] = write_sealed(cfg.out_dir / "verdict.json", verdict_obj)
    if preserve_manifest:
        return
    record = build_manifest(
        artifacts=artifacts,
        binding_cell=binding_cell,
        param_sha=param_sha,
        attempt=attempt,
        metadata={**metadata, "parameter_file": param_file},
    )
    write_sealed(cfg.out_dir / MANIFEST_FILE_NAME, {"attempts": [*prior_attempts, record]})


def _checkpoint_manifest(cfg: _RunConfig, st: _Preflight) -> None:
    """§3.3's derivation checkpoint: the binding cell recorded in
    ``manifest.json`` the MOMENT the derivation completes, not at end of run.

    Writes an in-progress attempt record — ``mode="derivation_checkpoint"``,
    carrying ``binding_cell`` and the derivation artifact's sha — at the
    attempt's own number, appended to the same prior lineage the final record
    will use. The finalization therefore REWRITES this attempt rather than
    adding a second one, and a refusal in between leaves the checkpoint
    standing (``_seal_refusal`` re-reads ``st.binding_cell``/``st.artifacts``,
    so it neither loses the cell nor claims the run completed).

    Deliberately does NOT write ``verdict.json``: nothing has been decided yet,
    and a verdict file at that path is the one artifact a reader is entitled to
    treat as an outcome.
    """
    param_file = seal_parameter_file(cfg, st.param_set)
    record = build_manifest(
        artifacts={**st.artifacts, PARAMETER_FILE_NAME: param_file["sha256"]},
        binding_cell=st.binding_cell,
        param_sha=st.param_sha,
        attempt=st.attempt,
        metadata={
            "mode": "derivation_checkpoint",
            "parameter_file": param_file,
            **_common_metadata(cfg, st),
        },
    )
    write_sealed(cfg.out_dir / MANIFEST_FILE_NAME, {"attempts": [*st.prior_attempts, record]})


def persisted_corpora_shas(cfg: _RunConfig) -> dict[str, str]:
    """sha256 of every RETAINED corpus file under ``out_dir/corpora``.

    §4.3 keeps exactly two corpora on disk — the sacrificial ``r = 1001`` and
    the derivation ``r = 0`` (at each of the three nuisance cells) — and those
    files are the only raw evidence a re-derivation could be checked against.
    Every other artifact of record is sealed and sha'd; these were not, so a
    silent edit to a retained ledger left no trace anywhere. Keyed by the path
    RELATIVE to ``out_dir`` so the record survives the tree being moved.

    Best-effort by construction: it hashes what is there when the manifest is
    written, so a run that refused before generating anything records ``{}``.
    """
    root = cfg.out_dir / "corpora"
    if not root.exists():
        return {}
    return {
        p.relative_to(cfg.out_dir).as_posix(): sha256_file(p)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _common_metadata(cfg: _RunConfig, st: _Preflight) -> dict[str, Any]:
    """The provenance block every attempt record carries, whatever its mode.

    One builder rather than three copies: a field added for the full run but
    forgotten on the refusal path is exactly the asymmetry that makes a lineage
    unreadable at the moment it matters most.
    """
    return {
        "preconditions_run": list(st.trace),
        "preconditions_skipped": list(st.preconditions_skipped),
        "frozen_surface_sha256": dict(st.frozen_sha),
        "geometry_sha256": st.geometry_sha,
        "prereg_sha256": st.prereg_sha,
        "feasibility": dict(st.feasibility),
        "driver_sha256": _driver_sha(),
        "a9_module_shas": dict(_a9_module_shas()),
        "persisted_corpora": persisted_corpora_shas(cfg),
        # ---- Amendment 1 artifacts of record (NOT §7.5 parameters) ----------
        # W cannot enter the parameter set: corpus bytes do not depend on it, and
        # §3 of the amendment requires a pre- and a post-amendment attempt to
        # share one param_sha. What a reader needs instead is which REGIME each
        # attempt ran under, which is exactly these four fields.
        "workers": st.workers,
        "workers_declared": st.workers_declared,
        "workers_available": st.workers_available,
        # NOT "workers_realized": this is a count of DISTINCT PIDS that returned
        # work, and a pool that loses a child replaces it, so the number can
        # exceed the declared W. Named for what it measures so the artifact
        # carries its own semantics and no reader has to infer them.
        # Read the LIVE tally, never a success-only field: a W>1 refusal
        # mid-family (the byte-identity gate, a sealed worker failure) must
        # still record how many processes returned work (GLM F26).
        "worker_pids_observed": len(st.worker_pids),
        "ceiling_hours": st.ceiling_hours,
        "amendment": st.amendment.name if st.amendment.in_force else None,
        "amendment_state": st.amendment.record(),
        # ---- Amendment 3 artifacts of record (also NOT §7.5 parameters) -----
        # Which SUBJECT the §2.1 comparison had this attempt is a regime, like
        # W: it moves no registered quantity, and a reader of two attempts'
        # manifests must be able to see that it changed between them.
        "amendment_3": st.amendment_3.doc.name if st.amendment_3.in_force else None,
        "amendment_3_state": st.amendment_3.record(),
        "identity_gate_regime": "stored_rows" if st.amendment_3.in_force else "digest",
        "identity_attestation": st.identity_attestation,
        # the ceiling gates the PROJECTION only; this is what the run really
        # cost, elapsed at the moment this record was written
        "wall_seconds_elapsed": st.elapsed(),
    }


def _refusal_verdict(st: _Preflight, exc: StructuralRefusal) -> dict[str, Any]:
    """The sealed ``verdict.json`` for a refusal.

    ``preserved_path`` is always present (``None`` when nothing was preserved)
    rather than conditionally added — a key that appears only sometimes makes
    the artifact's schema depend on the failure mode, and a reader checking for
    a suppressed manifest would then have to distinguish "absent" from "null".
    """
    return {
        "verdict": "STRUCTURAL_REFUSAL",
        "deciding_quantity": f"precondition:{exc.precondition}",
        "detail": str(exc),
        "preconditions_run": list(st.trace),
        "preserved_path": exc.preserved_path,
    }


def _refusal_metadata(cfg: _RunConfig, st: _Preflight, exc: StructuralRefusal) -> dict[str, Any]:
    return {
        "refusal": {"precondition": exc.precondition, "detail": str(exc)},
        **_common_metadata(cfg, st),
    }


def _internal_refusal(exc: BaseException) -> StructuralRefusal:
    """Re-wrap an UNEXPECTED exception as a sealed structural refusal.

    ``run()`` used to catch ``StructuralRefusal`` alone, so anything else — an
    ``exec_module`` failure in the by-path loader, a ``UnicodeDecodeError`` from
    a ``read_text``, a ``ValueError`` raised inside a family phase — propagated
    out of the process. That exits 1 *by accident*, which is indistinguishable
    from a genuine refusal to any reader of the status, while leaving NO
    ``verdict.json`` and NO attempt record: the one outcome §7.5 makes
    checkable-from-the-artifacts is the one that produced no artifact.

    ``precondition="internal_error"`` is deliberately not the name of any §6.1
    precondition, so the sealed verdict says "the instrument broke here", not
    "this check failed". ``BaseException`` is never caught by the callers —
    ``SystemExit`` and ``KeyboardInterrupt`` must keep propagating — the wide
    annotation only reflects that this function does not care which it is given.
    """
    return StructuralRefusal(
        f"internal error: {type(exc).__name__}: {exc}",
        precondition="internal_error",
    )


def _seal_refusal(
    cfg: _RunConfig, ov: _TestOverrides, st: _Preflight, exc: StructuralRefusal
) -> int:
    """Persist a refusal outcome and return its §6.2 exit code.

    ``binding_cell``/``artifacts`` come off the preflight state rather than
    being hardcoded to ``None``/``{}``: a refusal raised AFTER §3.3's derivation
    checkpoint must not erase the derivation the run really completed.
    """
    param_set = st.param_set or parameter_set(ov)
    _write_outcome(
        cfg,
        verdict_obj=_refusal_verdict(st, exc),
        artifacts=dict(st.artifacts),
        binding_cell=st.binding_cell,
        param_set=param_set,
        param_sha=st.param_sha or parameter_set_sha(param_set),
        attempt=st.attempt,
        prior_attempts=st.prior_attempts,
        metadata=_refusal_metadata(cfg, st, exc),
        preserve_manifest=exc.preserved_path == str(cfg.out_dir / MANIFEST_FILE_NAME),
    )
    print(f"STRUCTURAL REFUSAL [{exc.precondition}]: {exc}", file=sys.stderr)
    return _EXIT_CODES["STRUCTURAL_REFUSAL"]


def _feasibility_only_outcome(cfg: _RunConfig, st: _Preflight) -> int:
    """Seal the ``--feasibility-only`` attempt and return its off-contract code."""
    seam_sha = write_sealed(
        cfg.out_dir / "c4_seam_verification.json",
        {"sacrificial": st.seam, "per_corpus": [], "one_x": "not_collected"},
    )
    param_file = seal_parameter_file(cfg, st.param_set)
    record = build_manifest(
        artifacts={
            "c4_seam_verification.json": seam_sha,
            PARAMETER_FILE_NAME: param_file["sha256"],
        },
        binding_cell=None,
        param_sha=st.param_sha,
        attempt=st.attempt,
        metadata={
            "mode": "feasibility_only",
            "parameter_file": param_file,
            **_common_metadata(cfg, st),
        },
    )
    write_sealed(cfg.out_dir / MANIFEST_FILE_NAME, {"attempts": [*st.prior_attempts, record]})
    # this run produced NO verdict — the exit code says so (it is outside the
    # §6.2 contract entirely), and so does stdout, because a reader or a log
    # grep must not have to know the contract to avoid reading it as adoption
    print(FEASIBILITY_ONLY_BANNER)
    print(json.dumps(st.feasibility, indent=2))
    return FEASIBILITY_ONLY_EXIT


def run(cfg: _RunConfig, ov: _TestOverrides) -> int:
    """Execute one attempt. Returns the §6.2 exit code (or
    :data:`FEASIBILITY_ONLY_EXIT`, which is deliberately outside it).

    Everything after ``validate_paths`` runs inside ONE sealing frame: a
    ``StructuralRefusal`` is sealed as itself, and any other ``Exception`` is
    re-wrapped by :func:`_internal_refusal` and sealed through the same path, so
    no failure mode leaves the process without a ``verdict.json`` and an attempt
    record. ``SystemExit``/``KeyboardInterrupt`` are ``BaseException`` and so
    still propagate untouched — an operator's Ctrl-C is not a scientific
    outcome, and §7.5's no-partial-resume rule means there is nothing to seal.
    """
    # BEFORE any mkdir: a refusal outcome must be able to persist, so the
    # out-dir is created ahead of the preflight — which means an out-dir
    # inside the sealed root would be created before anything could object.
    # This one refusal therefore writes NOTHING (see the module docstring).
    try:
        validate_paths(cfg, ov)
    except StructuralRefusal as exc:
        print(f"STRUCTURAL REFUSAL [{exc.precondition}]: {exc}", file=sys.stderr)
        return _EXIT_CODES["STRUCTURAL_REFUSAL"]
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    st = _Preflight(
        workers=cfg.workers,
        workers_declared=cfg.workers,
        clock=ov.clock,
        started_at=ov.clock(),
    )
    try:
        _preflight(cfg, ov, st)
        if cfg.feasibility_only:
            return _feasibility_only_outcome(cfg, st)
        if cfg.record_identity_baseline:
            if st.amendment_3.in_force:
                return _identity_baseline_rows_outcome(cfg, ov, st)
            return _identity_baseline_outcome(cfg, ov, st)
        return _run_families(cfg, ov, st)
    except StructuralRefusal as exc:
        return _seal_refusal(cfg, ov, st, exc)
    except Exception as exc:  # noqa: BLE001 — sealed, not swallowed
        return _seal_refusal(cfg, ov, st, _internal_refusal(exc))


def _make_closure(
    cfg: _RunConfig,
    ov: _TestOverrides,
    st: _Preflight,
    *,
    persist: bool = True,
    probe_root: Path | None = None,
) -> Callable[..., A7Corpus]:
    """The parent-process generator. ``persist=False`` is the identity probe's:
    it regenerates ``r = 0`` at all three cells, and must NOT drop them into
    ``out_dir/corpora`` where the real derivation's retained ledgers live and
    where ``persisted_corpora_shas`` would then seal a probe artifact as
    evidence.

    ``probe_root`` is the Amendment 3 recorder's, and it is the ONE mode that
    keeps every probe corpus: each is written under
    ``probe_root/<probe stem>``, outside ``out_dir/corpora`` for exactly the
    reason above, so ``persisted_corpora_shas`` still never sees probe output.
    ``None`` — every other caller, the deployed path included — leaves the
    persist-dir policy byte-for-byte what it was."""
    corpora_dir = cfg.out_dir / "corpora"

    def make(index: int, *, cell: float, drift: DriftSpec | None) -> A7Corpus:
        persist_dir = None
        if probe_root is not None:
            persist_dir = probe_root / _probe_stem(index, cell)
        elif persist and index == DERIVATION_INDEX:
            persist_dir = corpora_dir / f"r{index}_cell{cell}x"
        return make_corpus(
            index=index,
            cell=cell,
            drift=drift,
            ov=ov,
            geom=st.geom,
            base_batch=st.base_batch,
            persist_dir=persist_dir,
        )

    return make


def _worker_context(ov: _TestOverrides, st: _Preflight) -> _WorkerContext:
    return _WorkerContext(
        k_pairs=ov.k_pairs,
        h_blocks=ov.h_blocks,
        slots_per_block=ov.slots_per_block,
        n_rounds=ov.n_rounds,
        geom=st.geom,
        base_batch=st.base_batch,
    )


def _family_runner(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> _TaskRunner:
    """The runner the three analysis families are collected through.

    At ``W = 1`` this is the ORIGINAL serial path, closure and all — not a
    one-worker special case of the pool. That is deliberate: the W=1 run is the
    regression baseline the byte-identity gate compares against, so it must not
    itself be a new code path.
    """
    if st.workers <= 1:
        return serial_task_runner(_make_closure(cfg, ov, st), observed_pids=st.worker_pids)
    return parallel_task_runner(_worker_context(ov, st), st.workers, observed_pids=st.worker_pids)


def _identity_baseline_outcome(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> int:
    """``--record-identity-baseline``: measure the W=1 probe digests, seal them,
    and exit off-contract. No family is collected and no verdict is produced."""
    serial = serial_task_runner(
        _make_closure(cfg, ov, st, persist=False), observed_pids=st.worker_pids
    )
    rows = run_identity_probe(ov, serial_run=serial, poolable_run=serial)
    payload = identity_baseline_payload(ov, st, rows)
    path = _identity_baseline_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    baseline_sha = write_sealed(path, payload)
    param_file = seal_parameter_file(cfg, st.param_set)
    st.identity_attestation = {
        "baseline_path": str(path),
        "baseline_sha256": baseline_sha,
        "workers": 1,
        "n_probe_corpora": len(rows),
        "result": "recorded",
        "probe": rows,
    }
    record = build_manifest(
        artifacts={
            IDENTITY_BASELINE_FILE_NAME: baseline_sha,
            PARAMETER_FILE_NAME: param_file["sha256"],
        },
        binding_cell=None,
        param_sha=st.param_sha,
        attempt=st.attempt,
        metadata={
            "mode": "identity_baseline",
            "parameter_file": param_file,
            **_common_metadata(cfg, st),
        },
    )
    write_sealed(cfg.out_dir / MANIFEST_FILE_NAME, {"attempts": [*st.prior_attempts, record]})
    print(IDENTITY_BASELINE_BANNER)
    print(json.dumps({"baseline": str(path), "probe": rows}, indent=2))
    return IDENTITY_BASELINE_EXIT


def _identity_baseline_rows_outcome(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> int:
    """Amendment 3 §6: record the six probe corpora AS ROWS at W=1, publish
    them read-only into custody, and exit off-contract.

    The publication is seal-then-rename: everything is generated into a staging
    SIBLING of the target and the directory is renamed into place only after its
    manifest is sealed, so a refusal — or a crash — never leaves a partial
    baseline at the path a launch will read. Both the target and the staging
    path must not already exist; neither is ever removed, because a directory
    that is already there is either a previous baseline (which §4 says is
    written once) or something that is not this driver's to delete.

    Two refusals sit between generation and the seal:

    * the parent re-loads each just-written snapshot through the strict loader
      and re-canonicalizes it, and refuses unless the bytes agree with what the
      generating worker computed. A loader/canonicalizer divergence therefore
      cannot be SEALED, only refused — the recording is where that has to be
      caught, since after publication both sides of every future comparison run
      through the same code.
    * the driver's and the A9 modules' sha256 are re-read UNCACHED at the end
      and must equal the start reads. ~7.4 h is long enough for a ``git pull``
      to land under a running process; that happened on 2026-09-05 19:11:57.
    """
    target = _identity_baseline_dir(cfg)
    staging = target.with_name(target.name + IDENTITY_BASELINE_STAGING_SUFFIX)
    if target.exists():
        raise StructuralRefusal(
            f"Amendment 3 §4(c): the identity baseline directory {target} already exists. A "
            "baseline is written ONCE into a fresh custody location — overwriting one would "
            "destroy the artifact some prior launch was gated against. Choose a new location",
            precondition="byte_identity",
        )
    if staging.exists():
        # Never removed for us by us: a staging directory that is ALREADY there
        # when a recording starts was left by a process this one killed nothing
        # of — a SIGKILL'd recorder, or another writer entirely — and deleting
        # someone else's unsealed corpora to make room is not this driver's
        # call. A staging directory THIS run creates is cleaned up in the
        # finally below, so the ordinary refusal path leaves nothing to trip on.
        raise StructuralRefusal(
            f"Amendment 3 §4(c): the staging directory {staging} already exists — a killed "
            "recording left it, or something else owns that path. It is not removed "
            "automatically; inspect it and move it aside",
            precondition="byte_identity",
        )
    driver_start = _driver_sha_uncached()
    modules_start = _a9_module_shas_uncached()
    recorded_at = datetime.now(UTC).isoformat()
    stage_root = cfg.out_dir / IDENTITY_PROBE_STAGE_DIR
    records: list[dict[str, Any]] = []
    try:
        serial = serial_task_runner(
            _make_closure(cfg, ov, st, persist=False, probe_root=stage_root),
            observed_pids=st.worker_pids,
        )
        rows, records = _run_identity_probe_records(
            ov, serial_run=serial, poolable_run=serial, content_bytes=True
        )
        slots = _identity_probe_slots(ov)
        plan_serial, plan_poolable = identity_probe_plan(ov, content_bytes=True)
        plan = [*plan_serial, *plan_poolable]
        staging.mkdir(parents=True)
        for position, (task, slot, rec) in enumerate(zip(plan, slots, records, strict=True)):
            subject = f"probe{position:02d} {task.family} r={task.index} cell={task.cell}"
            error = rec.get("content_error")
            if error:
                raise StructuralRefusal(str(error), precondition="byte_identity")
            stem = _probe_stem(task.index, task.cell)
            source = stage_root / stem / "corpus_snapshot.jsonl"
            data = source.read_bytes()
            # re-read through the SAME strict loader, re-canonicalize in the
            # PARENT, and require agreement with the worker. Deliberately a
            # refusal and not an `assert`: `-O` strips asserts, and run()'s
            # `except Exception` would seal an AssertionError as
            # `internal_error` — "the instrument broke" rather than "the
            # instrument disagreed with itself", which is the finding.
            reloaded = _load_baseline_corpus(source, ov, subject=subject)
            parent_bytes = canonical_content_bytes(reloaded.rows, where=f"reloaded {subject}")
            if parent_bytes != rec.get("content_bytes"):
                raise StructuralRefusal(
                    f"Amendment 3 §6: {subject}: the canonical content the generating worker "
                    "computed differs from what the parent computes after re-loading the "
                    "same snapshot through the strict loader — "
                    f"{_first_content_difference(parent_bytes, rec.get('content_bytes') or b'')}"
                    ". A loader/canonicalizer divergence must never be sealed: after "
                    "publication both sides of every comparison run through this code",
                    precondition="byte_identity",
                )
            if rec.get("instrument_shas") != [driver_start[:16]]:
                raise StructuralRefusal(
                    f"Amendment 3 §6: {subject}: rows carry instrument_sha "
                    f"{rec.get('instrument_shas')!r}, not the driver hashed at recording "
                    f"start ({driver_start[:16]!r}) — a deploy landed mid-record",
                    precondition="byte_identity",
                )
            name = f"probe{position:02d}_{stem}.jsonl"
            # a byte COPY: the published file is exactly what make_corpus wrote,
            # never a re-serialization, so nothing about this driver's JSON
            # settings can enter the artifact
            (staging / name).write_bytes(data)
            slot["file"] = name
        driver_end = _driver_sha_uncached()
        modules_end = _a9_module_shas_uncached()
        if driver_end != driver_start or modules_end != modules_start:
            raise StructuralRefusal(
                f"Amendment 3 §6: the instrument moved DURING this recording — driver "
                f"{driver_start[:16]} -> {driver_end[:16]}, a9 modules "
                f"{'unchanged' if modules_end == modules_start else 'CHANGED'}. Refusing to "
                "seal: half these corpora were generated by one instrument and half by "
                "another, and nothing downstream could tell which",
                precondition="byte_identity",
            )
        manifest = _identity_baseline_manifest(
            staging,
            ov,
            slots=slots,
            param_sha=st.param_sha,
            geometry_sha256=st.geometry_sha,
            frozen_surface_sha256=st.frozen_sha,
            driver_sha256_start=driver_start,
            driver_sha256_end=driver_end,
            a9_module_shas_start=modules_start,
            a9_module_shas_end=modules_end,
            amendment_1_sha256=st.amendment.sha256,
            amendment_3_sha256_at_recording=st.amendment_3.doc.sha256,
            recorded_at=recorded_at,
        )
        manifest_sha = write_sealed(staging / IDENTITY_BASELINE_MANIFEST_NAME, manifest)
        for child in sorted(staging.iterdir()):
            child.chmod(0o444)
        staging.chmod(0o555)
        target.parent.mkdir(parents=True, exist_ok=True)
        # atomic publication: a partial recording never appears at `target`
        os.rename(staging, target)
    finally:
        # ALWAYS, not only on success. A refusal that left six full unsealed
        # corpora in the working set would leave gigabytes nothing records and
        # nothing reads (they sit outside out_dir/corpora, so
        # `persisted_corpora_shas` never sees them either) — and a staging
        # directory left behind would additionally make the RETRY refuse on the
        # "already exists" rule above, so the operator would have to clean up
        # after a refusal before being allowed to act on it. The successful path
        # renames `staging` away, so this only ever fires on the refusal path,
        # and only on a directory this run created.
        shutil.rmtree(stage_root, ignore_errors=True)
        if staging.exists():
            staging.chmod(0o755)
            shutil.rmtree(staging, ignore_errors=True)
        # megabytes per corpus; nothing sealed may carry them
        for rec in records:
            rec.pop("content_bytes", None)
    param_file = seal_parameter_file(cfg, st.param_set)
    st.identity_attestation = {
        "baseline_dir": str(target),
        "baseline_manifest_sha256": manifest_sha,
        "workers": 1,
        "n_probe_corpora": len(rows),
        "result": "recorded_rows",
        "regime": "stored_rows",
        "identity_probe_stage_removed": not stage_root.exists(),
        "probe": rows,
    }
    record = build_manifest(
        artifacts={
            IDENTITY_BASELINE_MANIFEST_NAME: manifest_sha,
            PARAMETER_FILE_NAME: param_file["sha256"],
        },
        binding_cell=None,
        param_sha=st.param_sha,
        attempt=st.attempt,
        metadata={
            "mode": "identity_baseline_rows",
            "parameter_file": param_file,
            **_common_metadata(cfg, st),
        },
    )
    write_sealed(cfg.out_dir / MANIFEST_FILE_NAME, {"attempts": [*st.prior_attempts, record]})
    print(IDENTITY_BASELINE_BANNER)
    print(json.dumps({"baseline_dir": str(target), "probe": rows}, indent=2))
    # the value the operator copies into the addendum sidecar's own field
    print(f"{SIGNATURE_MANIFEST_SHA_KEY}: {manifest_sha}")
    return IDENTITY_BASELINE_EXIT


def _run_families(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> int:
    fams = analysis_families(ov)
    make = _make_closure(cfg, ov, st)
    run_tasks = _family_runner(cfg, ov, st)

    # ---- Amendment 1 §2.1 byte-identity gate, BEFORE any family -----------
    # Only at W > 1, because at W = 1 there is nothing to prove: the run IS the
    # baseline path. The probe regenerates its corpora without persisting them,
    # so it can never overwrite the two §4.3-retained ledgers.
    if st.workers > 1:
        # Amendment 3 §5.1 replaces the comparison SUBJECT — stored rows rather
        # than provenance-bearing digests — and nothing else about this call.
        gate = identity_gate_stored_rows if st.amendment_3.in_force else identity_gate
        st.identity_attestation = gate(
            cfg,
            ov,
            st,
            serial_run=serial_task_runner(_make_closure(cfg, ov, st, persist=False)),
            poolable_run=run_tasks,
        )

    # ---- §3.1 derivation: r=0 re-dosed at each nuisance cell (CRN) --------
    # SERIAL ISLAND (Amendment 1 §2.1), and never a pool task at any W: the
    # three cells consume ONE continuing bootstrap stream in registered grid
    # order, so dividing them across workers would change the derived τ. This
    # loop is the reason the §2.2 projection carries an undivided S term.
    # ONE continuing bootstrap stream, from the single §4.3-registered
    # bootstrap seed, consumed cell by cell in NUISANCE_CELLS' registered grid
    # order — the three cells' resamples are therefore serially dependent
    # draws of one stream, not independent per-cell streams and not CRN across
    # cells. Neither of those was ever registered (§4.3 pins one bootstrap
    # seed, not a per-cell recipe), and §3.3's winner's-curse note already
    # anticipates that τ_min is a max over noisy cells.
    boot_rng = random.Random(bootstrap_seed())
    per_cell_q90: dict[float, float] = {}
    per_cell_detail: dict[str, Any] = {}
    # the sacrificial record rides its OWN key in c4_seam_verification.json;
    # duplicating it into per_corpus would silently make r=1001 look like a
    # member of an analysis family it is asserted out of (§4.3)
    seam_records: list[dict[str, Any]] = []
    derivation_corpora: dict[float, A7Corpus] = {}
    for cell in NUISANCE_CELLS:
        corpus = make(DERIVATION_INDEX, cell=cell, drift=None)
        seam_records.append(
            seam_round_trip(corpus, index=DERIVATION_INDEX, family="derivation", cell=cell)
        )
        boots = stratified_cluster_bootstrap(corpus, b=ov.b_resamples, rng=boot_rng)
        cell_q90 = q90(boots)
        per_cell_q90[cell] = cell_q90
        per_cell_detail[str(cell)] = {
            "tau_min_cell": cell_q90,
            "bootstrap": {
                "b": ov.b_resamples,
                "median": _quantile(boots, 0.50),
                "p90": _quantile(boots, 0.90),
                "p95": _quantile(boots, 0.95),
            },
            "ecdf_density_at_q90": ecdf_density_at_q90(boots),
            "observed_d_max": seam_records[-1]["d_max"],
            "icc": block_icc(corpus),
        }
        derivation_corpora[cell] = corpus

    tau_min, tau, binding_cell = derive_tau(per_cell_q90)

    # ---- §3.3's derivation CHECKPOINT -------------------------------------
    # §3.3 requires the binding cell "recorded in manifest.json the moment the
    # derivation completes". Sealing it only at the end of the run makes that
    # record conditional on the ~3,200 corpora that follow succeeding: a
    # refusal in any later family would then report an attempt with
    # binding_cell=null, as though the derivation had never run — and the r=0
    # corpora on disk would have no sealed statement of what was derived from
    # them. So the derivation artifact and an in-progress attempt record are
    # written HERE; the end-of-run finalization rewrites the same attempt
    # (same number, same prior lineage) with the completed record.
    st.binding_cell = binding_cell
    st.artifacts["c4_derivation.json"] = write_sealed(
        cfg.out_dir / "c4_derivation.json",
        {
            "per_cell": per_cell_detail,
            "tau_min": tau_min,
            "tau": tau,
            "binding_cell": binding_cell,
            "b_resamples": ov.b_resamples,
            "seeds": {
                "master": A9_MASTER_SEED,
                "derivation_corpus": seed_for(DERIVATION_INDEX),
                "bootstrap": bootstrap_seed(),
                "sacrificial_corpus": seed_for(SACRIFICIAL_INDEX),
            },
            "frozen_surface_sha256": st.frozen_sha,
            "geometry_sha256": st.geometry_sha,
        },
    )
    _checkpoint_manifest(cfg, st)

    # ---- §3.3 H0 + §3.5 H1 + §3.6 H1' -------------------------------------
    h0 = collect_h0_family(
        fams["h0"],
        binding_cell=binding_cell,
        tau=tau,
        run=run_tasks,
        b_resamples=ov.b_resamples,
        tau_hat_corpora=ov.tau_hat_corpora,
    )
    h1 = collect_drift_family(
        fams["h1"],
        tau=tau,
        drift=DriftSpec(kind="parity_asymmetric", stream=DRIFT_STREAM, delta=DELTA_DETECT),
        family="h1",
        run=run_tasks,
    )
    h1p = collect_drift_family(
        fams["h1_prime"],
        tau=tau,
        drift=DriftSpec(kind="parity_symmetric", stream=DRIFT_STREAM, delta=DELTA_DETECT),
        family="h1_prime",
        run=run_tasks,
    )
    # Amendment 1 §2.1: the DECLARED W is a flag; this is how many OS processes
    # really returned work. The runner tallied them as the records came back and
    # STRIPPED the pid from each one; the manifest reads the live tally
    # (len(st.worker_pids)) directly, so nothing needs assigning here.
    # when the binding cell IS 1.0x, h0["one_x"] holds the very same records
    # as h0["binding"] (no re-dose happened) — writing them twice would
    # inflate per_corpus with records no second corpus ever produced, so the
    # aliasing is stated explicitly instead (see "one_x" below)
    groups = [h0["binding"]]
    if h0["re_dosed"]:
        groups.append(h0["one_x"])
    groups += [h1["records"], h1p["records"]]
    for group in groups:
        seam_records.extend(rec["seam"] for rec in group)

    ff_gate = h0["ff_gate"]
    pow_ = h1["rate"]
    outcome = verdict(tau_min=tau_min, tau=tau, ff_gate=ff_gate, pow_=pow_)

    # ---- §6.3 artifacts ---------------------------------------------------
    perm_rng = random.Random(_diagnostic_seed("permutation", binding_cell))
    permutation_q90 = permutation_null_q90(
        derivation_corpora[binding_cell], n_perm=ov.resolved_n_perm(), rng=perm_rng
    )

    marginal_d: dict[str, dict[str, float | None]] = {}
    for stream in A7_STREAMS:
        for cls in A7_COMPOSITION_CLASSES:
            key = (stream, cls)
            marginal_d[f"{stream}/{cls}"] = summarize(
                [rec["d_values"][key] for rec in h0["binding"]]
            )

    corr = cross_stream_class_corr([rec["rates"] for rec in h0["one_x"]])

    # c4_derivation.json was sealed at the checkpoint above and its sha already
    # rides st.artifacts — re-writing it here would restate identical bytes
    artifacts = st.artifacts
    artifacts["c4_operating_characteristics.json"] = write_sealed(
        cfg.out_dir / "c4_operating_characteristics.json",
        {
            "binding_cell": binding_cell,
            "tau": tau,
            "n": h0["n_binding"],
            "d_max_binding": _keyed_d_max(h0["binding"]),
            "ff_gate": ff_gate,
            "ff_gate_ci": list(h0["ff_gate_ci"]),
            "ff_one_x": h0["ff_one_x"],
            "ff_one_x_ci": list(h0["ff_one_x_ci"]),
            "re_dosed_at_1.0x": h0["re_dosed"],
            "icc_binding": [rec["icc"] for rec in h0["binding"]],
            "icc_one_x": [rec["icc"] for rec in h0["one_x"]],
        },
    )
    artifacts["c4_power.json"] = write_sealed(
        cfg.out_dir / "c4_power.json",
        {
            "delta_detect": DELTA_DETECT,
            "cell": 1.0,
            "drift": h1["drift"],
            "n": h1["n"],
            "d_max": _keyed_d_max(h1["records"]),
            "pow": pow_,
            "pow_ci": list(h1["ci"]),
            "pow_floor": POW_FLOOR,
        },
    )
    artifacts["c4_seam_verification.json"] = write_sealed(
        cfg.out_dir / "c4_seam_verification.json",
        {
            "sacrificial": st.seam,
            "per_corpus": seam_records,
            "one_x": "distinct_records_in_per_corpus" if h0["re_dosed"] else "same_as_binding",
        },
    )
    artifacts["c4_diagnostics.json"] = write_sealed(
        cfg.out_dir / "c4_diagnostics.json",
        {
            "monotone_null_rate": {
                "binding_cell": _rate([rec["monotone_fired"] for rec in h0["binding"]]),
                "1.0x": _rate([rec["monotone_fired"] for rec in h0["one_x"]]),
            },
            "composite_null_rate": {
                "1.0x_at_adopted_tau": _rate([rec["composite_fired"] for rec in h0["one_x"]]),
                "binding_cell_at_adopted_tau": _rate(
                    [rec["composite_fired"] for rec in h0["binding"]]
                ),
                "note": (
                    "the §7.2 claim rule reads the 1.0x number: the deployed gate is the OR "
                    "of the split-half and strictly-monotone prongs, so a calibrated "
                    "split-half beside an uncalibrated monotone half may not be quoted as a "
                    "calibrated check"
                ),
            },
            "discordant_pairs": h0["discordant_pairs"],
            "pow_prime": {
                "rate": h1p["rate"],
                "ci": list(h1p["ci"]),
                "n": h1p["n"],
                "drift": h1p["drift"],
                "same_cell_comparator_ff_1.0x": h0["ff_one_x"],
                "same_cell_comparator_ci": list(h0["ff_one_x_ci"]),
            },
            "cross_stream_class_corr": {
                f"{cls}|{s1}|{s2}": finite_or_none(v) for (cls, s1, s2), v in corr.items()
            },
            "marginal_d_by_stream_class": marginal_d,
            "tau_hat_spread": {
                "n_corpora": len(h0["tau_hats"]),
                "values": h0["tau_hats"],
                **{f"summary_{k}": v for k, v in summarize(h0["tau_hats"]).items()},
            },
            "permutation_null_q90": {
                "value": permutation_q90,
                "n_perm": ov.resolved_n_perm(),
                "cell": binding_cell,
                "bootstrap_q90": per_cell_q90[binding_cell],
            },
        },
    )

    deciding = _deciding_quantity(outcome, tau_min=tau_min, ff_gate=ff_gate, pow_=pow_)
    verdict_obj = {
        "verdict": outcome,
        "deciding_quantity": deciding["quantity"],
        "deciding_value": deciding["value"],
        "deciding_threshold": deciding["threshold"],
        "fired_sub_conditions": deciding["fired"],
        "tau_min": tau_min,
        "tau": tau,
        "binding_cell": binding_cell,
        "ff_gate": ff_gate,
        "ff_one_x": h0["ff_one_x"],
        "pow": pow_,
        "note": deciding["note"],
    }
    _write_outcome(
        cfg,
        verdict_obj=verdict_obj,
        artifacts=artifacts,
        binding_cell=binding_cell,
        param_set=st.param_set,
        param_sha=st.param_sha,
        attempt=st.attempt,
        prior_attempts=st.prior_attempts,
        metadata={
            "mode": "full",
            **_common_metadata(cfg, st),
            "n_corpora_generated": _generated_count(ov, h0),
        },
    )
    print(json.dumps(verdict_obj, indent=2))
    return exit_code_for(outcome)


def _generated_count(ov: _TestOverrides, h0: dict[str, Any]) -> int:
    """Actual generation-equivalents spent: sacrificial + derivation (one per
    nuisance cell) + H₀ at the binding cell + the H₀ re-dose IF the binding cell
    was not already 1.0× + H₁ + H₁′."""
    redose = int(h0["n_one_x"]) if h0["re_dosed"] else 0
    return 1 + len(NUISANCE_CELLS) + int(h0["n_binding"]) + redose + ov.r1 + ov.r1_prime


def _keyed_d_max(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """§6.3's ``d_max`` values, each carrying the corpus index that produced
    it. Registered §6.3 asks only for "the d_max values"; keying them is
    additive, and it is what makes an r-to-value correspondence readable from
    the artifact rather than inferred from list position (a positional list
    silently re-associates if the family order ever changes)."""
    return [{"r": rec["index"], "d_max": rec["d_max"]} for rec in records]


def _rate(flags: Sequence[bool]) -> float | None:
    return (sum(1 for f in flags if f) / len(flags)) if flags else None


def _deciding_quantity(
    outcome: str, *, tau_min: float, ff_gate: float, pow_: float
) -> dict[str, Any]:
    """§7.1/§7.4: name the quantity that decided, and — on INVALID — report
    EVERY sub-condition that fired, because which one fired is itself
    informative (a band breach implicates the null generator or the forensic;
    an empty window says the check cannot be both correctly sized and
    informative; an FF_gate breach says the bootstrap does not describe this
    design at 48 clusters)."""
    fired: list[str] = []
    if not (VALIDITY_BAND[0] <= tau_min <= VALIDITY_BAND[1]):
        fired.append("validity_band")
    if tau_min > TAU_MAX:
        fired.append("empty_window")
    if not (FF_GATE_INTERVAL[0] <= ff_gate <= FF_GATE_INTERVAL[1]):
        fired.append("ff_gate")
    if outcome == "INVALID":
        first = fired[0] if fired else "unknown"
        value = {"validity_band": tau_min, "empty_window": tau_min, "ff_gate": ff_gate}.get(first)
        threshold = {
            "validity_band": list(VALIDITY_BAND),
            "empty_window": TAU_MAX,
            "ff_gate": list(FF_GATE_INTERVAL),
        }.get(first)
        return {
            "quantity": f"tau_min ({first})" if first != "ff_gate" else "ff_gate",
            "value": value,
            "threshold": threshold,
            "fired": fired,
            "note": "§7.4 — no constant moves; the study is not re-run with new parameters",
        }
    note = (
        "§7.1's POW conjunct is what separates VALID from VALID_BUT_VACUOUS; the band, "
        "window and FF_gate conjuncts all hold. §7.2's non-rehabilitation clause stands "
        "un-overridden by any value of POW."
    )
    return {
        "quantity": "pow",
        "value": pow_,
        "threshold": POW_FLOOR,
        "fired": fired,
        "note": note,
    }


# ============================================================================
# CLI
# ============================================================================


class _RefuseToLaunchParser(argparse.ArgumentParser):
    """``argparse`` whose usage errors exit 1, not its default 2.

    Exit 2 is the getopt usage-error convention — and it is also A9's
    NON-ADOPTION VERDICT code (§6.2). Left at the default, a mistyped flag, a
    missing value or an unknown option would be recorded by every consumer that
    reads only the status as a scientific INVALID/VALID_BUT_VACUOUS: a study
    that never launched, laundered into a study that ran and did not adopt.

    A usage error is a refusal to LAUNCH, so it takes the refusal code. The
    message is prefixed accordingly, because the operator reading stderr needs
    to know the difference too.
    """

    def error(self, message: str) -> Any:  # argparse types this as NoReturn
        self.print_usage(sys.stderr)
        print(
            f"REFUSING TO LAUNCH — {self.prog}: {message}\n"
            "(usage errors exit 1: a refusal to launch, never a §6.2 verdict)",
            file=sys.stderr,
        )
        raise SystemExit(_EXIT_CODES["STRUCTURAL_REFUSAL"])


def _worker_count(raw: str) -> int:
    """``--workers`` values. Rejects anything that is not an integer >= 1.

    There is deliberately NO maximum here: the upper bound is a property of the
    study (``N_gen`` minus the serial island) and of whether Amendment 1 is in
    force at all, neither of which argparse can see. Those refuse in
    :func:`_apply_amendment_1`, as sealed structural refusals with an attempt
    record — a launch-time ``argparse`` error would leave no artifact.
    """
    try:
        n = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--workers must be an integer, got {raw!r}") from None
    if n < 1:
        raise argparse.ArgumentTypeError(f"--workers must be >= 1, got {n}")
    return n


def build_parser() -> argparse.ArgumentParser:
    ap = _RefuseToLaunchParser(
        prog="rsi_a9_c4.py",
        description=(
            "A9 C4 calibration study: derive the composition split-half tolerance on a "
            "fresh pipeline-null corpus family and measure the operating characteristic "
            "of the check it parameterizes. Zero real-LLM calls; CPU only."
        ),
        epilog=(
            "exit codes: 0 = VALID, 1 = structural refusal / internal error / usage "
            "error, 2 = non-adoption verdict (INVALID or VALID_BUT_VACUOUS), "
            f"{FEASIBILITY_ONLY_EXIT} = --feasibility-only completed, "
            f"{IDENTITY_BASELINE_EXIT} = --record-identity-baseline completed (neither "
            "is a verdict; both are outside the registered 0/1/2 contract)\n\n"
            "launch (§6.2 — the contract is a launch PRECONDITION, not a convenience):\n\n"
            + launch_block()
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--out-dir", default="data/research/rsi_a9_c4")
    ap.add_argument("--geometry", default="data/research/rsi_run3/rsi_geometry.npz")
    ap.add_argument(
        "--feasibility-only",
        action="store_true",
        help="run the preconditions incl. the sacrificial-corpus probe, publish the "
        f"projection, and exit {FEASIBILITY_ONLY_EXIT} without collecting any analysis "
        "family (that code is outside the §6.2 verdict contract on purpose)",
    )
    ap.add_argument(
        "--workers",
        type=_worker_count,
        default=1,
        metavar="W",
        help="worker processes for corpus generation (Amendment 1 §2.1; default 1). "
        "W is an EXECUTION property, not a §7.5 parameter: corpus bytes do not depend "
        "on it. Any W > 1 requires the signed amendment AND a recorded W=1 byte-identity "
        "baseline, and refuses without either",
    )
    ap.add_argument(
        "--record-identity-baseline",
        action="store_true",
        help="generate the Amendment 1 §2.1 probe corpora at W=1, seal their digests to "
        f"{IDENTITY_BASELINE_FILE_NAME}, and exit {IDENTITY_BASELINE_EXIT} without "
        "collecting any analysis family (also outside the §6.2 verdict contract)",
    )
    ap.add_argument(
        "--identity-baseline",
        default=None,
        metavar="PATH",
        help="where the W=1 byte-identity baseline is written and read "
        f"(default: <out-dir>/{IDENTITY_BASELINE_FILE_NAME})",
    )
    ap.add_argument(
        "--identity-baseline-dir",
        default=None,
        metavar="PATH",
        help="Amendment 3 stored-row baseline directory. Custody: no default, must sit "
        "outside --out-dir (and not contain it), is written ONCE and sealed read-only. "
        "Required by --record-identity-baseline and by any --workers > 1 launch whenever "
        "Amendment 3 is in force; refuses when it is not",
    )
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    findings = lint_launch_text(ap.epilog or "", source="rsi_a9_c4 --help")
    if findings:  # pragma: no cover - the round-trip is pinned by test
        for f in findings:
            print(f"REFUSING TO LAUNCH — line {f.line}: {f.message}", file=sys.stderr)
        return 1
    # Flag precedence, refused LOUDLY rather than resolved silently. Each of
    # these combinations has a coherent-looking reading in which one flag is
    # simply ignored, and an operator who typed both is entitled to be told that
    # the run is not doing what the command line says.
    if args.feasibility_only and args.record_identity_baseline:
        ap.error(
            "--feasibility-only and --record-identity-baseline are different modes with "
            f"different off-contract exit codes ({FEASIBILITY_ONLY_EXIT} and "
            f"{IDENTITY_BASELINE_EXIT}); run them one at a time"
        )
    if args.identity_baseline and args.feasibility_only and not args.record_identity_baseline:
        ap.error(
            "--identity-baseline is never read under --feasibility-only (the probe prices "
            "the gate but does not run it); drop the flag or run the full study"
        )
    if args.identity_baseline and int(args.workers) == 1 and not args.record_identity_baseline:
        ap.error(
            "--identity-baseline names the file the Amendment 1 §2.1 gate READS at "
            "--workers > 1 and WRITES under --record-identity-baseline; at W=1 with neither "
            "it would be silently ignored"
        )
    if args.identity_baseline_dir and args.feasibility_only:
        ap.error(
            "--identity-baseline-dir is never read under --feasibility-only (the probe "
            "prices the Amendment 3 gate but does not run it); drop the flag or run the "
            "full study"
        )
    if args.identity_baseline_dir and args.identity_baseline:
        ap.error(
            "--identity-baseline (Amendment 1's digest file) and --identity-baseline-dir "
            "(Amendment 3's stored rows) name the two DIFFERENT subjects the §2.1 gate can "
            "compare, and exactly one of them is in force; passing both leaves it to the "
            "signature state which flag was ignored"
        )
    if args.identity_baseline_dir and int(args.workers) == 1 and not args.record_identity_baseline:
        ap.error(
            "--identity-baseline-dir names the directory the Amendment 3 §2.1 gate READS at "
            "--workers > 1 and WRITES under --record-identity-baseline; at W=1 with neither "
            "it would be silently ignored"
        )
    cfg = _RunConfig(
        out_dir=Path(args.out_dir).resolve(),
        geometry=Path(args.geometry).resolve(),
        feasibility_only=bool(args.feasibility_only),
        workers=int(args.workers),
        record_identity_baseline=bool(args.record_identity_baseline),
        identity_baseline=(
            Path(args.identity_baseline).resolve() if args.identity_baseline else None
        ),
        identity_baseline_dir=(
            Path(args.identity_baseline_dir).resolve() if args.identity_baseline_dir else None
        ),
    )
    return run(cfg, _TestOverrides())


if __name__ == "__main__":
    sys.exit(main())
