"""The trainer's live append, and the one property that makes two writers safe.

`scripts/harvest_equities_draws.py` back-fills the draw series by walking disk;
`EquitiesModelTrainer` appends to it at the end of every run. They must agree
exactly on identity, because `draw_id` is what makes a live row and a later
harvest of the same artifact collapse to ONE row instead of two. A drifted hash
splits one observation into two, which biases the dispersion NARROW — and TODOS
VS-20 derives a halt floor as `reference - k*sd`, so narrower means a higher
floor and a healthy book halted. The series is append-only, so that would be
silent and permanent.

The defence is structural rather than asserted: `append_live_row` does not build
a row from the trainer's in-memory metrics, it reads back the `metadata.json`
just written through the SAME parser the harvester uses. These tests pin that.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.domains.equities.draw_series import (
    SOURCE_HARVEST,
    SOURCE_LIVE,
    append_live_row,
    harvest,
    skips_path_for,
)

BASIS = "shared_calendar_cross_section"


def _meta(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "n_features": 108,
        "model_type": "lambdarank",
        "target_horizon_days": 252,
        "trained_at": "2026-09-06T00:00:00+00:00",
        "random_state": 42,
        "best_iteration": 6,
        "metrics": {
            "rank_ic": 0.031,
            "rank_ic_ir": 0.8,
            "n_periods": 50,
            "basis": BASIS,
            "artifact_trained_on_basis": BASIS,
            "artifact_scored_on_basis": BASIS,
        },
    }
    doc["metrics"].update(over.pop("metrics", {}))
    doc.update(over)
    return doc


def _artifact(root: Path, name: str, doc: dict[str, Any]) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    p = d / "metadata.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


class TestTheTwoWritersCannotDisagree:
    def test_a_live_row_and_a_later_harvest_are_ONE_row(self, tmp_path: Path) -> None:
        """The property the whole shared-module refactor exists for."""
        models = tmp_path / "models"
        meta = _artifact(models, "equities_v9_20260906", _meta())
        series = tmp_path / "series.jsonl"

        drawn = append_live_row(meta, series)
        assert drawn, "the trainer wrote no row"
        assert len(series.read_text().splitlines()) == 1

        result = harvest(models, series)
        assert result.appended_draws == 0, "the harvester duplicated a live row"
        assert result.duplicate_draws == 1
        assert len(series.read_text().splitlines()) == 1

    def test_the_live_row_survives_and_keeps_its_provenance(self, tmp_path: Path) -> None:
        """Collapsing must not quietly rewrite which writer got there first."""
        models = tmp_path / "models"
        meta = _artifact(models, "equities_v9_20260906", _meta())
        series = tmp_path / "series.jsonl"
        append_live_row(meta, series)
        harvest(models, series)
        row = json.loads(series.read_text().splitlines()[0])
        assert row["source_kind"] == SOURCE_LIVE
        assert row["source_kind"] != SOURCE_HARVEST

    def test_the_reverse_order_also_collapses(self, tmp_path: Path) -> None:
        """Harvest first, then a live append of the same artifact."""
        models = tmp_path / "models"
        meta = _artifact(models, "equities_v9_20260906", _meta())
        series = tmp_path / "series.jsonl"
        harvest(models, series)
        assert append_live_row(meta, series) is None
        assert len(series.read_text().splitlines()) == 1

    def test_appending_the_same_run_twice_is_a_no_op(self, tmp_path: Path) -> None:
        """A retried or re-run training job must not inflate the count."""
        models = tmp_path / "models"
        meta = _artifact(models, "equities_v9_20260906", _meta())
        series = tmp_path / "series.jsonl"
        assert append_live_row(meta, series)
        assert append_live_row(meta, series) is None
        assert len(series.read_text().splitlines()) == 1


class TestTheLiveWriterInheritsEveryRefusal:
    """Not re-implemented — the same parser, so the gates cannot diverge."""

    @pytest.mark.parametrize(
        ("label", "mutation", "reason"),
        [
            (
                "rescore",
                {"artifact_trained_on_basis": "per_ticker_phase"},
                "trained_on_retired_basis",
            ),
            ("sentinel", {"n_periods": 0}, "no_measurement"),
            ("retired_basis", {"basis": "per_ticker_phase"}, "basis_retired"),
            ("nan_sibling", {"rank_ic_std": float("nan")}, "rank_ic_invalid"),
        ],
    )
    def test_a_refused_artifact_writes_no_draw_but_IS_recorded(
        self, tmp_path: Path, label: str, mutation: dict[str, Any], reason: str
    ) -> None:
        meta = _artifact(tmp_path / "models", f"equities_{label}", _meta(metrics=mutation))
        series = tmp_path / "series.jsonl"
        assert append_live_row(meta, series) is None
        assert not series.exists() or series.read_text() == ""
        skips = [json.loads(x) for x in skips_path_for(series).read_text().splitlines()]
        assert [s["reason"] for s in skips] == [reason]
        # The refusal carries the LIVE provenance: a reader of the skip log needs
        # to know the trainer produced an artifact the series would not accept.
        assert skips[0]["source_kind"] == SOURCE_LIVE


class TestTheWriterCannotBreakTheRunItMeasures:
    def test_a_missing_metadata_file_returns_None(self, tmp_path: Path) -> None:
        assert append_live_row(tmp_path / "nope" / "metadata.json", tmp_path / "s.jsonl") is None

    def test_an_unwritable_series_path_returns_None(self, tmp_path: Path) -> None:
        """Fail-soft is a contract, not an aspiration: a training run that
        cannot append its measurement must still be a successful training run."""
        meta = _artifact(tmp_path / "models", "equities_ok", _meta())
        blocked = tmp_path / "blocked"
        blocked.mkdir()
        blocked.chmod(0o000)
        try:
            assert append_live_row(meta, blocked / "series.jsonl") is None
        finally:
            blocked.chmod(0o755)

    def test_malformed_metadata_returns_None(self, tmp_path: Path) -> None:
        d = tmp_path / "models" / "equities_broken"
        d.mkdir(parents=True)
        (d / "metadata.json").write_text("{ not json ,,,", encoding="utf-8")
        assert append_live_row(d / "metadata.json", tmp_path / "s.jsonl") is None


class TestTheTrainerActuallyCallsIt:
    def test_the_write_site_appends_after_the_metadata_write(self) -> None:
        """A hook that exists and is never called is the defect this closes.

        Pinned against the source rather than by running a full training run:
        the ordering is what matters — `append_live_row` reads the file back, so
        it MUST come after the write, and a future edit that moves the write
        below it would produce a permanent silent gap in the series.
        """
        src = Path(__file__).resolve().parents[4] / "src/sibyl/domains/equities/trainer.py"
        text = src.read_text()
        assert "append_live_row(metadata_path)" in text, "the trainer never appends a row"
        write_at = text.index("json.dump(metadata, f, indent=2, default=str)")
        call_at = text.index("append_live_row(metadata_path)")
        assert write_at < call_at, "the row is appended before the metadata is written"

    def test_the_trainer_basis_constant_matches_the_series_gate(self) -> None:
        """Pinned by test, not by import — the module duplicates the constant to
        avoid dragging LightGBM into a metadata reader."""
        from sibyl.domains.equities.draw_series import CURRENT_BASIS
        from sibyl.domains.equities.trainer import SAMPLING_BASIS

        assert CURRENT_BASIS == SAMPLING_BASIS
