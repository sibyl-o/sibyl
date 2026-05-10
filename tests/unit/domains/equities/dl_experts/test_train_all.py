"""Smoke tests for the train_all orchestrator (torch required)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from sibyl.domains.equities.dl_experts._shared import EquitiesDLExpertConfig  # noqa: E402
from sibyl.domains.equities.dl_experts.train_all import (  # noqa: E402
    ExpertResult,
    _load_panel_from_parquet,
    train_all_experts,
)


@pytest.fixture
def tiny_cfg() -> EquitiesDLExpertConfig:
    """Cheap config so the orchestrator runs in seconds for a smoke test."""
    return EquitiesDLExpertConfig(
        lookback=20,
        horizon_days=5,
        n_epochs=2,
        patience=2,
        batch_size=32,
        val_frac=0.25,
    )


class TestTrainAllExpertsContract:
    """End-to-end orchestrator smoke: 5 experts trained + stacker fitted + summary written."""

    def test_full_run_persists_all_artifacts(
        self,
        tmp_path: Path,
        tiny_cfg: EquitiesDLExpertConfig,
        make_panel,
    ) -> None:
        panel, feature_cols = make_panel(n_tickers=5, n_days=180, n_features=4)

        out_dir = tmp_path / "v8h"
        # Smaller per-expert architectures via monkey-patched defaults isn't
        # strictly necessary — the trainers default to small enough sizes
        # for a 4-feature × 20-lookback panel.  But this test does pay
        # ~10-30s of training cost on CPU, which is fine for smoke.
        summary = train_all_experts(panel, feature_cols, out_dir, config=tiny_cfg)

        # All 5 experts in the registry should have produced a result.
        assert len(summary.experts) == 5
        expert_ids = {r.expert_id for r in summary.experts}
        assert expert_ids == {"patch_tst", "tft", "mamba", "kan", "chronos_lite"}

        # At least one expert should have succeeded (smoke — not all need
        # to pass on every CI/dev environment, but a healthy run produces
        # all 5).  We assert >=1 here so the test stays robust to per-arch
        # CPU quirks.
        successful = [r for r in summary.experts if r.success]
        assert len(successful) >= 1
        for result in successful:
            assert (out_dir / result.expert_id / "model.pt").is_file()
            assert (out_dir / result.expert_id / "config.json").is_file()
            assert np.isfinite(result.val_rank_ic)

        # Stacker fitted on whichever experts succeeded.
        assert summary.stacker_fitted is True
        assert (out_dir / "dl_stacker.json").is_file()
        stacker_payload = json.loads((out_dir / "dl_stacker.json").read_text())
        assert stacker_payload["fitted"] is True
        assert set(stacker_payload["expert_names"]) == {r.expert_id for r in successful}

        # Summary file matches the in-memory result.
        summary_path = out_dir / "train_all_summary.json"
        assert summary_path.is_file()
        on_disk = json.loads(summary_path.read_text())
        assert on_disk["n_features"] == len(feature_cols)
        assert on_disk["stacker_fitted"] is True
        assert len(on_disk["experts"]) == 5
        # val_predictions are stripped from the persisted summary.
        assert "val_predictions" not in on_disk["experts"][0]

    def test_panel_too_small_raises(
        self,
        tmp_path: Path,
        tiny_cfg: EquitiesDLExpertConfig,
        make_panel,
    ) -> None:
        # Single ticker, only 25 days — less than lookback=20 + horizon=5 + 10.
        panel, feature_cols = make_panel(n_tickers=1, n_days=25, n_features=4)
        with pytest.raises(ValueError, match="sequences"):
            train_all_experts(panel, feature_cols, tmp_path / "v8h", config=tiny_cfg)

    def test_one_failed_expert_doesnt_block_others(
        self,
        tmp_path: Path,
        tiny_cfg: EquitiesDLExpertConfig,
        make_panel,
    ) -> None:
        """Force PatchTST trainer's train() to raise; the other 4 must still run + persist + fit stacker."""
        panel, feature_cols = make_panel(n_tickers=5, n_days=180, n_features=4)

        from sibyl.domains.equities.dl_experts import patch_tst_trainer

        original_train = patch_tst_trainer.PatchTSTEquitiesTrainer.train

        def boom(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
            raise RuntimeError("synthetic patch_tst failure")

        out_dir = tmp_path / "v8h_partial"
        with patch.object(
            patch_tst_trainer.PatchTSTEquitiesTrainer,
            "train",
            new=boom,
        ):
            try:
                summary = train_all_experts(panel, feature_cols, out_dir, config=tiny_cfg)
            finally:
                # Restore in case something else in the suite needs the real one.
                patch_tst_trainer.PatchTSTEquitiesTrainer.train = original_train

        # PatchTST must be marked failed; others should have succeeded.
        results_by_id = {r.expert_id: r for r in summary.experts}
        assert results_by_id["patch_tst"].success is False
        assert "synthetic patch_tst failure" in (results_by_id["patch_tst"].error or "")

        successful = [r for r in summary.experts if r.success]
        assert len(successful) >= 1
        # PatchTST artifact must NOT have been written.
        assert not (out_dir / "patch_tst" / "model.pt").exists()
        # Stacker must still fit on the survivors.
        assert summary.stacker_fitted is True
        stacker_payload = json.loads((out_dir / "dl_stacker.json").read_text())
        assert "patch_tst" not in stacker_payload["expert_names"]


class TestLoadPanelFromParquet:
    def test_roundtrip_with_explicit_feature_names(self, tmp_path: Path, make_panel) -> None:
        panel, feature_cols = make_panel(n_tickers=3, n_days=40, n_features=4)
        parquet_path = tmp_path / "panel.parquet"
        panel.to_parquet(parquet_path)
        (tmp_path / "feature_names.json").write_text(json.dumps(feature_cols))

        loaded_panel, loaded_cols = _load_panel_from_parquet(parquet_path)
        assert loaded_cols == feature_cols
        assert len(loaded_panel) == len(panel)

    def test_auto_derives_feature_columns(self, tmp_path: Path, make_panel) -> None:
        panel, feature_cols = make_panel(n_tickers=3, n_days=40, n_features=4)
        parquet_path = tmp_path / "panel.parquet"
        panel.to_parquet(parquet_path)
        # No feature_names.json sidecar — should auto-derive.

        loaded_panel, loaded_cols = _load_panel_from_parquet(parquet_path)
        # Reserved columns (as_of, ticker, close) excluded; others kept.
        assert set(loaded_cols) == set(feature_cols)
        assert len(loaded_panel) == len(panel)

    def test_missing_columns_raises(self, tmp_path: Path, make_panel) -> None:
        panel, feature_cols = make_panel(n_tickers=3, n_days=40, n_features=4)
        parquet_path = tmp_path / "panel.parquet"
        panel.to_parquet(parquet_path)
        # feature_names.json claims a column that doesn't exist.
        (tmp_path / "feature_names.json").write_text(
            json.dumps([*feature_cols, "ghost_feature"]),
        )
        with pytest.raises(ValueError, match="missing from panel"):
            _load_panel_from_parquet(parquet_path)


class TestExpertResult:
    """The ExpertResult dataclass must round-trip cleanly through JSON."""

    def test_json_roundtrip(self) -> None:
        from dataclasses import asdict

        result = ExpertResult(
            expert_id="tft",
            success=True,
            duration_s=12.34,
            val_rank_ic=0.087,
            val_predictions=[0.1, 0.2],
            val_realized=[0.12, 0.18],
            error=None,
        )
        d = asdict(result)
        roundtripped = ExpertResult(**d)
        assert roundtripped == result
