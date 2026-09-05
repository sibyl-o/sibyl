"""Tests for the equities draw-series harvester.

The load-bearing behaviours, in the order the module's contract states them:
idempotency keyed on content (not path or order), fail-closed basis selection
with a RECORDED reason for every refusal, and explicit absence rather than a
default bucket for provenance the older artifacts never carried.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "harvest_equities_draws.py"


def _load():
    spec = importlib.util.spec_from_file_location("harvest_equities_draws", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["harvest_equities_draws"] = mod
    spec.loader.exec_module(mod)
    return mod


m = _load()

CURRENT_BASIS = m.CURRENT_BASIS
IDENTITY_FIELDS = m.IDENTITY_FIELDS
SOURCE_KIND = m.SOURCE_KIND
Draw = m.Draw
SkipReason = m.SkipReason
classify_basis = m.classify_basis
draw_id_for = m.draw_id_for
existing_ids = m.existing_ids
format_report = m.format_report
harvest = m.harvest
read_artifact = m.read_artifact
skips_path_for = m.skips_path_for

FIXED_NOW = datetime(2026, 9, 5, 12, 0, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Fixture builders — shaped on the real gmk artifacts
# ---------------------------------------------------------------------------


def _corrected_metadata(**overrides: Any) -> dict[str, Any]:
    """Shaped on gmk ``models/equities_v9_20260829/metadata.json``."""
    doc: dict[str, Any] = {
        "domain": "equities",
        "mode": "cross_sectional",
        "n_features": 108,
        "n_features_original": 546,
        "target_horizon_days": 252,
        "model_type": "lambdarank",
        "use_boruta": True,
        "metrics": {
            "rank_ic": 0.014415,
            "rank_ic_std": 0.052161,
            "rank_ic_ir": 0.2764,
            "n_periods": 50,
            "hit_rate": 0.54,
            "use_meta_features": False,
            "basis": CURRENT_BASIS,
        },
        "trained_at": "2026-08-29T16:47:35.377969+00:00",
        "boruta": {"n_confirmed": 108, "n_rejected": 73, "n_iterations": 20},
    }
    doc.update(overrides)
    return doc


def _retired_metadata(**overrides: Any) -> dict[str, Any]:
    """A stamped retired-basis artifact."""
    doc = _corrected_metadata()
    doc["metrics"] = {**doc["metrics"], "basis": "per_ticker_phase", "n_periods": 148}
    doc["trained_at"] = "2026-06-13T16:29:22.009889+00:00"
    doc.update(overrides)
    return doc


def _unstamped_metadata(**overrides: Any) -> dict[str, Any]:
    """Shaped on the GATE BAR run (``ab_sharedcal/model_out``) and on
    ``equities_v9_20260802``: corrected sampling in fact, but trained before
    PR #1644 added the stamp, so the bytes cannot prove it."""
    doc = _corrected_metadata()
    metrics = dict(doc["metrics"])
    metrics.pop("basis")
    metrics["rank_ic"] = 0.056252
    metrics["rank_ic_ir"] = 1.8822
    doc["metrics"] = metrics
    doc["trained_at"] = "2026-08-02T22:50:21.015480+00:00"
    doc.update(overrides)
    return doc


def _write(root: Path, name: str, doc: dict[str, Any] | str) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    path = d / "metadata.json"
    if isinstance(doc, str):
        path.write_text(doc, encoding="utf-8")
    else:
        path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return path


@pytest.fixture
def models_dir(tmp_path: Path) -> Path:
    """A models directory holding one of every case the contract names."""
    root = tmp_path / "models"
    root.mkdir()
    _write(root, "equities_v9_20260829", _corrected_metadata())
    _write(root, "equities_v9_20260613", _retired_metadata())
    _write(root, "equities_v9_20260802", _unstamped_metadata())
    _write(root, "equities_v9_broken", "{ not valid json ,,,")
    return root


# ---------------------------------------------------------------------------
# Basis classification — fail-closed
# ---------------------------------------------------------------------------


