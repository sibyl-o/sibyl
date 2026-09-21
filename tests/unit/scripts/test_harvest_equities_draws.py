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


# ---------------------------------------------------------------------------
# The gmk shapes, verbatim
#
# The fixtures above rename the VS-10 trial arms to `equities_baseline_seed7`
# so the default prefix matches. The real tree has no such prefix, which is why
# the docstring's own `--recursive` example returned ZERO draws and no test saw
# it. Everything below uses the directory names that are actually on disk.
# ---------------------------------------------------------------------------

_BASIS = CURRENT_BASIS


def _meta(ic: float, **root_extra: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "n_features": 108,
        "model_type": "lambdarank",
        "target_horizon_days": 252,
        "trained_at": root_extra.pop("trained_at", "2026-08-15T00:00:00+00:00"),
        "metrics": {"rank_ic": ic, "rank_ic_ir": 0.5, "n_periods": 50, "basis": _BASIS},
    }
    doc.update(root_extra)
    return doc


@pytest.fixture
def gmk(tmp_path: Path) -> Path:
    """`models/` and `ab_meta_20260902/` as they exist on the production host."""
    v7 = _meta(0.0474, trained_at="2026-04-12T15:51:15.839990+00:00")
    v7["metrics"].update(
        {
            "artifact_trained_on_basis": "per_ticker_phase",
            "artifact_scored_on_basis": _BASIS,
            "rebaselined_at": "2026-08-04",
            "gate_bar_rank_ic": 0.0563,
            "gate_bar_rank_ic_ir": 1.88,
        }
    )
    _write(tmp_path / "models", "equities_v7", v7)
    for name, ic in (
        ("equities_v9_20260815", -0.017288),
        ("equities_v9_20260822", 0.025638),
        ("equities_v9_20260829", 0.014415),
        ("equities_v9_20260905", 0.042517),
    ):
        _write(
            tmp_path / "models", name, _meta(ic, trained_at=f"2026-08-{name[-2:]}T00:00:00+00:00")
        )
    _write(tmp_path / "models", "_archive/equities_v9_20260808", _meta(-0.050272))
    (tmp_path / "models" / "equities_v9_20260912").mkdir(parents=True)  # failed retrain

    trial = tmp_path / "ab_meta_20260902"
    for name, ic in (
        ("baseline_seed7", -0.042459),
        ("baseline_seed42", -0.007504),
        ("baseline_seed101", 0.012423),
    ):
        _write(trial, name, _meta(ic, trained_at="2026-09-02T10:00:00+00:00"))
    _write(
        trial,
        "_determinism/baseline/a/baseline_seed42",
        _meta(-0.007504, trained_at="2026-09-02T11:00:00+00:00"),
    )
    _write(
        trial,
        "_determinism/baseline/a/baseline_seed42.superseded.rerun.20260902T113006Z",
        _meta(-0.007504, trained_at="2026-09-02T11:30:06+00:00"),
    )
    _write(
        trial,
        "_determinism/baseline/b/baseline_seed42",
        _meta(-0.007504, trained_at="2026-09-02T12:00:00+00:00"),
    )
    _write(
        trial,
        "_determinism/treatment/a/treatment_seed42",
        _meta(-0.017428, trained_at="2026-09-02T12:12:56+00:00"),
    )
    _write(
        trial,
        "_determinism/treatment/b/treatment_seed42",
        _meta(-0.017428, trained_at="2026-09-02T12:51:55+00:00"),
    )
    return tmp_path


