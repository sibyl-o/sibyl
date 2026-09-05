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
to harvest. That edit is NOT made here on purpose:
``src/sibyl/domains/equities/trainer.py`` is concurrently modified on PRs #2086
and #2091 plus a live early-stopping investigation, and a third edit to the
same file would conflict. Harvesting artifacts already on disk is the version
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
    uv run python scripts/harvest_equities_draws.py \
        --models-dir /home/sibyl/sibyl/models \
        --series data/equities/draw_series.jsonl

    # trial output trees nest one level deeper than a models dir
    uv run python scripts/harvest_equities_draws.py \
        --models-dir /home/sibyl/ab_meta_20260902 --recursive

Re-running is safe: rows are keyed on content-derived identity, not on
position or run order, so nothing duplicates.
"""

from __future__ import annotations

import argparse
import hashlib
import json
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

#: ADR-028 re-score annotations. Present only on artifacts that were re-scored
#: onto the corrected basis after the fact (v7), never on natively-corrected
#: runs. Looked up at both levels because the two writers disagree.
_ON_BASIS_FIELDS: tuple[str, ...] = (
    "artifact_rank_ic_on_basis",
    "artifact_ir_on_basis",
    "artifact_basis",
    "gate_bar_rank_ic",
    "gate_bar_ir",
)


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Skip:
    """An artifact that did not enter the series, and why."""

    source_path: str
    reason: str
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
        return _sha256_hex(f"{self.source_path}:{self.content_sha256 or 'unreadable'}")[:16]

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

    def to_row(self, *, source_root: str, source_host: str, harvested_at: str) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "draw_id": self.draw_id(),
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


def read_artifact(metadata_path: Path, *, source_root: Path) -> Draw | Skip:
    """Read one ``metadata.json`` and either admit it or skip it with a reason."""
    try:
        rel = str(metadata_path.relative_to(source_root))
    except ValueError:  # pragma: no cover - defensive
        rel = str(metadata_path)

    if not metadata_path.is_file():
        return Skip(source_path=rel, reason=SkipReason.METADATA_MISSING)

    try:
        raw = metadata_path.read_bytes()
    except OSError as exc:
        return Skip(source_path=rel, reason=SkipReason.METADATA_UNREADABLE, detail=str(exc))

    content_sha = hashlib.sha256(raw).hexdigest()

    try:
        doc = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        return Skip(
            source_path=rel,
            reason=SkipReason.METADATA_UNREADABLE,
            detail=f"{type(exc).__name__}: {exc}",
            content_sha256=content_sha,
        )

    if not isinstance(doc, dict):
        return Skip(
            source_path=rel,
            reason=SkipReason.METADATA_UNREADABLE,
            detail=f"top level is {type(doc).__name__}, expected object",
            content_sha256=content_sha,
        )

    metrics_obj = doc.get("metrics")
    metrics: dict[str, Any] = metrics_obj if isinstance(metrics_obj, dict) else {}

    reason, detail = classify_basis(metrics)
    if reason is not None:
        return Skip(source_path=rel, reason=reason, detail=detail, content_sha256=content_sha)

    if metrics.get("rank_ic") is None:
        # Basis is right but there is no headline to record. A series row with
        # a null rank_ic is not a draw; refuse it rather than carry a hole.
        return Skip(
            source_path=rel,
            reason=SkipReason.RANK_IC_ABSENT,
            content_sha256=content_sha,
        )

    values: dict[str, Any] = {"basis": metrics.get("basis")}
    absent: list[str] = []

    for key in _METRIC_FIELDS:
        if key in metrics and metrics[key] is not None:
            values[key] = metrics[key]
        else:
            values[key] = None
            absent.append(key)

    for key in _ROOT_FIELDS:
        if key in doc and doc[key] is not None:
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

    boruta = doc.get("boruta")
    if isinstance(boruta, dict):
        values["boruta_n_confirmed"] = boruta.get("n_confirmed")
        values["boruta_n_iterations"] = boruta.get("n_iterations")
    else:
        values["boruta_n_confirmed"] = None
        values["boruta_n_iterations"] = None
        absent.extend(["boruta_n_confirmed", "boruta_n_iterations"])

    return Draw(
        source_path=rel,
        artifact_dir=metadata_path.parent.name,
        values=values,
        absent_fields=tuple(absent),
        content_sha256=content_sha,
    )


def iter_metadata_paths(models_dir: Path, *, recursive: bool) -> Iterator[Path]:
    """Yield candidate ``metadata.json`` paths under ``models_dir``.

    Non-recursive (the default) looks exactly one level down, which is the
    shape of a models directory. ``--recursive`` is for trial output trees
    (e.g. the VS-10 paired-retrain tree, whose arms nest under
    ``_determinism/<arm>/<replicate>/``).
    """
    pattern = "**/metadata.json" if recursive else "*/metadata.json"
    yield from sorted(models_dir.glob(pattern))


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
            handle.write(json.dumps(row, sort_keys=True, default=str) + "\n")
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

    for meta_path in iter_metadata_paths(models_dir, recursive=recursive):
        if not _matches(meta_path.parent.name, prefixes):
            continue
        outcome = read_artifact(meta_path, source_root=models_dir)
        if isinstance(outcome, Draw):
            result.draws.append(outcome)
        else:
            result.skips.append(outcome)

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
        "--models-dir", type=Path, required=True, help="Directory of model artifacts."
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
        help="Artifact dirname prefix to include (repeatable; default 'equities').",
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
    if not args.models_dir.is_dir():
        print(f"error: not a directory: {args.models_dir}", file=sys.stderr)
        return 2
    result = harvest(
        args.models_dir,
        args.series,
        recursive=args.recursive,
        prefixes=tuple(args.prefix) if args.prefix else ("equities",),
        source_host=args.source_host,
        dry_run=args.dry_run,
    )
    print(format_report(result, dry_run=args.dry_run))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