def test_current_basis_matches_trainer_constant() -> None:
    """Pinned by test, not by import.

    The harvester duplicates the constant to avoid dragging LightGBM into a
    metadata reader; this test is what stops the duplicate from drifting. If
    the trainer renames its basis, this reddens and the harvester must follow —
    otherwise it would silently admit nothing forever.
    """
    from sibyl.domains.equities.trainer import SAMPLING_BASIS

    assert CURRENT_BASIS == SAMPLING_BASIS


@pytest.mark.parametrize(
    ("metrics", "expected"),
    [
        ({"basis": CURRENT_BASIS}, None),
        ({}, SkipReason.BASIS_ABSENT),
        ({"basis": None}, SkipReason.BASIS_ABSENT),
        ({"basis": "per_ticker_phase"}, SkipReason.BASIS_RETIRED),
        ({"basis": "something_new"}, SkipReason.BASIS_UNRECOGNISED),
        ({"basis": 17}, SkipReason.BASIS_UNRECOGNISED),
    ],
)
def test_classify_basis(metrics: dict[str, Any], expected: str | None) -> None:
    reason, _ = classify_basis(metrics)
    assert reason == expected


def test_unrecognised_basis_records_the_offending_value() -> None:
    """A refusal that does not say WHAT it refused is not a recorded reason."""
    reason, detail = classify_basis({"basis": "shared_calendar_v2"})
    assert reason == SkipReason.BASIS_UNRECOGNISED
    assert detail == "shared_calendar_v2"


# ---------------------------------------------------------------------------
# read_artifact — one of every fixture case
# ---------------------------------------------------------------------------


def test_correct_basis_artifact_is_admitted(models_dir: Path) -> None:
    out = read_artifact(
        models_dir / "equities_v9_20260829" / "metadata.json", source_root=models_dir
    )
    assert isinstance(out, Draw)
    assert out.values["rank_ic"] == pytest.approx(0.014415)
    assert out.values["basis"] == CURRENT_BASIS
    assert out.values["n_periods"] == 50
    assert out.values["n_features"] == 108
    assert out.values["boruta_n_confirmed"] == 108
    assert out.artifact_dir == "equities_v9_20260829"


def test_retired_basis_artifact_is_skipped_with_reason(models_dir: Path) -> None:
    out = read_artifact(
        models_dir / "equities_v9_20260613" / "metadata.json", source_root=models_dir
    )
    assert not isinstance(out, Draw)
    assert out.reason == SkipReason.BASIS_RETIRED
    assert out.detail == "per_ticker_phase"


def test_artifact_with_no_basis_at_all_is_skipped(models_dir: Path) -> None:
    """The gate-bar case.

    ``ab_sharedcal/model_out`` (rank_ic 0.056252) IS the ADR-028 promotion bar
    and its sampling really was corrected — but it predates the stamp, so its
    corrected status is attested only by prose. The harvester must refuse it
    rather than trust the document, and must say why.
    """
    out = read_artifact(
        models_dir / "equities_v9_20260802" / "metadata.json", source_root=models_dir
    )
    assert not isinstance(out, Draw)
    assert out.reason == SkipReason.BASIS_ABSENT
    assert out.content_sha256 is not None


def test_malformed_json_is_skipped_not_raised(models_dir: Path) -> None:
    out = read_artifact(models_dir / "equities_v9_broken" / "metadata.json", source_root=models_dir)
    assert not isinstance(out, Draw)
    assert out.reason == SkipReason.METADATA_UNREADABLE
    assert "JSONDecodeError" in (out.detail or "")


def test_missing_metadata_file_is_skipped(tmp_path: Path) -> None:
    """gmk's ``models/equities_v9_20260905`` is a real empty directory."""
    (tmp_path / "equities_v9_20260905").mkdir(parents=True)
    out = read_artifact(tmp_path / "equities_v9_20260905" / "metadata.json", source_root=tmp_path)
    assert not isinstance(out, Draw)
    assert out.reason == SkipReason.METADATA_MISSING


