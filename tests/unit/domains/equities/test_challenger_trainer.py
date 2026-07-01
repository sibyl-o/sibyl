"""Unit tests for the cheap challenger trainer config assembly (keystone slice).

Data-free: exercises the PURE config builder + the train wrapper's plumbing
(trainer mocked). The actual training is data-dependent and lives in
integration/operator runs.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.equities.challenger_trainer import (
    build_challenger_trainer_config,
    challenger_feature_allowlist,
    train_challenger_model,
)


def _fake_parent(tmp_path: Path, features: list[str]) -> Path:
    """A minimal parent model dir with feature_names.json."""
    d = tmp_path / "parent"
    d.mkdir()
    (d / "feature_names.json").write_text(json.dumps(features))
    return d


def _parent_12(tmp_path: Path) -> Path:
    return _fake_parent(tmp_path, [f"f{i}" for i in range(12)])


class TestAllowlist:
    def test_unions_parent_and_additions_in_order(self):
        allow = challenger_feature_allowlist(["a", "b", "c"], ["x", "y"])
        assert allow == ["a", "b", "c", "x", "y"]

    def test_dedups_addition_already_in_parent(self):
        # An "addition" that already exists in the parent is a no-op, not a dup.
        allow = challenger_feature_allowlist(["a", "b"], ["b", "z"])
        assert allow == ["a", "b", "z"]

    def test_strips_and_drops_blank_additions(self):
        allow = challenger_feature_allowlist(["a"], ["  spaced  ", "", "   "])
        assert allow == ["a", "spaced"]


class TestBuildConfig:
    def test_writes_allowlist_and_sets_cheap_v7_faithful_knobs(self, tmp_path):
        parent = _parent_12(tmp_path)
        out = tmp_path / "models" / "challenger_x"
        cfg = build_challenger_trainer_config(
            parent_model_dir=parent,
            feature_additions=["new_a", "new_b"],
            output_dir=out,
        )
        # Allowlist file = parent ∪ additions.
        allow_file = out / "feature_allowlist.txt"
        assert cfg.feature_allowlist_file == str(allow_file)
        lines = allow_file.read_text().split()
        assert lines == [f"f{i}" for i in range(12)] + ["new_a", "new_b"]
        # v7-faithful shape.
        assert cfg.model_type == "lambdarank"
        assert cfg.target_horizon_days == 252
        assert cfg.output_dir == str(out)
        # Cheap knobs.
        assert cfg.n_estimators == 60
        assert cfg.use_boruta is False
        assert cfg.compute_pbo is False
        assert cfg.multi_horizon is False
        # v8 levers OFF (CLAUDE.md: they degrade vs v7).
        assert cfg.residualize_target is False
        assert cfg.rank_normalize is False
        assert cfg.use_meta_features is False

    def test_n_estimators_and_overrides_pass_through(self, tmp_path):
        parent = _parent_12(tmp_path)
        cfg = build_challenger_trainer_config(
            parent_model_dir=parent,
            feature_additions=["new_a"],
            output_dir=tmp_path / "out",
            n_estimators=120,
            sample_frequency_days=10,  # arbitrary override
        )
        assert cfg.n_estimators == 120
        assert cfg.sample_frequency_days == 10

    def test_rejects_too_small_allowlist(self, tmp_path):
        # 5 parent + 2 additions = 7 < the trainer's 10-feature floor.
        parent = _fake_parent(tmp_path, ["a", "b", "c", "d", "e"])
        with pytest.raises(ValueError, match="allowlist too small"):
            build_challenger_trainer_config(
                parent_model_dir=parent,
                feature_additions=["x", "y"],
                output_dir=tmp_path / "out",
            )

    def test_missing_parent_feature_names_raises(self, tmp_path):
        (tmp_path / "parent").mkdir()
        with pytest.raises(FileNotFoundError, match="feature_names.json"):
            build_challenger_trainer_config(
                parent_model_dir=tmp_path / "parent",
                feature_additions=["x"],
                output_dir=tmp_path / "out",
            )


class TestTrainWrapper:
    def test_builds_config_and_runs_trainer(self, tmp_path):
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        # E1: additions must be REAL catalog columns (extractor names), not fictions.
        real_additions = list(EquitiesFeatureExtractor().feature_names())[:2]
        parent = _parent_12(tmp_path)
        spec = MagicMock()
        spec.name = "hyp-1-new-factor"
        spec.feature_additions = real_additions
        spec.formula_features = []
        fake_trainer = MagicMock()
        fake_trainer.train.return_value = {"rank_ic": 0.14}
        with patch(
            "sibyl.domains.equities.trainer.EquitiesModelTrainer", return_value=fake_trainer
        ) as TrainerCls:
            metrics = train_challenger_model(
                spec=spec,
                parent_model_dir=parent,
                output_dir=tmp_path / "out",
            )
        assert metrics == {"rank_ic": 0.14}
        # The trainer got the abbreviated config we built.
        cfg = TrainerCls.call_args.kwargs["config"]
        assert cfg.model_type == "lambdarank"
        assert cfg.use_boruta is False
        assert (tmp_path / "out" / "feature_allowlist.txt").exists()

    def test_rejects_challenger_without_additions(self, tmp_path):
        parent = _parent_12(tmp_path)
        spec = MagicMock()
        spec.feature_additions = []
        spec.formula_features = []
        with pytest.raises(ValueError, match="only for challengers with feature_additions"):
            train_challenger_model(spec=spec, parent_model_dir=parent, output_dir=tmp_path / "out")

    def test_rejects_non_computable_addition_before_training(self, tmp_path):
        """E1: a fiction addition is rejected pre-train (the trainer is NEVER reached),
        so a bogus feature can't burn a ~10-min train and score as a degenerate clone."""
        parent = _parent_12(tmp_path)
        spec = MagicMock()
        spec.name = "hyp-bogus"
        spec.feature_additions = ["totally_made_up_feature_xyz"]
        spec.formula_features = []
        with (
            patch("sibyl.domains.equities.trainer.EquitiesModelTrainer") as TrainerCls,
            pytest.raises(ValueError, match="non-computable feature_additions"),
        ):
            train_challenger_model(spec=spec, parent_model_dir=parent, output_dir=tmp_path / "out")
        TrainerCls.assert_not_called()  # failed BEFORE any training
        assert not (tmp_path / "out" / "feature_allowlist.txt").exists()  # no artifacts written
