"""The equities draw-series contract — ONE definition, TWO writers.

WHY THIS IS A MODULE AND NOT A SCRIPT

`scripts/harvest_equities_draws.py` back-fills this series by walking artifacts
on disk. `EquitiesModelTrainer` appends to it live at the end of every run. Both
must agree EXACTLY on what a row is and what identifies it, because `draw_id` is
what makes a live row and a later harvest of the same artifact collapse to ONE
row instead of two — and `replicate_group` is what a consumer collapses on
before taking a moment. Two implementations of an identity hash do not stay
equal; they drift, and a drifted hash SPLITS one observation into two, which
biases the dispersion NARROW. The consuming decision (TODOS VS-20) derives a
halt floor as `reference - k*sd`, so narrower means a higher floor and a healthy
book halted. That failure would be silent and permanent, because the series is
append-only.

So the contract lives here and the script is a CLI over it.

IMPORT WEIGHT. This module is stdlib plus `sibyl.build`, which is itself pure
stdlib and deliberately does no eager subprocess at import. Importing this module
does pull `sibyl.domains.equities.__init__` (~0.4s, pandas) which a metadata
reader does not need — the original script avoided that deliberately. That cost
is accepted: a slow import is recoverable, a drifted identity hash in an
append-only safety input is not. Nothing here imports the trainer, so there is no
cycle.

CODE IDENTITY IS RECORDED, NEVER HASHED. See :data:`CODE_BUILD_FIELD`. A row says
which build computed it so a reader can SEGMENT on feature-code regime; the value
is deliberately outside `draw_id`/`replicate_group`, because a provenance stamp
inside an identity digest expires the reference on every deploy.

WHAT IS DELIBERATELY DUPLICATED. `CURRENT_BASIS` restates
`trainer.SAMPLING_BASIS` rather than importing it, because importing the trainer
would drag LightGBM and the whole feature stack in, and would make this module a
cycle. It is pinned by test instead — the same pinned-by-test-not-import
convention used elsewhere in the repo.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import socket
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.build import build_sha_pinned

CURRENT_BASIS = "shared_calendar_cross_section"

#: Bases known to be retired. Pre-ADR-028 artifacts carry NO stamp at all
#: (they predate the field), so in practice they land in ``basis_absent``;
#: these names exist so that a stamped retired artifact is classified as
#: retired rather than as merely unrecognised.
RETIRED_BASES = frozenset({"per_ticker_phase", "per_ticker_phase_sampling"})

#: Directories the walk could not read. Collected rather than raised so one
#: bad mode does not lose every good draw, and reported rather than swallowed so
#: it is never a silent gap in an append-only series.
_UNREADABLE_DIRS: list[tuple[Path, OSError]] = []

SCHEMA_VERSION = 1
HARVESTER_VERSION = 1

#: THE WRITERS. `source_kind` is a parameter, not a module global, because there
#: are two of them and a global would have to be reassigned by whichever imported
#: last. A reader uses it to tell a back-filled row from one written at training
#: time; they are the same measurement, so they share a `draw_id` and collapse.
SOURCE_HARVEST = "harvested_from_disk"
SOURCE_LIVE = "live_retrain"


class SkipReason:
    """Every way an artifact can fail to enter the series."""

    METADATA_MISSING = "metadata_missing"
    METADATA_UNREADABLE = "metadata_unreadable"
    BASIS_ABSENT = "basis_absent"
    BASIS_RETIRED = "basis_retired"
    BASIS_UNRECOGNISED = "basis_unrecognised"
    RANK_IC_ABSENT = "rank_ic_absent"
    #: `metrics.basis` says corrected, but `artifact_trained_on_basis` says the
    #: model was TRAINED on the retired one. A re-score, not a retrain.
    TRAINED_ON_RETIRED_BASIS = "trained_on_retired_basis"
    #: A superseded rerun, named as such on disk. It is not a draw.
    SUPERSEDED = "superseded"
    #: Present but not a finite real in [-1, 1] — NaN, a string, a bool.
    RANK_IC_INVALID = "rank_ic_invalid"
    #: `n_periods` is absent or zero: the trainer scored nothing and its
    #: rank_ic is a sentinel, not a measurement.
    NO_MEASUREMENT = "no_measurement"
    #: `metrics` exists but is not an object. Distinct from "no basis stamp".
    METRICS_NOT_AN_OBJECT = "metrics_not_an_object"


# ---------------------------------------------------------------------------
# Field vocabulary
# ---------------------------------------------------------------------------

#: Fields hashed into the draw identity. Chosen to be path-independent so that
#: archiving an artifact (``models/x`` -> ``models/_archive/x``) and
#: re-harvesting does NOT mint a second row for the same training run — the
#: real lifecycle in this repo, where weekly books are swept into ``_archive/``
#: and would otherwise be double-counted. ``trained_at`` is what separates two
#: otherwise byte-identical runs (the VS-10 determinism replicates a/b differ
#: in nothing else).
IDENTITY_FIELDS: tuple[str, ...] = (
    "trained_at",
    "rank_ic",
    "rank_ic_ir",
    "n_periods",
    "n_features",
    "basis",
    "model_type",
    "target_horizon_days",
    "random_state",
    "best_iteration",
    # THE ARM. Without it, a baseline and a treatment fit that tie on every
    # metric share a replicate_group and a consumer following the docstring
    # ("collapse before computing dispersion") destroys the pairing and discards
    # a real draw. That tie is not hypothetical: it is the pre-declared
    # degenerate VS-10 case where Boruta keeps zero meta columns, in which the
    # two arms are the same model and produce identical numbers.
    "use_meta_features",
    # DO NOT ADD `code_build_sha` HERE. It is a recorded provenance field, not a
    # component of identity, and the difference is load-bearing — see
    # CODE_BUILD_FIELD. A build stamp inside an identity digest forks the
    # replicate groups on every deploy, so the series can never accumulate and a
    # reference measurement expires the moment anything merges. This repo has
    # already paid for that lesson once (`instrument_sha` folded into an A9
    # corpus-row digest: a merge landing 1h56m into a 7.4-hour baseline
    # invalidated it with zero draws moved). Pinned by
    # `test_identity_is_unchanged_by_a_differing_build_sha`.
)

#: Provenance/config fields read from the metadata ROOT. Absence is recorded.
_ROOT_FIELDS: tuple[str, ...] = (
    "n_features",
    "n_features_original",
    "model_type",
    "target_horizon_days",
    "trained_at",
    "random_state",
    "best_iteration",
    "use_early_stopping",
    "lgbm_deterministic",
    "data_end_date",
    "training_time_seconds",
)

#: Fields read from the ``metrics`` sub-object. Absence is recorded.
_METRIC_FIELDS: tuple[str, ...] = (
    "rank_ic",
    "rank_ic_std",
    "rank_ic_ir",
    "hit_rate",
    "n_periods",
    "use_meta_features",
)

#: ADR-028 re-score annotations — THE NAMES THAT ACTUALLY EXIST.
#:
#: The first version of this tuple was four guesses and one hit:
#: ``artifact_rank_ic_on_basis``, ``artifact_ir_on_basis``, ``artifact_basis``
#: and ``gate_bar_ir`` are written by NOTHING in this repo, so every artifact
#: reported them null-and-absent forever, padding the honest-absence list with
#: names that could never be present. Meanwhile ``models/equities_v7`` carries
#: ``gate_bar_rank_ic_ir = 1.88`` and the harvester looked for ``gate_bar_ir``,
#: so a value that WAS there was recorded as missing — an untruth in the one
#: mechanism a reader trusts to separate "unknown" from "zero".
#:
#: ``artifact_trained_on_basis`` / ``artifact_scored_on_basis`` are the pair that
#: matters most: they are the only bytes distinguishing a re-score of a
#: retired-basis-TRAINED model from a native corrected-basis retrain, and they
#: were not read at all. See :func:`classify_measurement_kind`.
_ON_BASIS_FIELDS: tuple[str, ...] = (
    "artifact_trained_on_basis",
    "artifact_scored_on_basis",
    "rebaselined_at",
    "gate_bar_rank_ic",
    "gate_bar_rank_ic_ir",
)


# ---------------------------------------------------------------------------
# Code identity — WHICH FEATURE-CODE REGIME COMPUTED THIS DRAW
# ---------------------------------------------------------------------------

#: The row field naming the git sha of the code that computed this draw.
#:
#: WHY. `basis` says how the metric was SAMPLED; nothing said what the FEATURES
#: were. PR #2115 changes gkx market-relative feature values — a naive `as_of`
#: carrying a time now resolves to an exact-instant cut instead of being refused,
#: so `beta`, `beta_squared`, `coskewness` and `downside_beta` get a populated SPY
#: block where they previously got an empty one. Draws computed either side of
#: that merge are two different measurement processes, and pooling them into one
#: `sd` is exactly what this series exists to prevent: the consuming decision
#: (TODOS VS-20) derives a halt floor as `reference - k*sd`, the revalidation
#: gate's next fire is 2026-10-01, and NARROW is the dangerous direction.
#:
#: WHY IT IS NOT IN :data:`IDENTITY_FIELDS`. A stamp folded into an identity
#: digest forks the identity on every deploy — every merge would mint fresh
#: `replicate_group`s, the collapse would stop collapsing, and an append-only
#: series would never accumulate. Recorded beside `basis`, segmented on by a
#: reader; never hashed.
#:
#: NAMED `code_build_sha`, NOT `build_sha`, because the row already carries
#: `content_sha256` (the hash of the artifact's metadata BYTES). The two answer
#: different questions and a reader must not confuse them. The artifact's own
#: metadata key stays `build_sha`, matching `execution/options_trade_log.py`'s
#: ledger field — that is the producer describing itself, in the repo's existing
#: vocabulary.
CODE_BUILD_FIELD = "code_build_sha"

#: Where :data:`CODE_BUILD_FIELD` came from — the caveat travels with the value,
#: the same discipline `sibyl.build.build_provenance` applies.
CODE_BUILD_SOURCE_FIELD = "code_build_sha_source"

#: The artifact stated it in its own ``metadata.json``. The strongest form: it
#: survives archiving and re-harvest, and it is the PRODUCER's claim about
#: itself rather than a bystander's inference.
CODE_BUILD_SOURCE_ARTIFACT = "artifact_metadata"

#: The exec-pinned env of the process appending the row. Admissible ONLY on the
#: live path, where the writer IS the producer (the trainer appends its own row
#: at the end of its own run). The harvester must never supply this: its build is
#: the build of a *reader*, walking artifacts that may be months old, and
#: recording it would be precisely the default-bucket lie this series refuses.
CODE_BUILD_SOURCE_WRITER_ENV = "live_writer_env"

#: A row written BEFORE this field existed — the key is absent entirely. The ~8
#: rows already banked on gmk are all of these. Distinct from
#: :data:`CODE_REGIME_UNKNOWN`: "nobody was asking" is not "we asked and could
#: not tell".
CODE_REGIME_UNSTAMPED = "unstamped_legacy"

#: The field is present and null: the build was ASKED FOR and was unavailable.
#: Never silently replaced by the reader's or writer's current build — this repo
#: carries 1.1M `alpha_event_ledger.regime_id` rows of a literal `1` because a
#: missing signal became a default bucket, and that is not repeated here.
CODE_REGIME_UNKNOWN = "unknown"


def resolve_code_build(
    doc: Mapping[str, Any], *, writer_env_sha: str | None
) -> tuple[str | None, str | None]:
    """Return ``(sha, source)`` for the code that COMPUTED this artifact.

    ARTIFACT FIRST. The artifact's own ``build_sha`` is the producer's statement
    about itself and is the only thing that stays true after the run ends, so it
    wins over the appending process's env. That also keeps a live row and a later
    harvest of the same artifact from disagreeing about the regime.

    ``writer_env_sha`` is expected to be :func:`sibyl.build.build_sha_pinned` —
    the ENV-ONLY resolver — and never :func:`sibyl.build.build_sha`. The display
    variant falls back to the deploy stamp file and to ``git rev-parse HEAD``,
    both of which describe THE CHECKOUT rather than the running process: a
    long-lived process still on build A would start reporting B the instant a
    deploy rewrote the stamp underneath it. For a measurement that feeds a
    pre-registered decision that is an over-claim in the flattering direction,
    so the pinned variant is the only admissible one here.

    ``(None, None)`` means unknown, and unknown is recorded as unknown.
    """
    stated = doc.get("build_sha")
    if isinstance(stated, str) and stated.strip():
        return stated.strip(), CODE_BUILD_SOURCE_ARTIFACT
    if writer_env_sha and writer_env_sha.strip():
        return writer_env_sha.strip(), CODE_BUILD_SOURCE_WRITER_ENV
    return None, None


def code_regime_of(row: Mapping[str, Any]) -> str:
    """Which feature-code regime a series row belongs to — for SEGMENTING.

    Returns the build sha, :data:`CODE_REGIME_UNKNOWN`, or
    :data:`CODE_REGIME_UNSTAMPED`. The three are deliberately distinguishable and
    none of them is ever the caller's own build: a legacy row, a row whose
    producer could not name its build, and a row from build X are three different
    facts, and collapsing any two of them re-creates the pooling this field
    exists to expose.

    Total on any mapping, including a legacy row that lacks the key — the series
    is append-only and the existing rows are never rewritten.
    """
    if CODE_BUILD_FIELD not in row:
        return CODE_REGIME_UNSTAMPED
    sha = row.get(CODE_BUILD_FIELD)
    if not isinstance(sha, str) or not sha.strip():
        return CODE_REGIME_UNKNOWN
    return sha.strip()


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Skip:
    """An artifact that did not enter the series, and why."""

    source_path: str
    reason: str
    source_root: str = ""
    detail: str | None = None
    content_sha256: str | None = None

    def skip_id(self) -> str:
        """Identity of a *skip*.

        Keyed on path plus content, not on content alone: a skip is a statement
        about a FILE, and an unreadable file has no parseable content to key
        on. Including the content hash means an artifact that later gains a
        basis stamp records a fresh skip row rather than silently matching the
        old one — the change is visible in the log.
        """
        return _sha256_hex(
            # source_root and reason included. Keyed on the RELATIVE path alone,
            # two distinct failed retrains at the same relative path under two
            # different roots deduped to one row — and a refusal that CHANGED
            # (metadata_missing -> metadata_unreadable) was silently swallowed,
            # contradicting this docstring's own promise that the change is
            # visible in the log.
            f"{self.source_root}:{self.source_path}:{self.reason}:"
            f"{self.content_sha256 or 'unreadable'}"
        )[:16]

    def to_row(
        self,
        *,
        source_root: str,
        source_host: str,
        harvested_at: str,
        source_kind: str = SOURCE_HARVEST,
    ) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "skip_id": self.skip_id(),
            "source_root": source_root,
            "source_path": self.source_path,
            "source_host": source_host,
            "source_kind": source_kind,
            "harvested_at": harvested_at,
            "harvester_version": HARVESTER_VERSION,
            "reason": self.reason,
            "detail": self.detail,
            "content_sha256": self.content_sha256,
        }


@dataclass(frozen=True)
class Draw:
    """One admitted, current-basis training draw."""

    source_path: str
    artifact_dir: str
    values: dict[str, Any]
    absent_fields: tuple[str, ...]
    content_sha256: str

    def draw_id(self) -> str:
        return draw_id_for(self.values)

    def replicate_group(self) -> str:
        return replicate_group_for(self.values)

    def to_row(
        self,
        *,
        source_root: str,
        source_host: str,
        harvested_at: str,
        source_kind: str = SOURCE_HARVEST,
    ) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "draw_id": self.draw_id(),
            # Same run executed twice (a determinism replicate) shares this.
            # Collapse on it before computing any dispersion.
            "replicate_group": self.replicate_group(),
            "artifact_dir": self.artifact_dir,
            "source_root": source_root,
            "source_path": self.source_path,
            "source_host": source_host,
            "source_kind": source_kind,
            "harvested_at": harvested_at,
            "harvester_version": HARVESTER_VERSION,
            "content_sha256": self.content_sha256,
            # Explicit absence: every name here is a field the artifact did not
            # carry. Its value below is null because it is UNKNOWN, never
            # because it defaulted.
            "absent_fields": list(self.absent_fields),
            **self.values,
        }


@dataclass
class HarvestResult:
    draws: list[Draw] = field(default_factory=list)
    skips: list[Skip] = field(default_factory=list)
    appended_draws: int = 0
    appended_skips: int = 0
    duplicate_draws: int = 0
    duplicate_skips: int = 0


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def replicate_group_for(values: dict[str, Any]) -> str:
    """Identity over :data:`IDENTITY_FIELDS` MINUS ``trained_at``.

    `draw_id` deliberately separates the VS-10 determinism replicates, because
    they are two executions and a run catalogue should show two rows. But they
    are ONE statistical observation — the same seed re-run to prove
    reproducibility, byte-identical but for the timestamp — and a consumer
    computing dispersion over the raw series counts them twice. On gmk that is
    eight rows for four runs, `baseline_seed42` appearing four times, and a seed
    sd that collapses 0.0278 -> 0.0154.

    Narrower is the DANGEROUS direction here: the consuming decision derives a
    floor as `reference - k*sd`, so a smaller sd RAISES the floor and halts a
    healthy book — the exact failure this measurement exists to prevent. So the
    series keeps both jobs: `draw_id` for "which execution", `replicate_group`
    for "which observation". Collapse on the latter before taking a moment.

    WHAT IT CANNOT DO, stated because the docstring above is an instruction.
    This key is derived from the MEASUREMENT plus run-level artifacts, because
    that is all the metadata carries — there is no run id, arm or replicate slot
    to key on. So it collapses replicates that agree EXACTLY. Two executions of
    one run that differ in any identity field (``best_iteration`` moving by a
    single tree is plausible: the corrected-basis fits stop at 2-16) read as two
    observations, and the resulting sd is biased NARROW — the halting direction.
    A replicate-aware trial writer stamping ``run_id``/``replicate_of`` is the
    real fix; until then treat this key as a floor on the collapse, not a
    guarantee of it.
    """
    payload = json.dumps(
        {k: values.get(k) for k in IDENTITY_FIELDS if k != "trained_at"},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return _sha256_hex(payload)[:16]


def draw_id_for(values: dict[str, Any]) -> str:
    """Stable content-derived identity for a training draw.

    Depends only on :data:`IDENTITY_FIELDS`, never on the artifact's location
    or on harvest order, so the same run harvested twice — or harvested after
    being archived, or written live by a future trainer hook and harvested
    later — yields ONE row.
    """
    payload = json.dumps(
        {k: values.get(k) for k in IDENTITY_FIELDS},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return _sha256_hex(payload)[:16]


def classify_basis(metrics: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return ``(reason, detail)`` if the basis disqualifies the artifact.

    ``(None, None)`` means the artifact is on the current basis.
    """
    if "basis" not in metrics:
        return SkipReason.BASIS_ABSENT, None
    basis = metrics.get("basis")
    if basis is None:
        return SkipReason.BASIS_ABSENT, None
    if not isinstance(basis, str):
        return SkipReason.BASIS_UNRECOGNISED, f"non-string basis {basis!r}"
    if basis == CURRENT_BASIS:
        return None, None
    if basis in RETIRED_BASES:
        return SkipReason.BASIS_RETIRED, basis
    return SkipReason.BASIS_UNRECOGNISED, basis


