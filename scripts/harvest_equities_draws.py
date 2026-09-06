#!/usr/bin/env python3
"""Harvest equities training artifacts into an append-only draw series.

WHY THIS EXISTS
---------------
Every equities retrain writes a headline ``metrics.rank_ic`` into its own
``metadata.json`` and then nothing reads it again. There is no series. As of
2026-09-05 the five corrected-basis draws that carry two live safety
decisions — suspending the quarterly revalidation gate's halt authority
(TODOS VS-15) and explaining why the promotion gate rejects healthy retrains
(ADR-028's 0.0563 bar) — had to be reconstructed BY HAND out of
``docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md``
section 2. Until a series exists, the count of draws is frozen at whatever a
human last transcribed, no matter how many retrains run.

This script makes the series exist by walking a models directory and appending
one row per artifact. It is deliberately the *harvest* half only.

SCOPE / FOLLOW-UP
-----------------
The obvious completion is for ``EquitiesModelTrainer`` to append its own row at
the end of every training run, so the series grows without anyone remembering
to harvest. That edit is not made here — but the reason originally given for deferring it
has EXPIRED and should not be repeated a third time. It said
``src/sibyl/domains/equities/trainer.py`` was concurrently modified on #2086 and
#2091. #2086 merged on 2026-09-05 and #2091 touches
``cli/equities_revalidate.py``, the runner, the unit and the ADR — not the
trainer. No open PR touches that file, so the conflict argument is dead and the
writer is simply not written yet. Harvesting artifacts already on disk is the version
that ships today; it also back-fills the history a live writer never could,
since it can read runs that finished months ago. When the trainer does grow a
writer, it must emit ``source_kind="live_retrain"`` (this script emits
``harvested_from_disk``) and reuse :func:`draw_id_for` so a live row and a
later harvest of the same artifact collapse to ONE row rather than two.

FAIL-CLOSED ON BASIS
--------------------
ADR-028 (2026-08-04) retired every equities metric computed before the
shared-calendar rebaseline: ``_build_feature_matrix`` had sampled dates
positionally inside the per-ticker loop, so a cross-sectional ranker was
trained and scored on a median ~27 names out of 439. Mixing those numbers with
corrected-basis numbers in one series is precisely the defect ADR-028 exists to
end, so an artifact is admitted ONLY if it carries an explicit
``metrics.basis`` equal to :data:`CURRENT_BASIS`. Anything else — absent stamp,
retired stamp, unrecognised stamp, unreadable file — is skipped WITH a recorded
reason into a sibling skip log. Nothing is silently included and nothing is
silently dropped.

The stamp was introduced by PR #1644 (the ADR-028 merge). Artifacts trained
before it are unstamped even when their sampling was in fact corrected — most
notably the gate-bar run itself. Their corrected-basis status is attested only
by ADR-028's prose, not by the bytes, so this script refuses them. That refusal
is the point: the series records what the artifacts can prove, not what a
document remembers.

HONEST ABOUT ABSENCE
--------------------
``random_state``, ``best_iteration``, ``use_early_stopping`` and
``lgbm_deterministic`` were only added to the metadata by the VS-10 provenance
work; ``data_end_date`` is a trainer *config* field that is still never written
to metadata at all. Older artifacts carry none of them. Every such field is
emitted as ``null`` AND named in the row's ``absent_fields`` list, so a reader
can tell "the artifact said nothing" from "the artifact said zero". This repo
has a standing rule that a missing signal must never become a default bucket
(``alpha_event_ledger.regime_id`` carries 1.1M rows of a literal ``1`` because
a missing regime became "neutral").

USAGE
-----
The commands below are the ones that produce the numbers quoted in TODOS VS-20.
They are written out because the previous USAGE block did not: its trial-tree
example returned ZERO draws (the default ``--prefix`` is ``equities`` and the
arms are named ``baseline_*``/``treatment_*``), and its models-dir example
silently missed the archived weekly.

    # every operational weekly, including the ones swept into _archive/
    uv run python scripts/harvest_equities_draws.py \
        --models-dir /home/sibyl/sibyl/models \
        --series data/equities/draw_series.jsonl

    # both roots in ONE invocation; --models-dir and --prefix are repeatable.
    # NOTE --prefix REPLACES the default, so `equities` must be listed too.
    uv run python scripts/harvest_equities_draws.py \
        --models-dir /home/sibyl/sibyl/models \
        --models-dir /home/sibyl/ab_meta_20260902 --recursive \
        --prefix equities --prefix baseline --prefix treatment \
        --series data/equities/draw_series.jsonl

The second command reports DISTINCT OBSERVATIONS alongside the row count: the
VS-10 determinism replicates are separate rows on purpose and one statistical
draw each, so a dispersion taken over rows is biased narrow.

Re-running is safe: rows are keyed on content-derived identity, not on
position or run order, so nothing duplicates.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import socket
import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Basis vocabulary
# ---------------------------------------------------------------------------

#: The only basis whose numbers may enter the series. Must equal
#: ``sibyl.domains.equities.trainer.SAMPLING_BASIS``. Deliberately duplicated
#: rather than imported — importing the trainer drags LightGBM and the whole
#: feature stack into a metadata reader — and pinned by test instead
#: (``test_current_basis_matches_trainer_constant``), the same
#: pinned-by-test-not-import convention used for
#: ``DEAD_PRODUCER_WINDOW_BDAYS`` vs ``incident_digest._DEAD_PRODUCER_BDAYS``.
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

#: What ``source_kind`` this writer stamps. A future in-trainer writer must use
#: a different value so a reader can tell a back-filled row from a live one.
SOURCE_KIND = "harvested_from_disk"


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

    def to_row(self, *, source_root: str, source_host: str, harvested_at: str) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "skip_id": self.skip_id(),
            "source_root": source_root,
            "source_path": self.source_path,
            "source_host": source_host,
            "source_kind": SOURCE_KIND,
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

    def to_row(self, *, source_root: str, source_host: str, harvested_at: str) -> dict[str, Any]:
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
            "source_kind": SOURCE_KIND,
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


def read_artifact(metadata_path: Path, *, source_root: Path) -> Draw | Skip:
    """Read one ``metadata.json`` and either admit it or skip it with a reason."""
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
        draw_rows.append(draw.to_row(source_root=root, source_host=host, harvested_at=harvested_at))

    skip_rows: list[dict[str, Any]] = []
    batch_skip_ids: set[str] = set()
    for skip in result.skips:
        sid = skip.skip_id()
        if sid in seen_skips or sid in batch_skip_ids:
            result.duplicate_skips += 1
            continue
        batch_skip_ids.add(sid)
        skip_rows.append(skip.to_row(source_root=root, source_host=host, harvested_at=harvested_at))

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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--models-dir",
        type=Path,
        required=True,
        action="append",
        help="Directory of model artifacts. REPEATABLE — the draws live under two "
        "roots (the models dir and the trial tree), and no single invocation "
        "could reach both before.",
    )
    parser.add_argument(
        "--series",
        type=Path,
        default=Path("data/equities/draw_series.jsonl"),
        help="Append-only series JSONL (skips go to <series>.skipped.jsonl).",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="Search nested directories (for trial output trees).",
    )
    parser.add_argument(
        "--prefix",
        action="append",
        default=None,
        help="Artifact dirname prefix to include. REPEATABLE, and it REPLACES the "
        "default rather than extending it: passing --prefix baseline drops "
        "'equities'. Pass every prefix you want (default: 'equities').",
    )
    parser.add_argument(
        "--source-host",
        default=None,
        help="Host the artifacts came from (default: this machine's hostname).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Report without writing anything.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    roots: list[Path] = list(args.models_dir)
    for root in roots:
        if not root.is_dir():
            print(f"error: not a directory: {root}", file=sys.stderr)
            # BROKEN, not DETECTED. This repo's exit vocabulary reserves 1 for a
            # broken instrument and 2 for a detection; a bad path is the former.
            return 1

    prefixes = tuple(args.prefix) if args.prefix else ("equities",)
    totals = HarvestResult()
    for root in roots:
        result = harvest(
            root,
            args.series,
            recursive=args.recursive,
            prefixes=prefixes,
            source_host=args.source_host,
            dry_run=args.dry_run,
        )
        if len(roots) > 1:
            print(f"--- {root} ---")
        print(format_report(result, dry_run=args.dry_run))
        totals.draws += result.draws
        totals.skips += result.skips
        totals.appended_draws += result.appended_draws
        totals.appended_skips += result.appended_skips
        totals.duplicate_draws += result.duplicate_draws
        totals.duplicate_skips += result.duplicate_skips

    if len(roots) > 1:
        print(f"\n=== {len(roots)} roots ===")
        print(format_report(totals, dry_run=args.dry_run))

    # DISTINCT OBSERVATIONS, not rows. Determinism replicates are separate rows
    # by design and ONE statistical draw; a reader who takes a moment over the
    # row count gets a dispersion biased narrow, which is the direction that
    # halts a healthy book.
    # READ THE SERIES BACK. `totals.draws` is what was SCANNED — it includes
    # rows dropped as duplicates and excludes everything already in the file, so
    # the headline described a directory listing. The whole narrow-sd defence
    # rests on this number being the `n` a reader would use.
    if args.dry_run:
        groups = {d.replicate_group() for d in totals.draws}
        print(
            f"\n[dry run] would-be distinct observations (replicate groups): "
            f"{len(groups)} across {len(totals.draws)} scanned rows"
        )
    else:
        series_groups: set[str] = set()
        series_rows = 0
        if args.series.exists():
            with args.series.open("r", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict) and isinstance(row.get("replicate_group"), str):
                        series_groups.add(row["replicate_group"])
                        series_rows += 1
        print(
            f"\nseries now holds {series_rows} rows = "
            f"{len(series_groups)} distinct observations (replicate groups). "
            f"Use the OBSERVATION count as n; collapsing is not automatic."
        )
    if not totals.draws:
        print(
            "NOTE: nothing was admitted. If you expected draws, check --prefix "
            "(it REPLACES the default) and whether the arms live below the "
            "first level (--recursive).",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