class TestTheDocumentedModelsDirCommand:
    """`--models-dir <models>` with no other flags — the first USAGE example."""

    def test_the_archived_weekly_is_no_longer_invisible(self, gmk: Path, tmp_path: Path) -> None:
        """`equities_v9_20260808` lives ONLY in `models/_archive/`.

        The one-level `*/metadata.json` glob could not reach it, so the
        documented command silently omitted the largest-magnitude weekly AND
        recorded no skip for it — a draw absent from both logs. Any dispersion
        taken from what the command DID emit came out ~26% narrower, which is
        the direction that raises a `reference - k*sd` floor and halts a healthy
        book.
        """
        series = tmp_path / "s.jsonl"
        result = m.harvest(gmk / "models", series, now=FIXED_NOW)
        admitted = {d.artifact_dir for d in result.draws}
        assert "equities_v9_20260808" in admitted, "the archived weekly is still invisible"
        assert admitted == {
            "equities_v9_20260808",
            "equities_v9_20260815",
            "equities_v9_20260822",
            "equities_v9_20260829",
            "equities_v9_20260905",
        }

    def test_the_v7_rescore_is_refused_with_its_reason(self, gmk: Path, tmp_path: Path) -> None:
        """It was the ONLY draw the harvester admitted locally, and it is not a retrain."""
        result = m.harvest(gmk / "models", tmp_path / "s.jsonl", now=FIXED_NOW)
        by_dir = {Path(s.source_path).parent.name: s for s in result.skips}
        assert by_dir["equities_v7"].reason == SkipReason.TRAINED_ON_RETIRED_BASIS
        assert "per_ticker_phase" in (by_dir["equities_v7"].detail or "")
        assert "equities_v7" not in {d.artifact_dir for d in result.draws}

    def test_a_failed_retrain_is_a_recorded_refusal_not_a_silence(
        self, gmk: Path, tmp_path: Path
    ) -> None:
        """`metadata_missing` was unreachable through `harvest()`.

        The glob only yielded directories that HAD a metadata.json, so an empty
        one was never a candidate. gmk's `equities_v9_20260905` was exactly that
        when this tool was written. "Nothing is silently dropped" was false.
        """
        series = tmp_path / "s.jsonl"
        result = m.harvest(gmk / "models", series, now=FIXED_NOW)
        missing = [s for s in result.skips if s.reason == SkipReason.METADATA_MISSING]
        assert [Path(s.source_path).parent.name for s in missing] == ["equities_v9_20260912"]
        assert "equities_v9_20260912" in skips_path_for(series).read_text()


class TestTheDocumentedTwoRootCommand:
    """Both roots, one invocation — the second USAGE example."""

    def _run(self, gmk: Path, series: Path) -> list[Any]:
        draws = []
        for root in (gmk / "models", gmk / "ab_meta_20260902"):
            res = m.harvest(
                root,
                series,
                recursive=True,
                prefixes=("equities", "baseline", "treatment"),
                now=FIXED_NOW,
            )
            draws += res.draws
        return draws

    def test_one_invocation_reaches_both_roots(self, gmk: Path, tmp_path: Path) -> None:
        draws = self._run(gmk, tmp_path / "s.jsonl")
        dirs = {d.artifact_dir for d in draws}
        assert "equities_v9_20260808" in dirs and "baseline_seed7" in dirs

    def test_the_superseded_rerun_is_refused(self, gmk: Path, tmp_path: Path) -> None:
        """It is named `.superseded.rerun.` on disk and was admitted anyway,
        because `--prefix` matches by `startswith` and nothing read the name."""
        res = m.harvest(
            gmk / "ab_meta_20260902",
            tmp_path / "s.jsonl",
            recursive=True,
            prefixes=("baseline", "treatment"),
            now=FIXED_NOW,
        )
        assert not any(".superseded." in d.artifact_dir for d in res.draws)
        assert [s.reason for s in res.skips if ".superseded." in (s.detail or "")] == [
            SkipReason.SUPERSEDED
        ]

    def test_replicates_are_separate_ROWS_but_one_OBSERVATION(
        self, gmk: Path, tmp_path: Path
    ) -> None:
        """The fix for the dispersion collapse, stated as arithmetic.

        The determinism replicates are byte-identical but for `trained_at`, so
        they are distinct `draw_id`s on purpose — a run catalogue should show
        every execution. They are ONE statistical draw, and a consumer taking a
        moment over rows counts seed 42 three times, pulling the sd toward zero.
        """
        draws = self._run(gmk, tmp_path / "s.jsonl")
        assert len({d.draw_id() for d in draws}) == len(draws), "rows must stay distinct"
        groups = {d.replicate_group() for d in draws}
        assert len(draws) == 12
        assert len(groups) == 9, "replicates did not collapse to one observation each"

        by_group: dict[str, list[float]] = {}
        for d in draws:
            by_group.setdefault(d.replicate_group(), []).append(d.values["rank_ic"])
        # every group is internally constant — a replicate cannot change the value
        assert all(len(set(v)) == 1 for v in by_group.values())

        import statistics

        rows_sd = statistics.stdev([d.values["rank_ic"] for d in draws])
        obs_sd = statistics.stdev([v[0] for v in by_group.values()])
        assert rows_sd < obs_sd, (
            "counting replicates as draws must bias the sd NARROW — if this "
            f"flips, the direction argument is wrong (rows={rows_sd:.4f} obs={obs_sd:.4f})"
        )