def test_non_object_json_is_skipped(tmp_path: Path) -> None:
    _write(tmp_path, "equities_list", "[1, 2, 3]")
    out = read_artifact(tmp_path / "equities_list" / "metadata.json", source_root=tmp_path)
    assert not isinstance(out, Draw)
    assert out.reason == SkipReason.METADATA_UNREADABLE


def test_current_basis_without_rank_ic_is_skipped(tmp_path: Path) -> None:
    doc = _corrected_metadata()
    doc["metrics"] = {k: v for k, v in doc["metrics"].items() if k != "rank_ic"}
    _write(tmp_path, "equities_no_ic", doc)
    out = read_artifact(tmp_path / "equities_no_ic" / "metadata.json", source_root=tmp_path)
    assert not isinstance(out, Draw)
    assert out.reason == SkipReason.RANK_IC_ABSENT


# ---------------------------------------------------------------------------
# Honest absence
# ---------------------------------------------------------------------------


def test_absent_provenance_is_named_not_defaulted(models_dir: Path) -> None:
    """The weekly artifacts predate the VS-10 provenance fields.

    A null that is not NAMED is indistinguishable from a field the reader
    forgot to look at; the repo's standing rule is that a missing signal must
    never become a default bucket.
    """
    out = read_artifact(
        models_dir / "equities_v9_20260829" / "metadata.json", source_root=models_dir
    )
    assert isinstance(out, Draw)
    for missing in ("random_state", "best_iteration", "data_end_date"):
        assert out.values[missing] is None
        assert missing in out.absent_fields


def test_present_provenance_is_not_listed_absent(tmp_path: Path) -> None:
    """Shaped on ``ab_meta_20260902/baseline_seed7`` (the VS-10 trial arms)."""
    doc = _corrected_metadata(
        random_state=7,
        best_iteration=1,
        use_early_stopping=True,
        lgbm_deterministic=True,
    )
    _write(tmp_path, "equities_seed7", doc)
    out = read_artifact(tmp_path / "equities_seed7" / "metadata.json", source_root=tmp_path)
    assert isinstance(out, Draw)
    assert out.values["random_state"] == 7
    assert out.values["best_iteration"] == 1
    for present in ("random_state", "best_iteration", "use_early_stopping"):
        assert present not in out.absent_fields
    # data_end_date is still never written by the trainer.
    assert "data_end_date" in out.absent_fields


def test_seed_zero_is_a_value_not_an_absence(tmp_path: Path) -> None:
    """Null test on the absence rule: falsy is not missing.

    ``best_iteration=0`` and ``random_state=0`` are real recorded values. If
    the reader used truthiness they would be filed as unknown, which is the
    default-bucket defect in the opposite direction.
    """
    _write(tmp_path, "equities_zero", _corrected_metadata(random_state=0, best_iteration=0))
    out = read_artifact(tmp_path / "equities_zero" / "metadata.json", source_root=tmp_path)
    assert isinstance(out, Draw)
    assert out.values["random_state"] == 0
    assert out.values["best_iteration"] == 0
    assert "random_state" not in out.absent_fields
    assert "best_iteration" not in out.absent_fields


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------


def test_draw_id_is_stable_across_repeated_computation() -> None:
    values = {k: i for i, k in enumerate(IDENTITY_FIELDS)}
    assert draw_id_for(values) == draw_id_for(dict(reversed(list(values.items()))))


def test_draw_id_ignores_location(tmp_path: Path) -> None:
    """Archiving must not mint a second row.

    ``equities_v9_20260808`` really did move from ``models/`` to
    ``models/_archive/``; a path-keyed series would double-count it.
    """
    doc = _corrected_metadata()
    live = tmp_path / "live"
    arch = tmp_path / "arch"
    live.mkdir()
    arch.mkdir()
    a = read_artifact(_write(live, "equities_x", doc), source_root=live)
    b = read_artifact(_write(arch, "_archive/equities_x", doc), source_root=arch)
    assert isinstance(a, Draw) and isinstance(b, Draw)
    assert a.source_path != b.source_path
    assert a.draw_id() == b.draw_id()