def classify_measurement_kind(
    doc: dict[str, Any], metrics: dict[str, Any]
) -> tuple[str, str | None]:
    """Return ``(kind, skip_reason)`` for an artifact already on the current basis.

    ``metrics.basis`` attests the SCORING basis only. ``models/equities_v7``
    carries ``basis="shared_calendar_cross_section"`` and
    ``artifact_trained_on_basis="per_ticker_phase"``: it was TRAINED under the
    ADR-028 defect and merely re-scored afterwards. Admitting it beside native
    retrains puts two different statistics in one series — a re-score of a fixed
    artifact contributes no retrain variance at all — and it was, locally, the
    ONLY row the harvester admitted.

    Refused rather than tagged. The consuming decision (TODOS VS-20) needs the
    dispersion of the process the gate actually runs, and a row that cannot
    belong to that population is not made safe by a label a reader may not
    filter on. The refusal is recorded with its reason like every other.
    """
    # ROOT FIRST, THEN METRICS — the same precedence the value extractor uses.
    # Reading only `metrics` while the extractor read both meant a stamp at the
    # document root bypassed this gate entirely and produced a row labelled
    # `native_retrain_unattested` that CARRIED
    # `artifact_trained_on_basis="per_ticker_phase"` — a row contradicting
    # itself. Hand-edited metadata is exactly what ADR-028 produced.
    trained_on = doc.get("artifact_trained_on_basis")
    if trained_on is None:
        trained_on = metrics.get("artifact_trained_on_basis")

    if trained_on is None:
        # The field postdates most artifacts. Absence is not evidence of a
        # re-score; a native retrain simply never wrote it.
        return "native_retrain_unattested", None
    if not isinstance(trained_on, str):
        # A malformed stamp was previously UPGRADED to the strongest label:
        # a list, a dict, a bool or a number fell through to `native_retrain`,
        # i.e. better than an honestly-silent artifact. Unclassifiable is a
        # refusal, the same way a non-real rank_ic is.
        return "unclassifiable", SkipReason.TRAINED_ON_RETIRED_BASIS
    if trained_on != CURRENT_BASIS:
        return "rescore", SkipReason.TRAINED_ON_RETIRED_BASIS
    return "native_retrain", None