class TestTheHonestAbsenceListNamesFieldsThatExist:
    def test_v7s_real_on_basis_fields_are_read_not_reported_absent(self, gmk: Path) -> None:
        """Four of the five names looked for were written by nothing in the repo,
        and `gate_bar_rank_ic_ir = 1.88` was reported absent because the code
        asked for `gate_bar_ir`. The row said the artifact was silent about
        something it had stated."""
        out = read_artifact(
            gmk / "models" / "equities_v7" / "metadata.json", source_root=gmk / "models"
        )
        # v7 is refused as a re-score now, so read the fields off a native twin.
        assert not isinstance(out, Draw)
        assert out.reason == SkipReason.TRAINED_ON_RETIRED_BASIS

    def test_a_native_artifact_carrying_them_records_the_values(self, tmp_path: Path) -> None:
        doc = _meta(0.05)
        doc["metrics"].update(
            {
                "artifact_trained_on_basis": CURRENT_BASIS,
                "artifact_scored_on_basis": CURRENT_BASIS,
                "gate_bar_rank_ic": 0.0563,
                "gate_bar_rank_ic_ir": 1.88,
            }
        )
        out = read_artifact(_write(tmp_path, "equities_native", doc), source_root=tmp_path)
        assert isinstance(out, Draw)
        assert out.values["gate_bar_rank_ic_ir"] == 1.88
        assert out.values["artifact_trained_on_basis"] == CURRENT_BASIS
        for present in ("gate_bar_rank_ic_ir", "artifact_trained_on_basis"):
            assert present not in out.absent_fields, f"{present} was present and named absent"

    def test_every_name_looked_for_is_reachable(self, tmp_path: Path) -> None:
        """Guard the vocabulary itself: a name no writer emits pads the absence
        list forever and cannot be distinguished from a real absence."""
        doc = _meta(0.05)
        doc["metrics"].update(dict.fromkeys(m._ON_BASIS_FIELDS, "x"))
        # ...except the two basis fields, whose VALUES are load-bearing: a
        # trained-on basis that is not the current one is a re-score and gets
        # refused before any field is read. (This test asserted otherwise on its
        # first run, which is the classifier doing its job.)
        doc["metrics"]["artifact_trained_on_basis"] = CURRENT_BASIS
        doc["metrics"]["artifact_scored_on_basis"] = CURRENT_BASIS
        out = read_artifact(_write(tmp_path, "equities_all", doc), source_root=tmp_path)
        assert isinstance(out, Draw)
        for name in m._ON_BASIS_FIELDS:
            assert out.values[name] is not None, f"{name} is unreachable — no writer emits it"
            assert name not in out.absent_fields