def test_draw_id_separates_runs_differing_only_in_trained_at(tmp_path: Path) -> None:
    """The VS-10 determinism replicates a/b are byte-identical but for the
    timestamp; they are two runs and must be two rows."""
    a_doc = _corrected_metadata(trained_at="2026-09-02T12:12:56.464548+00:00")
    b_doc = _corrected_metadata(trained_at="2026-09-02T12:51:55.307761+00:00")
    a = read_artifact(_write(tmp_path, "equities_a", a_doc), source_root=tmp_path)
    b = read_artifact(_write(tmp_path, "equities_b", b_doc), source_root=tmp_path)
    assert isinstance(a, Draw) and isinstance(b, Draw)
    assert a.draw_id() != b.draw_id()


def test_draw_id_separates_runs_differing_only_in_seed(tmp_path: Path) -> None:
    a = read_artifact(
        _write(tmp_path, "equities_s7", _corrected_metadata(random_state=7)),
        source_root=tmp_path,
    )
    b = read_artifact(
        _write(tmp_path, "equities_s42", _corrected_metadata(random_state=42)),
        source_root=tmp_path,
    )
    assert isinstance(a, Draw) and isinstance(b, Draw)
    assert a.draw_id() != b.draw_id()


# ---------------------------------------------------------------------------
# Harvest + idempotency
# ---------------------------------------------------------------------------


def test_harvest_admits_only_the_current_basis(models_dir: Path, tmp_path: Path) -> None:
    series = tmp_path / "series.jsonl"
    result = harvest(models_dir, series, now=FIXED_NOW, source_host="gmk")

    assert len(result.draws) == 1
    assert result.appended_draws == 1
    rows = [json.loads(x) for x in series.read_text().splitlines()]
    assert [r["artifact_dir"] for r in rows] == ["equities_v9_20260829"]
    assert rows[0]["basis"] == CURRENT_BASIS
    assert rows[0]["source_kind"] == SOURCE_KIND
    assert rows[0]["source_host"] == "gmk"
    assert rows[0]["harvested_at"] == FIXED_NOW.isoformat()


def test_harvest_records_every_skip_with_a_reason(models_dir: Path, tmp_path: Path) -> None:
    series = tmp_path / "series.jsonl"
    harvest(models_dir, series, now=FIXED_NOW)

    skips = [json.loads(x) for x in skips_path_for(series).read_text().splitlines()]
    by_dir = {Path(r["source_path"]).parent.name: r["reason"] for r in skips}
    assert by_dir == {
        "equities_v9_20260613": SkipReason.BASIS_RETIRED,
        "equities_v9_20260802": SkipReason.BASIS_ABSENT,
        "equities_v9_broken": SkipReason.METADATA_UNREADABLE,
    }


def test_no_artifact_is_silently_dropped(models_dir: Path, tmp_path: Path) -> None:
    """Every candidate on disk lands in exactly one of the two logs."""
    series = tmp_path / "series.jsonl"
    harvest(models_dir, series, now=FIXED_NOW)
    n_on_disk = len(list(models_dir.glob("*/metadata.json")))
    n_logged = len(series.read_text().splitlines()) + len(
        skips_path_for(series).read_text().splitlines()
    )
    assert n_logged == n_on_disk == 4


def test_rerun_is_idempotent(models_dir: Path, tmp_path: Path) -> None:
    series = tmp_path / "series.jsonl"
    first = harvest(models_dir, series, now=FIXED_NOW)
    before = series.read_text()
    before_skips = skips_path_for(series).read_text()

    later = datetime(2026, 9, 6, 9, 0, 0, tzinfo=UTC)
    second = harvest(models_dir, series, now=later)

    assert first.appended_draws == 1
    assert second.appended_draws == 0
    assert second.duplicate_draws == 1
    assert second.appended_skips == 0
    assert second.duplicate_skips == 3
    assert series.read_text() == before
    assert skips_path_for(series).read_text() == before_skips


