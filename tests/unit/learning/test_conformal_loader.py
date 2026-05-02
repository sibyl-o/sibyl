"""Tests for the cross-domain conformal loader (P2F)."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from sibyl.learning.conformal_prediction import (
    SplitConformalPredictor,
    load_conformal_for_model_dir,
)


def _save_split(path: Path) -> None:
    """Save a real SplitConformalPredictor via its own save() so all
    required JSON fields are present."""
    pred = SplitConformalPredictor(alpha=0.1)
    rng = np.random.default_rng(0)
    point_probs = rng.uniform(0.3, 0.7, size=50)
    outcomes = rng.integers(0, 2, size=50)
    pred.fit(point_probs, outcomes)
    pred.save(path)


class TestLoadConformalForModelDir:
    def test_no_artifact_returns_none(self, tmp_path: Path) -> None:
        result = load_conformal_for_model_dir(tmp_path)
        assert result is None

    def test_nonexistent_dir_returns_none(self, tmp_path: Path) -> None:
        result = load_conformal_for_model_dir(tmp_path / "nope")
        assert result is None

    def test_loads_split_artifact(self, tmp_path: Path) -> None:
        _save_split(tmp_path / "conformal.json")
        result = load_conformal_for_model_dir(tmp_path)
        assert isinstance(result, SplitConformalPredictor)

    def test_corrupt_artifact_returns_none(self, tmp_path: Path) -> None:
        """Bad JSON or missing fields → None, not crash."""
        (tmp_path / "conformal.json").write_text("{not valid json")
        result = load_conformal_for_model_dir(tmp_path)
        assert result is None

    def test_string_path_accepted(self, tmp_path: Path) -> None:
        _save_split(tmp_path / "conformal.json")
        result = load_conformal_for_model_dir(str(tmp_path))
        assert isinstance(result, SplitConformalPredictor)

    def test_priority_order_documented(self) -> None:
        """The candidate order is documented in the loader docstring:
        regime > adaptive > split. We can't easily fixture the other
        two predictor types here (their constructors differ from
        Split's), but the unit-tested behavior is: when only one
        artifact type exists, that's what gets loaded; when none
        exist, None. Priority between artifact types is verified
        manually via the loader source."""
        # No assertion — this is a documentation test; the priority
        # source of truth is the candidates tuple in
        # load_conformal_for_model_dir.