class TestRankIcIsValidatedNotJustPresent:
    @pytest.mark.parametrize(
        ("value", "why"),
        [
            (float("nan"), "NaN serialises as the bare token NaN — invalid JSON"),
            (float("inf"), "infinite"),
            ("0.5", "a string"),
            (True, "a bool is an int in Python"),
            (1.5, "outside [-1, 1]"),
        ],
    )
    def test_an_unusable_rank_ic_is_refused(self, tmp_path: Path, value: Any, why: str) -> None:
        doc = _meta(0.0)
        doc["metrics"]["rank_ic"] = value
        out = read_artifact(_write(tmp_path, "equities_bad", doc), source_root=tmp_path)
        assert not isinstance(out, Draw), f"admitted {value!r} ({why})"
        assert out.reason == SkipReason.RANK_IC_INVALID

    def test_the_series_never_contains_a_non_json_token(self, tmp_path: Path) -> None:
        """The row was appended BEFORE the report rendered, so a NaN became
        permanent in an append-only file and only then crashed the run."""
        root = tmp_path / "models"
        doc = _meta(0.0)
        doc["metrics"]["rank_ic"] = float("nan")
        _write(root, "equities_nan", doc)
        _write(root, "equities_ok", _meta(0.02))
        series = tmp_path / "s.jsonl"
        m.harvest(root, series, now=FIXED_NOW)
        assert "NaN" not in series.read_text()
        assert len(series.read_text().splitlines()) == 1

    def test_a_non_object_metrics_is_not_filed_as_a_missing_basis(self, tmp_path: Path) -> None:
        doc = _meta(0.02)
        doc["metrics"] = ["not", "an", "object"]
        out = read_artifact(_write(tmp_path, "equities_listmetrics", doc), source_root=tmp_path)
        assert not isinstance(out, Draw)
        assert out.reason == SkipReason.METRICS_NOT_AN_OBJECT


# ---------------------------------------------------------------------------
# Round 2 — what an 11-agent adversarial verification found in the round-1 fixes
#
# Six of the seven claimed-closed findings were refuted. Three of the defects
# below are REGRESSIONS the round-1 traversal rewrite introduced, and every one
# of the statistical ones pushes the derived sd NARROW, which raises a
# `reference - k*sd` floor and halts a healthy book.
# ---------------------------------------------------------------------------


class TestNothingInvalidReachesTheAppendOnlyFile:
    def test_a_NaN_in_a_SIBLING_metric_is_refused(self, tmp_path: Path) -> None:
        """`validate_metric` guarded `rank_ic` alone.

        `rank_ic_ir` is an IDENTITY field — it is hashed into `draw_id` — and
        `rank_ic_std` is the dispersion VS-20 reads. A NaN in either serialised
        as the bare token `NaN`, which no RFC 8259 reader accepts, into a file
        that cannot be edited afterwards. Exit 0, no skip row.
        """
        raw = (
            '{"trained_at":"2026-08-01T00:00:00+00:00","metrics":{"rank_ic":0.014,'
            '"rank_ic_std":NaN,"rank_ic_ir":0.5,"n_periods":50,'
            '"basis":"shared_calendar_cross_section"}}'
        )
        out = read_artifact(_write(tmp_path, "equities_nan_sib", raw), source_root=tmp_path)
        assert not isinstance(out, Draw)
        assert out.reason == SkipReason.RANK_IC_INVALID
        assert "rank_ic_std" in (out.detail or "")

    def test_the_writer_itself_refuses_a_non_json_token(self, tmp_path: Path) -> None:
        """Belt to the validator's braces: even if a NaN got past the reader,
        `json.dumps` must not emit it. Default `allow_nan=True` would."""
        with pytest.raises(ValueError):
            m.append_rows(tmp_path / "s.jsonl", [{"draw_id": "x", "rank_ic": float("nan")}])

    def test_a_401_digit_integer_does_not_crash_the_run(self, tmp_path: Path) -> None:
        """`math.isfinite` COERCES, and float() on a huge int raises
        OverflowError — killing the process with earlier roots' rows already
        committed. The range check has to come first."""
        raw = (
            '{"trained_at":"2026-08-02T00:00:00+00:00","metrics":{"rank_ic":'
            + "9" * 401
            + ',"n_periods":50,"basis":"shared_calendar_cross_section"}}'
        )
        out = read_artifact(_write(tmp_path, "equities_bigint", raw), source_root=tmp_path)
        assert not isinstance(out, Draw)
        assert out.reason == SkipReason.RANK_IC_INVALID