def test_rerun_after_a_new_artifact_appends_only_the_new_one(
    models_dir: Path, tmp_path: Path
) -> None:
    series = tmp_path / "series.jsonl"
    harvest(models_dir, series, now=FIXED_NOW)
    _write(
        models_dir,
        "equities_v9_20260905",
        _corrected_metadata(trained_at="2026-09-05T16:40:00+00:00", metrics_marker=1),
    )
    result = harvest(models_dir, series, now=FIXED_NOW)
    assert result.appended_draws == 1
    assert result.duplicate_draws == 1
    rows = [json.loads(x) for x in series.read_text().splitlines()]
    assert len(rows) == 2
    assert len({r["draw_id"] for r in rows}) == 2


def test_duplicate_within_one_batch_is_appended_once(tmp_path: Path) -> None:
    """The same run present twice on disk (live + archived copy) is one draw."""
    root = tmp_path / "models"
    root.mkdir()
    doc = _corrected_metadata()
    _write(root, "equities_v9_20260808", doc)
    _write(root, "_archive/equities_v9_20260808", doc)
    series = tmp_path / "series.jsonl"
    result = harvest(root, series, recursive=True, now=FIXED_NOW)
    assert len(result.draws) == 2
    assert result.appended_draws == 1
    assert result.duplicate_draws == 1


def test_dry_run_writes_nothing(models_dir: Path, tmp_path: Path) -> None:
    series = tmp_path / "series.jsonl"
    result = harvest(models_dir, series, dry_run=True, now=FIXED_NOW)
    assert len(result.draws) == 1
    assert result.appended_draws == 0
    assert not series.exists()
    assert not skips_path_for(series).exists()


def test_recursive_finds_nested_trial_arms(tmp_path: Path) -> None:
    root = tmp_path / "ab_meta_20260902"
    _write(root, "equities_baseline_seed7", _corrected_metadata(random_state=7))
    _write(
        root,
        "_determinism/baseline/a/equities_baseline_seed42",
        _corrected_metadata(random_state=42),
    )
    series = tmp_path / "series.jsonl"
    shallow = harvest(root, series, recursive=False, dry_run=True, now=FIXED_NOW)
    deep = harvest(root, series, recursive=True, dry_run=True, now=FIXED_NOW)
    assert len(shallow.draws) == 1
    assert len(deep.draws) == 2


def test_prefix_filter_excludes_other_domains(tmp_path: Path) -> None:
    root = tmp_path / "models"
    root.mkdir()
    _write(root, "equities_v9_x", _corrected_metadata())
    _write(root, "crypto_v16b", _corrected_metadata())
    series = tmp_path / "series.jsonl"
    result = harvest(root, series, dry_run=True, now=FIXED_NOW)
    assert [d.artifact_dir for d in result.draws] == ["equities_v9_x"]


def test_existing_ids_tolerates_a_corrupt_line(tmp_path: Path) -> None:
    path = tmp_path / "series.jsonl"
    path.write_text('{"draw_id": "abc"}\nnot json\n\n{"no_key": 1}\n', encoding="utf-8")
    assert existing_ids(path, "draw_id") == {"abc"}


def test_corrupt_series_line_does_not_lose_dedup_of_good_rows(
    models_dir: Path, tmp_path: Path
) -> None:
    """A torn line must not cause the whole series to be re-appended."""
    series = tmp_path / "series.jsonl"
    harvest(models_dir, series, now=FIXED_NOW)
    with series.open("a", encoding="utf-8") as fh:
        fh.write('{"draw_id": "trunc\n')
    result = harvest(models_dir, series, now=FIXED_NOW)
    assert result.appended_draws == 0
    assert result.duplicate_draws == 1


def test_report_names_the_skip_reasons(models_dir: Path, tmp_path: Path) -> None:
    result = harvest(models_dir, tmp_path / "s.jsonl", dry_run=True, now=FIXED_NOW)
    text = format_report(result, dry_run=True)
    assert "equities_v9_20260829" in text
    assert SkipReason.BASIS_ABSENT in text
    assert SkipReason.BASIS_RETIRED in text
    assert SkipReason.METADATA_UNREADABLE in text
