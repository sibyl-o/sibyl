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

WHICH FEATURE CODE COMPUTED IT
------------------------------
``metrics.basis`` fail-closes on how a metric was SAMPLED. Nothing fail-closes on
what the FEATURES were, and PR #2115 moves them: a naive ``as_of`` carrying a time
now resolves to an exact-instant cut instead of being refused, so the gkx
market-relative features (``beta``, ``beta_squared``, ``coskewness``,
``downside_beta``) get a populated SPY block where they previously got an empty
one. Draws either side of that merge are two measurement processes in one file.
Every row therefore carries ``code_build_sha`` (plus ``code_build_sha_source``),
and the readback below reports observations PER REGIME so a pooled ``sd`` is a
choice rather than an accident. The stamp is deliberately NOT part of ``draw_id``
or ``replicate_group`` — a build sha inside an identity digest forks the identity
on every deploy and an append-only series then never accumulates.

THIS SCRIPT NEVER STAMPS ITS OWN BUILD. It walks artifacts it did not write, some
of them months old, so its build says nothing about theirs: it records what the
artifact's own ``build_sha`` states, and ``null`` (named in ``absent_fields``)
when the artifact states nothing. Only the trainer's live append may fall back to
its exec-pinned env, because there the writer IS the producer.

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
import json
import sys
from collections.abc import Sequence
from pathlib import Path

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

# THE CONTRACT LIVES IN THE PACKAGE, NOT HERE. `EquitiesModelTrainer` appends to
# the same series at the end of every run, and both writers must agree exactly on
# what identifies a row — a second implementation of `draw_id_for` would drift and
# silently split one observation into two, biasing the dispersion narrow.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sibyl.domains.equities.draw_series import (  # noqa: E402,F401
    _ON_BASIS_FIELDS,
    CODE_BUILD_FIELD,
    CODE_BUILD_SOURCE_FIELD,
    CODE_REGIME_UNKNOWN,
    CODE_REGIME_UNSTAMPED,
    CURRENT_BASIS,
    HARVESTER_VERSION,
    IDENTITY_FIELDS,
    RETIRED_BASES,
    SCHEMA_VERSION,
    SOURCE_HARVEST,
    SOURCE_LIVE,
    Draw,
    HarvestResult,
    Skip,
    SkipReason,
    _matches,
    _sha256_hex,
    append_rows,
    classify_basis,
    classify_measurement_kind,
    code_regime_of,
    draw_id_for,
    existing_ids,
    format_report,
    harvest,
    iter_artifact_dirs,
    read_artifact,
    replicate_group_for,
    skips_path_for,
    validate_metric,
)

#: Re-exported under the old name so the CLI and its tests keep one vocabulary.
SOURCE_KIND = SOURCE_HARVEST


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
        # OBSERVATIONS PER FEATURE-CODE REGIME. `basis` fail-closes on how the
        # metric was sampled; nothing fail-closes on what the FEATURES were, and
        # a merge that moves feature values (PR #2115 populates the SPY block
        # behind beta/coskewness/downside_beta) silently starts a second
        # population in the same file. Pooling them into one sd is the narrowing
        # direction — `reference - k*sd` then RISES and halts a healthy book —
        # so the readback names the split instead of leaving it to be noticed.
        by_regime: dict[str, set[str]] = {}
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
                        by_regime.setdefault(code_regime_of(row), set()).add(row["replicate_group"])
        print(
            f"\nseries now holds {series_rows} rows = "
            f"{len(series_groups)} distinct observations (replicate groups). "
            f"Use the OBSERVATION count as n; collapsing is not automatic."
        )
        if by_regime:
            print("observations by feature-code regime (segment before taking any moment):")
            for regime in sorted(by_regime):
                label = {
                    CODE_REGIME_UNSTAMPED: (
                        f"{CODE_REGIME_UNSTAMPED} (row predates {CODE_BUILD_FIELD})"
                    ),
                    CODE_REGIME_UNKNOWN: (
                        f"{CODE_REGIME_UNKNOWN} (build was asked for and unavailable)"
                    ),
                }.get(regime, regime)
                print(f"  {label}: {len(by_regime[regime])}")
            if len(by_regime) > 1:
                print(
                    "  WARNING: more than one regime is present. A dispersion taken over "
                    "ALL of them pools distinct measurement processes into one sd; that is "
                    "the direction that raises a `reference - k*sd` floor."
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