class TestTheTrainersNoDataSentinelIsNotADraw:
    def test_n_periods_zero_is_refused(self, tmp_path: Path) -> None:
        """`compute_rank_ic` returns rank_ic=0.0/n_periods=0 when NO
        cross-section reached the 10-name floor, and the trainer writes that to
        metadata with the basis stamp like any real result. 0.0 is a finite real
        in [-1, 1], so it was admitted — a fabricated value sitting exactly at
        the mean, shrinking the dispersion the floor comes from."""
        doc = _meta(0.0)
        doc["metrics"].update({"n_periods": 0, "rank_ic_std": 0.0, "rank_ic_ir": 0.0})
        out = read_artifact(_write(tmp_path, "equities_sentinel", doc), source_root=tmp_path)
        assert not isinstance(out, Draw)
        assert out.reason == SkipReason.NO_MEASUREMENT

    def test_the_sentinel_would_have_shrunk_the_dispersion(self) -> None:
        """The direction, pinned as arithmetic rather than asserted in prose."""
        import statistics

        real = [-0.0503, 0.0256, 0.0425]
        assert statistics.stdev(real + [0.0]) < statistics.stdev(real)


class TestTheTraversalRegressionsFromRoundOne:
    def test_an_unreadable_directory_is_recorded_not_fatal_and_not_silent(
        self, tmp_path: Path
    ) -> None:
        """The round-1 walk replaced a glob (which suppressed OSError) with
        `iterdir()` + a `.exists()` stat, neither guarded: the default walk
        CRASHED losing every good draw, and the recursive walk — the mode the
        documented two-root command uses — dropped it SILENTLY at exit 0."""
        root = tmp_path / "models"
        _write(root, "equities_ok", _meta(0.02))
        bad = root / "equities_noread"
        bad.mkdir(parents=True)
        bad.chmod(0o000)
        try:
            series = tmp_path / "s.jsonl"
            result = m.harvest(root, series, now=FIXED_NOW)
            assert len(result.draws) == 1, "a good draw was lost to an unreadable sibling"
            reasons = [s.reason for s in result.skips]
            assert SkipReason.METADATA_UNREADABLE in reasons, "the unreadable dir left no record"
        finally:
            bad.chmod(0o755)

    def test_recursive_on_a_directory_that_IS_an_artifact(self, tmp_path: Path) -> None:
        """`rglob('*')` never yields the root, where the old
        `glob('**/metadata.json')` matched `<root>/metadata.json`. Pointing
        --recursive at an artifact returned 0 draws AND 0 skips."""
        _write(tmp_path, "equities_solo", _meta(0.03))
        res = m.harvest(
            tmp_path / "equities_solo", tmp_path / "s.jsonl", recursive=True, now=FIXED_NOW
        )
        assert len(res.draws) == 1

    def test_grouping_directories_are_not_phantom_failed_retrains(self, tmp_path: Path) -> None:
        """The trial tree's own grouping dirs are literally named `baseline` and
        `treatment`, so they matched the required prefixes and each produced a
        `metadata_missing` row — in an append-only log, where an operator
        counting failed retrains would find three where one exists."""
        trial = tmp_path / "trial"
        _write(trial, "baseline/a/baseline_seed42", _meta(-0.0075))
        _write(
            trial,
            "baseline/b/baseline_seed42",
            _meta(-0.0075, trained_at="2026-09-02T12:00:00+00:00"),
        )
        res = m.harvest(
            trial, tmp_path / "s.jsonl", recursive=True, prefixes=("baseline",), now=FIXED_NOW
        )
        assert [s.reason for s in res.skips] == [], (
            f"phantom skips: {[s.source_path for s in res.skips]}"
        )
        assert len(res.draws) == 2