def validate_metric(value: Any) -> str | None:
    """Return a detail string if ``rank_ic`` is not a usable measurement.

    ``is not None`` was the whole check. A string, a bool, NaN or an infinity
    all passed — and NaN serialises as the bare token ``NaN``, which is not
    valid JSON per RFC 8259 and poisons any downstream ``stdev`` into NaN. The
    row is written BEFORE the report renders, so in an append-only series that
    poison is permanent.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return f"not a real number: {type(value).__name__}"
    # RANGE BEFORE COERCION. `math.isfinite` coerces, and a 401-digit integer
    # literal is legal JSON that `json.loads` hands back as a Python int —
    # `float()` on it raises OverflowError, killing the run with rows from
    # earlier roots already committed.
    if isinstance(value, int) and not -1 <= value <= 1:
        return f"outside [-1, 1]: {value!r}"
    if not math.isfinite(value):
        return f"not finite: {value!r}"
    if not -1.0 <= float(value) <= 1.0:
        return f"outside [-1, 1]: {value!r}"
    return None


def read_artifact(
    metadata_path: Path, *, source_root: Path, writer_env_sha: str | None = None
) -> Draw | Skip:
    """Read one ``metadata.json`` and either admit it or skip it with a reason.

    ``writer_env_sha`` is the exec-pinned build of the process appending the row,
    and defaults to ``None`` so that the HARVESTER — the caller that walks
    artifacts it did not write — cannot accidentally stamp its own build onto
    somebody else's measurement. Only :func:`append_live_row` passes it, because
    only there is the writer the producer.
    """
    try:
        rel = str(metadata_path.relative_to(source_root))
    except ValueError:  # pragma: no cover - defensive
        rel = str(metadata_path)

    if not metadata_path.is_file():
        return Skip(
            source_path=rel, source_root=str(source_root), reason=SkipReason.METADATA_MISSING
        )

    try:
        raw = metadata_path.read_bytes()
    except OSError as exc:
        return Skip(
            source_path=rel,
            source_root=str(source_root),
            reason=SkipReason.METADATA_UNREADABLE,
            detail=str(exc),
        )

    content_sha = hashlib.sha256(raw).hexdigest()

    try:
        doc = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return Skip(
            source_path=rel,
            source_root=str(source_root),
            reason=SkipReason.METADATA_UNREADABLE,
            detail=f"{type(exc).__name__}: {exc}",
            content_sha256=content_sha,
        )

    if not isinstance(doc, dict):
        return Skip(
            source_path=rel,
            source_root=str(source_root),
            reason=SkipReason.METADATA_UNREADABLE,
            detail=f"top level is {type(doc).__name__}, expected object",
            content_sha256=content_sha,
        )

    # A SUPERSEDED RERUN IS NOT A DRAW. `_determinism/.../*.superseded.rerun.*`
    # exists on gmk and was admitted, because `--prefix` matches by `startswith`
    # and nothing else looked at the name.
    if ".superseded." in metadata_path.parent.name:
        return Skip(
            source_path=rel,
            source_root=str(source_root),
            reason=SkipReason.SUPERSEDED,
            detail=metadata_path.parent.name,
            content_sha256=content_sha,
        )

    metrics_obj = doc.get("metrics")
    if "metrics" in doc and not isinstance(metrics_obj, dict):
        # Distinct from "no basis stamp". A structurally corrupt file recorded as
        # `basis_absent` would mislead any later audit of why it was refused.
        return Skip(
            source_path=rel,
            source_root=str(source_root),
            reason=SkipReason.METRICS_NOT_AN_OBJECT,
            detail=f"metrics is {type(metrics_obj).__name__}, expected object",
            content_sha256=content_sha,
        )
    metrics: dict[str, Any] = metrics_obj if isinstance(metrics_obj, dict) else {}

    reason, detail = classify_basis(metrics)
    if reason is not None:
        return Skip(
            source_path=rel,
            source_root=str(source_root),
            reason=reason,
            detail=detail,
            content_sha256=content_sha,
        )

    kind, kind_skip = classify_measurement_kind(doc, metrics)
    if kind_skip is not None:
        return Skip(
            source_path=rel,
            source_root=str(source_root),
            reason=kind_skip,
            detail=f"trained_on={metrics.get('artifact_trained_on_basis')!r} "
            f"scored_on={metrics.get('artifact_scored_on_basis')!r}",
            content_sha256=content_sha,
        )

    if "rank_ic" not in metrics or metrics.get("rank_ic") is None:
        # Basis is right but there is no headline to record. A series row with
        # a null rank_ic is not a draw; refuse it rather than carry a hole.
        return Skip(
            source_path=rel,
            source_root=str(source_root),
            reason=SkipReason.RANK_IC_ABSENT,
            content_sha256=content_sha,
        )

    invalid = validate_metric(metrics["rank_ic"])
    if invalid is not None:
        return Skip(
            source_path=rel,
            source_root=str(source_root),
            reason=SkipReason.RANK_IC_INVALID,
            detail=f"rank_ic {invalid}",
            content_sha256=content_sha,
        )

    # THE SIBLINGS TOO. Validating `rank_ic` alone left `rank_ic_std`,
    # `rank_ic_ir` and `hit_rate` copied verbatim — and `rank_ic_ir` is an
    # IDENTITY field (it is hashed into `draw_id`), while `rank_ic_std` is the
    # dispersion VS-20 reads. A NaN in either serialises as the bare token
    # `NaN`, which is not JSON, into an APPEND-ONLY file, with exit 0.
    for sibling in ("rank_ic_std", "rank_ic_ir", "hit_rate"):
        val = metrics.get(sibling)
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            bad: str | None = f"not a real number: {type(val).__name__}"
        elif not math.isfinite(val):
            bad = f"not finite: {val!r}"
        else:
            bad = None
        if bad is not None:
            return Skip(
                source_path=rel,
                source_root=str(source_root),
                reason=SkipReason.RANK_IC_INVALID,
                detail=f"{sibling} {bad}",
                content_sha256=content_sha,
            )

    # --- #5: THE TRAINER'S NO-DATA SENTINEL IS NOT A DRAW --------------------
    # `cross_sectional.compute_rank_ic` returns rank_ic=0.0, std=0.0, ir=0.0,
    # n_periods=0 when NO cross-section reached the 10-name floor, and the
    # trainer writes that into metadata with the basis stamp like any other
    # result. 0.0 is a finite real in [-1, 1], so it was admitted — a fabricated
    # value sitting exactly at the mean, which shrinks the dispersion the halt
    # floor is derived from (measured: -18% on a 3-draw set).
    n_periods = metrics.get("n_periods")
    if n_periods is None or (isinstance(n_periods, int) and n_periods <= 0):
        return Skip(
            source_path=rel,
            source_root=str(source_root),
            reason=SkipReason.NO_MEASUREMENT,
            detail=f"n_periods={n_periods!r} — nothing was scored, so rank_ic is a sentinel",
            content_sha256=content_sha,
        )

    values: dict[str, Any] = {"basis": metrics.get("basis"), "measurement_kind": kind}
    absent: list[str] = []

    # BESIDE `basis`, NOT INSIDE THE IDENTITY. `basis` says how the metric was
    # sampled; this says which code computed the features it was sampled from.
    # A reader segments on it; `draw_id_for`/`replicate_group_for` never see it.
    code_sha, code_sha_source = resolve_code_build(doc, writer_env_sha=writer_env_sha)
    values[CODE_BUILD_FIELD] = code_sha
    values[CODE_BUILD_SOURCE_FIELD] = code_sha_source
    if code_sha is None:
        # Named in `absent_fields` like every other honest gap, so a reader can
        # tell "asked, unavailable" from "stated". A row from before the field
        # existed carries neither the key nor this name — three states, see
        # `code_regime_of`.
        absent.append(CODE_BUILD_FIELD)

    for key in _METRIC_FIELDS:
        if key in metrics and metrics[key] is not None:
            values[key] = metrics[key]
        else:
            values[key] = None
            absent.append(key)

    for key in _ROOT_FIELDS:
        # `key in doc` — NOT `is not None`. The trainer writes
        # `"best_iteration": null` when the estimator exposes no early-stopping
        # iteration; that is a STATED fact, and calling it absent collapses it
        # into "this artifact predates the provenance work". `best_iteration`
        # is an identity field, so the two must not be confused.
        if key in doc:
            values[key] = doc[key]
        else:
            values[key] = None
            absent.append(key)

    for key in _ON_BASIS_FIELDS:
        if doc.get(key) is not None:
            values[key] = doc[key]
        elif metrics.get(key) is not None:
            values[key] = metrics[key]
        else:
            values[key] = None
            absent.append(key)

    boruta_raw = doc.get("boruta")
    boruta: dict[str, Any] = boruta_raw if isinstance(boruta_raw, dict) else {}
    for sub_key, out_key in (
        ("n_confirmed", "boruta_n_confirmed"),
        ("n_iterations", "boruta_n_iterations"),
    ):
        # Per-key, so `"boruta": {}` names its gaps instead of emitting silent
        # nulls. The old branch only recorded absence when boruta was missing
        # ENTIRELY, so a partial dict produced nulls the reader could not
        # distinguish from stated zeros.
        if sub_key in boruta:
            values[out_key] = boruta[sub_key]
        else:
            values[out_key] = None
            absent.append(out_key)

    return Draw(
        source_path=rel,
        artifact_dir=metadata_path.parent.name,
        values=values,
        absent_fields=tuple(absent),
        content_sha256=content_sha,
    )


def iter_artifact_dirs(models_dir: Path, *, recursive: bool) -> Iterator[Path]:
    """Yield candidate ARTIFACT DIRECTORIES — not metadata files.

    TWO BUGS LIVED IN THE OLD `*/metadata.json` GLOB.

    (1) `SkipReason.METADATA_MISSING` was unreachable. A directory without a
    `metadata.json` never matched the glob, so it was never a candidate and
    never produced a skip: an incomplete or failed retrain vanished from BOTH
    logs, contradicting this module's "nothing is silently dropped". gmk's
    `models/equities_v9_20260905` was exactly that — a real empty directory.
    Enumerating directories and asking each for its metadata makes the absence
    a recorded refusal instead of a silence.

    (2) `models/_archive/` was invisible. Weekly books are swept there — the
    identity design's own comment says so, which is why archiving does not
    duplicate a row — but a one-level glob cannot see two levels down. On gmk
    the documented models-dir command therefore missed
    `equities_v9_20260808` (-0.0503, the largest-magnitude weekly) with no skip
    row at all, and any dispersion computed from what it DID emit came out ~26%
    narrower. The non-recursive walk now covers the archive explicitly, because
    that is the shape a models directory actually has.

    `--recursive` stays for trial output trees, whose arms nest under
    `_determinism/<arm>/<replicate>/`.
    """

    def _safe_iterdir(d: Path) -> list[Path]:
        # The old glob suppressed OSError; iterdir does not. Unguarded, an
        # unreadable directory KILLED the default walk (exit 1, nothing written,
        # every good draw lost) and was SILENTLY DROPPED by the recursive walk
        # (exit 0, `skipped: 0`) — which is the mode the documented two-root
        # command uses, and the silent case takes the largest-magnitude weekly
        # with it. Both are regressions this walk introduced.
        try:
            return sorted(d.iterdir())
        except OSError as exc:
            _UNREADABLE_DIRS.append((d, exc))
            return []

    def _is_leaf_artifact(d: Path) -> bool:
        # A directory whose children are themselves candidate artifact dirs is a
        # GROUPING directory, not a failed retrain. Without this the documented
        # command manufactures phantom `metadata_missing` rows for the trial
        # tree's own `baseline`/`treatment` grouping dirs — which match the
        # required prefixes — into an append-only log.
        #
        # `.exists()` STATS, and a stat on an unreadable directory raises. The
        # first cut of this helper guarded `iterdir` and not this line, so it
        # re-introduced the very crash the guard was added to remove — caught by
        # running the reviewer's own repro rather than by the suite.
        try:
            if (d / "metadata.json").exists():
                return True
        except OSError as exc:
            _UNREADABLE_DIRS.append((d, exc))
            return False
        children = _safe_iterdir(d)
        return not any(child.is_dir() for child in children)

    if recursive:
        # `[models_dir]` chained on: rglob never yields the root itself, so
        # pointing --recursive AT an artifact directory returned 0 draws AND 0
        # skips. The old `**/metadata.json` glob matched it.
        candidates: Iterable[Path] = [
            models_dir,
            *(p for p in models_dir.rglob("*") if p.is_dir()),
        ]
    else:

        def _one_level() -> Iterator[Path]:
            for entry in _safe_iterdir(models_dir):
                if not entry.is_dir():
                    continue
                if entry.name == "_archive":
                    yield from (a for a in _safe_iterdir(entry) if a.is_dir())
                else:
                    yield entry

        candidates = _one_level()
    yield from sorted(d for d in candidates if _is_leaf_artifact(d))


def _matches(name: str, prefixes: Sequence[str]) -> bool:
    return not prefixes or any(name.startswith(p) for p in prefixes)


# ---------------------------------------------------------------------------
# JSONL series I/O
# ---------------------------------------------------------------------------


def skips_path_for(series_path: Path) -> Path:
    """Sibling log for skipped artifacts.

    A skip is not a measurement, so it does not belong in the series file: a
    reader aggregating the series must not have to remember to filter. It does
    belong on durable record, hence its own append-only log next to the series.
    """
    return series_path.with_suffix(series_path.suffix + ".skipped.jsonl")


def existing_ids(path: Path, key: str) -> set[str]:
    """Read the identity keys already present in an append-only JSONL.

    A row that cannot be parsed, or that lacks the key, is ignored for
    dedup purposes rather than aborting the harvest — but it is never
    rewritten or removed, because the file is append-only.
    """
    if not path.exists():
        return set()
    found: set[str] = set()
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and isinstance(row.get(key), str):
                found.add(row[key])
    return found


def append_rows(path: Path, rows: Iterable[dict[str, Any]]) -> int:
    rows = list(rows)
    if not rows:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            # allow_nan=False: json.dumps emits bare `NaN`/`Infinity` by
            # default, which no RFC 8259 reader accepts. In an append-only file
            # that is permanent, so the writer refuses rather than emits.
            handle.write(json.dumps(row, sort_keys=True, default=str, allow_nan=False) + "\n")
    return len(rows)


# ---------------------------------------------------------------------------
# Harvest
# ---------------------------------------------------------------------------


def harvest(
    models_dir: Path,
    series_path: Path,
    *,
    recursive: bool = False,
    prefixes: Sequence[str] = ("equities",),
    source_host: str | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
    source_kind: str = SOURCE_HARVEST,
) -> HarvestResult:
    """Walk ``models_dir`` and append current-basis draws to ``series_path``."""
    result = HarvestResult()
    harvested_at = (now or datetime.now(UTC)).isoformat()
    host = source_host or socket.gethostname()
    root = str(models_dir)

    for artifact_dir in iter_artifact_dirs(models_dir, recursive=recursive):
        # PREFIX FIRST, then metadata. Filtering on the directory name before
        # asking for the file is what keeps `metadata_missing` meaningful: it
        # fires for a directory that LOOKS like an artifact of ours and has no
        # metadata (a failed retrain), not for every intermediate directory in
        # a trial tree.
        if not _matches(artifact_dir.name, prefixes):
            continue
        outcome = read_artifact(artifact_dir / "metadata.json", source_root=models_dir)
        if isinstance(outcome, Draw):
            result.draws.append(outcome)
        else:
            result.skips.append(outcome)

    # A DIRECTORY THE WALK COULD NOT READ IS A RECORDED REFUSAL.
    for bad_dir, exc in _UNREADABLE_DIRS:
        try:
            bad_rel = str(bad_dir.relative_to(models_dir))
        except ValueError:  # pragma: no cover - defensive
            bad_rel = str(bad_dir)
        result.skips.append(
            Skip(
                source_path=bad_rel,
                source_root=root,
                reason=SkipReason.METADATA_UNREADABLE,
                detail=f"directory not readable: {exc}",
            )
        )
    _UNREADABLE_DIRS.clear()

    seen_draws = existing_ids(series_path, "draw_id")
    skips_path = skips_path_for(series_path)
    seen_skips = existing_ids(skips_path, "skip_id")

    draw_rows: list[dict[str, Any]] = []
    batch_draw_ids: set[str] = set()
    for draw in result.draws:
        did = draw.draw_id()
        if did in seen_draws or did in batch_draw_ids:
            result.duplicate_draws += 1
            continue
        batch_draw_ids.add(did)
        draw_rows.append(
            draw.to_row(
                source_root=root,
                source_host=host,
                harvested_at=harvested_at,
                source_kind=source_kind,
            )
        )

    skip_rows: list[dict[str, Any]] = []
    batch_skip_ids: set[str] = set()
    for skip in result.skips:
        sid = skip.skip_id()
        if sid in seen_skips or sid in batch_skip_ids:
            result.duplicate_skips += 1
            continue
        batch_skip_ids.add(sid)
        skip_rows.append(
            skip.to_row(
                source_root=root,
                source_host=host,
                harvested_at=harvested_at,
                source_kind=source_kind,
            )
        )

    if not dry_run:
        result.appended_draws = append_rows(series_path, draw_rows)
        result.appended_skips = append_rows(skips_path, skip_rows)

    return result


def format_report(result: HarvestResult, *, dry_run: bool) -> str:
    lines: list[str] = []
    verb = "would append" if dry_run else "appended"
    lines.append(
        f"draws: {len(result.draws)} on the current basis; "
        f"{verb} {len(result.draws) - result.duplicate_draws}, "
        f"{result.duplicate_draws} already in series"
    )
    for draw in sorted(result.draws, key=lambda d: str(d.values.get("trained_at"))):
        ric = draw.values.get("rank_ic")
        ir = draw.values.get("rank_ic_ir")
        lines.append(
            f"  {draw.draw_id()}  {draw.artifact_dir:<44} "
            f"rank_ic={ric:+.6f} ir={ir if ir is None else f'{ir:+.4f}'} "
            f"n_periods={draw.values.get('n_periods')} "
            f"absent={len(draw.absent_fields)}"
        )

    lines.append("")
    lines.append(
        f"skipped: {len(result.skips)}; {verb} "
        f"{len(result.skips) - result.duplicate_skips}, "
        f"{result.duplicate_skips} already logged"
    )
    by_reason: dict[str, int] = {}
    for skip in result.skips:
        by_reason[skip.reason] = by_reason.get(skip.reason, 0) + 1
    for reason, count in sorted(by_reason.items()):
        lines.append(f"  {reason}: {count}")
    return "\n".join(lines)


logger = logging.getLogger(__name__)

#: ANCHORED TO THE REPO, NOT THE PROCESS CWD.
#:
#: This was `Path("data/equities/draw_series.jsonl")`, resolved against whatever
#: directory the trainer happened to start in — and `append_rows` does
#: `mkdir(parents=True)`, so a run launched from anywhere else did not fail. It
#: SUCCEEDED, into a freshly created orphan file, and returned a draw_id. A
#: wrong-target success is invisible to a fail-soft contract: no exception, no
#: refusal, and the canonical series silently stops receiving live rows — the
#: exact "only grows when someone remembers" failure this hook exists to end,
#: re-created with no signal at all.
_REPO_ROOT = Path(__file__).resolve().parents[4]
DEFAULT_SERIES_PATH = _REPO_ROOT / "data" / "equities" / "draw_series.jsonl"

#: Live rows come only from artifacts under the canonical models root.
#:
#: The harvester was gated by WHERE IT WALKS — you pointed it at a directory.
#: The trainer hook has no such gate: it fires on every invocation, including
#: the VS-10 paired-trial harness and any ad-hoc experiment. Those are not draws
#: from the population the halt floor is derived from, and in an append-only
#: file their inclusion is permanent. So the live path requires the artifact to
#: live under `<repo>/models/`; a paired-trial tree written outside that root
#: is silently and correctly not a contributor.
DEFAULT_MODELS_ROOT = _REPO_ROOT / "models"

#: Above this, the dedup scan is skipped rather than run on the training path.
#: `existing_ids` parses every line; at ~52 rows a year that is microseconds and
#: the guard never fires, but the file is append-only and the scan is unbounded
#: in principle. A trainer must not be the place a pathological file is
#: discovered, so past the cap the live writer declines instead of scanning.
MAX_SCAN_BYTES = 32 * 1024 * 1024


def append_live_row(
    metadata_path: Path,
    series_path: Path | None = None,
    *,
    source_host: str | None = None,
    now: datetime | None = None,
    models_root: Path | None = None,
) -> str | None:
    """Append ONE row for an artifact just written by a training run.

    Returns the ``draw_id`` if a row was appended, ``None`` if the artifact was
    refused, already present, or out of scope. Never raises: the caller is a
    training run, and a measurement writer must not be able to break the thing
    it measures.

    IDENTICAL BY CONSTRUCTION, not by agreement. This does not build a row from
    the trainer's in-memory metrics; it reads back the ``metadata.json`` the
    trainer just wrote, through the SAME :func:`read_artifact` the harvester
    uses. So a live row and a later harvest of the same artifact cannot disagree
    about the measurement, the identity, or the refusal — there is one parser,
    and passing the in-memory dict instead would reintroduce exactly the drift
    this exists to prevent (the dict and the serialised file are not the same
    thing once a float has been through ``json.dump``). It also means the live
    path inherits every gate for free: a re-score, a NaN, the no-data sentinel
    and a malformed basis stamp are refused here exactly as they are on disk.

    The only difference in the emitted row is ``source_kind="live_retrain"``.
    Because ``draw_id`` is content-derived and path-independent — verified
    across four different ``source_root`` values — harvesting the same artifact
    afterwards is a no-op rather than a duplicate.

    WHAT THIS IS NOT. It is not durable against a host crash (no fsync), and it
    is not safe on a network filesystem: the dedup is check-then-append under an
    advisory local lock, which NFS does not honour. The series is expected on
    local disk. Those are stated rather than engineered around, because the
    honest failure — a missing row the harvester later back-fills — is cheap,
    and the alternative is a lock protocol on a training critical path.
    """
    series = series_path or DEFAULT_SERIES_PATH
    try:
        # SCOPE. Only artifacts under the canonical models root are draws from
        # the population the floor is derived from.
        root = (models_root or DEFAULT_MODELS_ROOT).resolve()
        try:
            metadata_path.resolve().relative_to(root)
        except ValueError:
            logger.debug("draw series: %s is outside %s — not a live draw", metadata_path, root)
            return None

        # An unprovisioned destination is a misconfiguration, not a bootstrap.
        # `append_rows` would happily `mkdir` one and report success.
        if not series.parent.is_dir():
            logger.warning(
                "draw series: %s does not exist — not creating it from a training "
                "run; the harvester bootstraps the series, this hook only appends",
                series.parent,
            )
            return None

        # THE WRITER IS THE PRODUCER HERE, and only here: this runs inside the
        # training process that just wrote the artifact, so its exec-pinned build
        # IS the build that computed the features. `build_sha_pinned` (env only),
        # never `build_sha` — see `resolve_code_build`. If the artifact already
        # states its own `build_sha` that wins, and if neither exists the row
        # records unknown rather than inventing one.
        outcome = read_artifact(
            metadata_path,
            source_root=metadata_path.parent.parent,
            writer_env_sha=build_sha_pinned(),
        )
        stamped = (now or datetime.now(UTC)).isoformat()
        host = source_host or socket.gethostname()
        src_root = str(metadata_path.parent.parent)

        if not isinstance(outcome, Draw):
            # A refusal is recorded, not swallowed, and it is worth a log line:
            # the `no_measurement` sentinel means the data pipeline produced
            # nothing scoreable this run, which an operator should see without
            # reading a JSONL.
            logger.warning(
                "draw series: %s refused (%s) — no draw recorded",
                metadata_path.parent.name,
                outcome.reason,
            )
            skips = skips_path_for(series)
            seen_skips = _seen_ids(skips, "skip_id")
            if seen_skips is not None and outcome.skip_id() not in seen_skips:
                append_rows(
                    skips,
                    [
                        outcome.to_row(
                            source_root=src_root,
                            source_host=host,
                            harvested_at=stamped,
                            source_kind=SOURCE_LIVE,
                        )
                    ],
                )
            return None

        seen = _seen_ids(series, "draw_id")
        if seen is None:  # scan declined; see MAX_SCAN_BYTES
            return None
        if outcome.draw_id() in seen:
            return None

        with _series_lock(series):
            # Re-check under the lock: between the scan above and here another
            # trainer or a manual harvest could have appended the same draw.
            # Cheap, and it turns check-then-append into check-then-append-once.
            recheck = _seen_ids(series, "draw_id")
            if recheck is None or outcome.draw_id() in recheck:
                return None
            append_rows(
                series,
                [
                    outcome.to_row(
                        source_root=src_root,
                        source_host=host,
                        harvested_at=stamped,
                        source_kind=SOURCE_LIVE,
                    )
                ],
            )
        return outcome.draw_id()
    except Exception:  # noqa: BLE001 - a measurement writer never breaks the run
        # LOGGED, not swallowed. `return None` alone made a read-only remount or
        # a full disk indistinguishable from "nothing to record", so the series
        # could stop growing for a month with no trace anywhere.
        logger.warning("draw series: live append failed for %s", metadata_path, exc_info=True)
        return None


def _seen_ids(path: Path, key: str) -> set[str] | None:
    """`existing_ids`, with a size cap. ``None`` means the scan was declined.

    The scan is O(file) on a training critical path. At the real growth rate
    (~52 rows a year) that is microseconds and this guard never fires — but the
    file is append-only, so the cost is unbounded in principle, and a trainer is
    the worst place to discover a pathological one. Past the cap the live writer
    declines rather than scanning: the harvester, which is not on anyone's
    critical path, still back-fills.
    """
    try:
        if path.exists() and path.stat().st_size > MAX_SCAN_BYTES:
            logger.warning(
                "draw series: %s is %d bytes (cap %d) — skipping the live append "
                "rather than scanning it during a training run",
                path,
                path.stat().st_size,
                MAX_SCAN_BYTES,
            )
            return None
    except OSError:
        return None
    return existing_ids(path, key)


@contextmanager
def _series_lock(series: Path) -> Iterator[None]:
    """Advisory exclusive lock around check-then-append.

    Two trainers racing, or a live append overlapping a manual harvest, could
    both see a `draw_id` absent and both append it — two rows for one
    observation, permanently, in the narrowing direction. `flock` is advisory
    and local-only; on a network filesystem it is not honoured, which is one of
    the reasons the series is expected on local disk. Failing to acquire is not
    fatal: the re-check inside still catches the common case, and a lost row is
    recoverable by harvest.
    """
    lock_path = series.with_suffix(series.suffix + ".lock")
    handle = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        except (ImportError, OSError):
            pass  # advisory only; the re-check below still narrows the window
        yield
    finally:
        if handle is not None:
            try:
                os.close(handle)
            except OSError:
                pass
