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

Three things about that contract are easy to get wrong, so they are stated:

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
import hashlib
import importlib
import importlib.util
import json
import math
import random
import shutil
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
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
FEASIBILITY_CEILING_HOURS = 24.0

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

    def resolved_geometry_sha(self) -> str:
        if self.geometry_sha256 is not None:
            return self.geometry_sha256
        return str(a7_driver().FROZEN_GEOMETRY_SHA256)

    def resolved_n_perm(self) -> int:
        return self.b_resamples if self.n_perm is None else self.n_perm


@dataclass(frozen=True)
class _RunConfig:
    """The only operator-facing surface: where to write, which geometry file to
    read, and whether to stop after the probe."""

    out_dir: Path
    geometry: Path
    feasibility_only: bool = False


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

    This is the REGISTERED formula ``1 + 1 + 2R₀ + R₁ + R₁′ = 3,202``, and it is
    the number the §6.1.6 ceiling gates on. It is not the number of corpora the
    run actually generates — see :func:`actual_worst_case_corpus_count`."""
    return 1 + 1 + 2 * ov.r0 + ov.r1 + ov.r1_prime


def actual_worst_case_corpus_count(ov: _TestOverrides) -> int:
    """The generation plan's OWN worst case, DISCLOSED beside the registered
    formula and never in place of it.

    §6.1.6's ``1 + 1 + 2R₀ + R₁ + R₁′`` prices the derivation as ONE corpus, but
    §3.1 step 5 re-doses ``r = 0`` at each of the three nuisance cells, so the
    plan generates it THREE times: ``len(NUISANCE_CELLS) + 1 + 2R₀ + R₁ + R₁′ =
    3,204``, a **+2 corpus** delta (+0.06%, ~0.9 minutes against a 24 h ceiling
    at the registered scale).

    The registered formula stays THE GATE, deliberately. §7.5 forbids moving a
    registered parameter without a signed amendment, and the ceiling test is one
    of them; a driver that silently substituted its own arithmetic for a
    registered literal would be re-parameterizing the study to make it pass a
    fraction harder — the exact failure mode §6.1.6's "never a silent reduction"
    clause exists to block, run in reverse. The honest move is to publish both
    numbers in the artifact of record and let an amendment reconcile them.
    """
    return len(NUISANCE_CELLS) + 1 + 2 * ov.r0 + ov.r1 + ov.r1_prime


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
    *, probe_seconds: float, n_corpora: int, n_corpora_actual: int
) -> dict[str, Any]:
    """§6.1.6: time ONE full corpus, project across the worst-case count, and
    refuse above the 24 h ceiling. The resolution to a refusal is a signed
    amendment raising the budget — never a silent reduction of R₀/R₁/R₁′, which
    is why this function has no knob.

    ``n_corpora`` is the REGISTERED count (§6.1.6's ``1 + 1 + 2R₀ + R₁ + R₁′``)
    and is the ONLY input to the projection and the gate. ``n_corpora_actual``
    is the generation plan's own worst case
    (:func:`actual_worst_case_corpus_count`), recorded beside it as a disclosure
    and reaching neither — see that function for the +2-corpus delta and why the
    registered formula is kept as the gate."""
    projected_hours = probe_seconds * n_corpora / 3600.0
    rec = {
        "probe_seconds": probe_seconds,
        "n_corpora_worst_case": n_corpora,
        "n_corpora_actual_worst_case": n_corpora_actual,
        "projected_hours": projected_hours,
        "ceiling_hours": FEASIBILITY_CEILING_HOURS,
    }
    if projected_hours > FEASIBILITY_CEILING_HOURS:
        raise StructuralRefusal(
            f"feasibility: {n_corpora} corpora x {probe_seconds:.3f}s = "
            f"{projected_hours:.2f} h exceeds the {FEASIBILITY_CEILING_HOURS} h ceiling "
            "(§6.1.6 / A9-Q3) — the resolution is a signed amendment, never a smaller study",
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
        ordered = sorted(
            rows.values(),
            key=lambda r: (
                r["stream"],
                r["round"],
                r["collection_index"],
                r["block"],
                r["slot"],
            ),
        )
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
        _A9_MODULE_SHAS = out
    return _A9_MODULE_SHAS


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


def collect_h0_family(
    indices: Iterable[int],
    *,
    binding_cell: float,
    tau: float,
    make: Callable[..., A7Corpus],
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
    """
    idx = list(indices)
    same = binding_cell == 1.0
    binding_recs: list[dict[str, Any]] = []
    one_x_recs: list[dict[str, Any]] = []
    tau_hats: list[float] = []
    for i, r in enumerate(idx):
        corpus = make(r, cell=binding_cell, drift=None)
        rec = reduce_corpus(corpus, tau=tau, index=r, family="h0", cell=binding_cell)
        binding_recs.append(rec)
        if i < tau_hat_corpora and b_resamples > 0:
            rng = random.Random(_diagnostic_seed("tau-hat", r))
            boots = stratified_cluster_bootstrap(corpus, b=b_resamples, rng=rng)
            # the same ceil-after-float-dust class `a9_stats.derive_tau`
            # de-dusts: report-only here, but it is the SAME quantity read off
            # the same artifact, so it must be quantized the same way or the
            # spread diagnostic disagrees with the τ it is a spread AROUND
            tau_hats.append(math.ceil(_dedust(q90(boots)) * 1000) / 1000)
        del corpus
        if same:
            one_x_recs.append(rec)
        else:
            redose = make(r, cell=1.0, drift=None)
            one_x_recs.append(reduce_corpus(redose, tau=tau, index=r, family="h0_1.0x", cell=1.0))
            del redose
    if len(one_x_recs) != len(binding_recs):  # pragma: no cover - defensive
        raise StructuralRefusal(
            f"H0 re-dose family is short ({len(one_x_recs)} of {len(binding_recs)}) — "
            "§6.1.6 makes both dose families mandatory",
            precondition="h0_re_dose",
        )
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
    make: Callable[..., A7Corpus],
) -> dict[str, Any]:
    """§3.5 (H₁, parity-asymmetric) and §3.6 (H₁′, parity-symmetric). Both are
    pinned at the 1.0× deployed-null cell: POW is the DEPLOYED check's power,
    and τ is the adopted constant regardless of which cell derived it."""
    recs: list[dict[str, Any]] = []
    for r in indices:
        corpus = make(r, cell=1.0, drift=drift)
        recs.append(reduce_corpus(corpus, tau=tau, index=r, family=family, cell=1.0))
        del corpus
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

    Pure path computation: ``Path.resolve()`` + ``is_relative_to``, no
    ``exists()`` test, so an out-dir under a not-yet-created sealed root
    refuses too (that is exactly the case that would CREATE it). Nothing is
    written on this refusal — writing is the thing being refused.
    """
    sealed = (ov.resolved_sealed_root() / SEALED_CORPUS_REL).resolve()
    for label, raw in (("out_dir", cfg.out_dir), ("geometry", cfg.geometry)):
        path = Path(raw).resolve()
        if path == sealed or path.is_relative_to(sealed):
            raise StructuralRefusal(
                f"SEALED-CORPUS ISOLATION: --{label.replace('_', '-')} {path} resolves to or "
                f"under the sealed run-4 corpus at {sealed}. §4.4 — the sealed corpus is never "
                "an input and is never written to; nothing has been created",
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
    st.feasibility = feasibility_record(
        probe_seconds=float(st.seam["probe_seconds"]),
        n_corpora=worst_case_corpus_count(ov),
        n_corpora_actual=actual_worst_case_corpus_count(ov),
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
    for name in PRECONDITION_ORDER:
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
        "frozen_surface_sha256": dict(st.frozen_sha),
        "geometry_sha256": st.geometry_sha,
        "prereg_sha256": st.prereg_sha,
        "feasibility": dict(st.feasibility),
        "driver_sha256": _driver_sha(),
        "a9_module_shas": dict(_a9_module_shas()),
        "persisted_corpora": persisted_corpora_shas(cfg),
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
    st = _Preflight()
    try:
        _preflight(cfg, ov, st)
        if cfg.feasibility_only:
            return _feasibility_only_outcome(cfg, st)
        return _run_families(cfg, ov, st)
    except StructuralRefusal as exc:
        return _seal_refusal(cfg, ov, st, exc)
    except Exception as exc:  # noqa: BLE001 — sealed, not swallowed
        return _seal_refusal(cfg, ov, st, _internal_refusal(exc))


def _run_families(cfg: _RunConfig, ov: _TestOverrides, st: _Preflight) -> int:
    fams = analysis_families(ov)
    corpora_dir = cfg.out_dir / "corpora"

    def make(index: int, *, cell: float, drift: DriftSpec | None) -> A7Corpus:
        persist = None
        if index == DERIVATION_INDEX:
            persist = corpora_dir / f"r{index}_cell{cell}x"
        return make_corpus(
            index=index,
            cell=cell,
            drift=drift,
            ov=ov,
            geom=st.geom,
            base_batch=st.base_batch,
            persist_dir=persist,
        )

    # ---- §3.1 derivation: r=0 re-dosed at each nuisance cell (CRN) --------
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
        make=make,
        b_resamples=ov.b_resamples,
        tau_hat_corpora=ov.tau_hat_corpora,
    )
    h1 = collect_drift_family(
        fams["h1"],
        tau=tau,
        drift=DriftSpec(kind="parity_asymmetric", stream=DRIFT_STREAM, delta=DELTA_DETECT),
        family="h1",
        make=make,
    )
    h1p = collect_drift_family(
        fams["h1_prime"],
        tau=tau,
        drift=DriftSpec(kind="parity_symmetric", stream=DRIFT_STREAM, delta=DELTA_DETECT),
        family="h1_prime",
        make=make,
    )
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
            f"{FEASIBILITY_ONLY_EXIT} = --feasibility-only completed (NOT a verdict; "
            "outside the registered 0/1/2 contract)\n\n"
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
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    findings = lint_launch_text(ap.epilog or "", source="rsi_a9_c4 --help")
    if findings:  # pragma: no cover - the round-trip is pinned by test
        for f in findings:
            print(f"REFUSING TO LAUNCH — line {f.line}: {f.message}", file=sys.stderr)
        return 1
    cfg = _RunConfig(
        out_dir=Path(args.out_dir).resolve(),
        geometry=Path(args.geometry).resolve(),
        feasibility_only=bool(args.feasibility_only),
    )
    return run(cfg, _TestOverrides())


if __name__ == "__main__":
    sys.exit(main())