class TestTheRescoreGateAgreesWithTheExtractor:
    def test_a_stamp_at_the_DOCUMENT_ROOT_is_not_bypassed(self, tmp_path: Path) -> None:
        """The gate read `metrics` only while the extractor read root-then-metrics,
        so a root-level stamp produced a row labelled `native_retrain_unattested`
        that CARRIED `artifact_trained_on_basis='per_ticker_phase'` — a row
        contradicting itself. Hand-edited metadata is what ADR-028 produced."""
        doc = _meta(0.03, artifact_trained_on_basis="per_ticker_phase")
        out = read_artifact(_write(tmp_path, "equities_rootstamp", doc), source_root=tmp_path)
        assert not isinstance(out, Draw)
        assert out.reason == SkipReason.TRAINED_ON_RETIRED_BASIS

    @pytest.mark.parametrize("bad", [["per_ticker_phase"], {"basis": "x"}, False, 0, 1.5])
    def test_a_malformed_stamp_is_refused_not_UPGRADED(self, tmp_path: Path, bad: Any) -> None:
        """A type-confused value fell through to `native_retrain` — labelled
        MORE strongly than an honestly-silent artifact."""
        doc = _meta(0.03)
        doc["metrics"]["artifact_trained_on_basis"] = bad
        out = read_artifact(_write(tmp_path, "equities_malformed", doc), source_root=tmp_path)
        assert not isinstance(out, Draw), f"admitted a {type(bad).__name__} stamp"

    def test_an_honestly_silent_artifact_is_still_admitted(self, tmp_path: Path) -> None:
        """The field postdates most artifacts; absence is not evidence."""
        out = read_artifact(_write(tmp_path, "equities_silent", _meta(0.03)), source_root=tmp_path)
        assert isinstance(out, Draw)
        assert out.values["measurement_kind"] == "native_retrain_unattested"


class TestIdentityDistinguishesWhatItMustNotCollapse:
    def test_the_two_trial_ARMS_cannot_share_a_replicate_group(self, tmp_path: Path) -> None:
        """`use_meta_features` was read into the row but was not an identity
        field, so a baseline and a treatment fit that TIE on every metric shared
        a group — and the docstring tells a consumer to collapse on it, which
        would destroy the pairing and discard a real draw. The tie is the
        pre-declared degenerate VS-10 case where Boruta keeps zero meta columns.
        """
        base = _meta(-0.0075)
        base["metrics"]["use_meta_features"] = False
        treat = _meta(-0.0075)
        treat["metrics"]["use_meta_features"] = True
        a = read_artifact(_write(tmp_path, "baseline_seed42", base), source_root=tmp_path)
        b = read_artifact(_write(tmp_path, "treatment_seed42", treat), source_root=tmp_path)
        assert isinstance(a, Draw) and isinstance(b, Draw)
        assert a.replicate_group() != b.replicate_group(), "the arms collided"

    def test_a_skip_is_identified_by_where_what_AND_why(self, tmp_path: Path) -> None:
        """`skip_id` keyed on the RELATIVE path plus content, so the same
        relative path under two roots deduped to one row, and a refusal that
        CHANGED was swallowed — contradicting `skip_id`'s own docstring."""
        s1 = m.Skip(source_path="x/metadata.json", source_root="/a", reason="metadata_missing")
        s2 = m.Skip(source_path="x/metadata.json", source_root="/b", reason="metadata_missing")
        s3 = m.Skip(source_path="x/metadata.json", source_root="/a", reason="metadata_unreadable")
        assert len({s1.skip_id(), s2.skip_id(), s3.skip_id()}) == 3


class TestExplicitNullIsAStatedValue:
    def test_a_written_null_is_not_reported_absent(self, tmp_path: Path) -> None:
        """The trainer writes `"best_iteration": null` when the estimator has no
        early-stopping iteration. That is a stated fact; `is not None` collapsed
        it into "this artifact predates the provenance work"."""
        doc = _meta(0.02, best_iteration=None)
        out = read_artifact(_write(tmp_path, "equities_nullbi", doc), source_root=tmp_path)
        assert isinstance(out, Draw)
        assert out.values["best_iteration"] is None
        assert "best_iteration" not in out.absent_fields
        assert "random_state" in out.absent_fields, "a genuinely absent key must still be named"

    def test_a_partial_boruta_dict_names_its_own_gaps(self, tmp_path: Path) -> None:
        doc = _meta(0.02, boruta={"n_confirmed": 97})
        out = read_artifact(_write(tmp_path, "equities_partialboruta", doc), source_root=tmp_path)
        assert isinstance(out, Draw)
        assert out.values["boruta_n_confirmed"] == 97
        assert "boruta_n_confirmed" not in out.absent_fields
        assert "boruta_n_iterations" in out.absent_fields


class TestTheReadbackNamesTheFeatureCodeRegimes:
    """A field nothing reads is a value passed and not used.

    `metrics.basis` fail-closes on how a metric was SAMPLED; nothing fail-closes
    on what the FEATURES were, so a merge that moves feature values (PR #2115
    populates the SPY block behind beta/coskewness/downside_beta) silently starts
    a second population in the same append-only file. Pooling the two into one sd
    is the NARROWING direction — `reference - k*sd` then RISES and halts a healthy
    book — so the readback states the split rather than leaving it to be noticed.
    """

    def _series_with_two_regimes(self, tmp_path: Path) -> tuple[Path, Path]:
        models = tmp_path / "models"
        models.mkdir()
        _write(models, "equities_old", _meta(0.0144, build_sha="a" * 40))
        _write(
            models,
            "equities_new",
            _meta(0.0256, build_sha="b" * 40, trained_at="2026-09-08T00:00:00+00:00"),
        )
        return models, tmp_path / "series.jsonl"

    def test_it_reports_observations_per_regime(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        models, series = self._series_with_two_regimes(tmp_path)
        assert m.main(["--models-dir", str(models), "--series", str(series)]) == 0
        out = capsys.readouterr().out
        assert "observations by feature-code regime" in out
        assert f"  {'a' * 40}: 1" in out
        assert f"  {'b' * 40}: 1" in out

    def test_it_warns_when_more_than_one_regime_is_pooled(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        models, series = self._series_with_two_regimes(tmp_path)
        m.main(["--models-dir", str(models), "--series", str(series)])
        assert "WARNING: more than one regime is present" in capsys.readouterr().out

    def test_one_regime_alone_does_not_warn(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        models = tmp_path / "models"
        models.mkdir()
        _write(models, "equities_one", _meta(0.0144, build_sha="a" * 40))
        m.main(["--models-dir", str(models), "--series", str(tmp_path / "s.jsonl")])
        assert "WARNING: more than one regime" not in capsys.readouterr().out

    def test_a_legacy_row_reads_back_as_unstamped_not_as_todays_build(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The ~8 rows banked on gmk predate the field and are never rewritten."""
        monkeypatch.setenv("SIBYL_BUILD_SHA", "c" * 40)
        series = tmp_path / "series.jsonl"
        series.write_text(
            json.dumps({"draw_id": "dead", "replicate_group": "beef", "rank_ic": 0.0144}) + "\n",
            encoding="utf-8",
        )
        models = tmp_path / "models"
        models.mkdir()
        _write(models, "equities_new", _meta(0.0256, build_sha="b" * 40))

        m.main(["--models-dir", str(models), "--series", str(series)])

        out = capsys.readouterr().out
        assert f"{m.CODE_REGIME_UNSTAMPED} (row predates {m.CODE_BUILD_FIELD}): 1" in out
        assert "c" * 40 not in out, "the harvester's own build was attributed to a row"
