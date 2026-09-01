"""VS-10 driver: the arms are the recipe, the order is baseline-first, nothing registers.

The voided 2026-05-31 shadow was trained by the ablation script off `v8_alpha_preset`
(halflife 365, compute_pbo True) — never a one-variable change from v7's recipe. These
tests pin that the driver's baseline arm IS the gate-bar recipe on every axis the
gate-bar artifact recorded, that the treatment differs from it in exactly the lever,
and that the treatment cannot run before the A/A null exists on disk.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from sibyl.domains.equities.trainer import EquitiesTrainerConfig

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "run_equities_paired_retrain.py"


def _load():
    spec = importlib.util.spec_from_file_location("run_equities_paired_retrain", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["run_equities_paired_retrain"] = mod
    spec.loader.exec_module(mod)
    return mod


m = _load()

#: What gmk:/home/sibyl/ab_sharedcal/model_out/metadata.json recorded for the ADR-028
#: gate-bar run (rank_ic 0.056252 / IR 1.8822) — every config axis metadata carries.
GATE_BAR_ARTIFACT_CONFIG = {
    "mode": "cross_sectional",
    "target_horizon_days": 252,
    "sample_frequency_days": 5,
    "sector_neutral": True,
    "vol_adjust": True,
    "nan_threshold": 0.5,
    "model_type": "lambdarank",
    "train_years": 2,
    "val_years": 1,
    "test_months": 12,
    "xgb_params": {
        "max_depth": 6,
        "learning_rate": 0.05,
        "subsample": 0.8,
        "colsample_bytree": 0.8,
        "reg_alpha": 0.1,
        "reg_lambda": 1.5,
    },
    "n_estimators": 500,
    "use_boruta": True,
    "regime_weight_alpha": 0.0,
    "residualize_target": False,
    "rank_normalize": False,
    "use_meta_features": False,
    "quality_gate_pct": 0.0,
}


def test_baseline_arm_is_the_weekly_recipe_plus_the_three_pins(tmp_path: Path) -> None:
    cfg = m.build_arm_config("baseline", 42, out_root=tmp_path, data_end_date="2026-08-28")
    # The CLI's no-preset branch (src/sibyl/cli/training.py) sets exactly these four
    # non-default fields for `--ranker lambdarank --horizon 252 --boruta`.
    cli_shaped = EquitiesTrainerConfig(
        output_dir=str(tmp_path / "baseline_seed42"),
        use_boruta=True,
        mode="cross_sectional",
        universe_file=None,
        feature_allowlist_file=None,
        target_horizon_days=252,
        model_type="lambdarank",
        expanding_window=False,
        use_causal=False,
        quality_gate_pct=0.0,
        residualize_target=False,
        rank_normalize=False,
        use_meta_features=False,
        compute_pbo=False,
        multi_horizon_set=None,
        # the three VS-10 pins
        data_dir="data/equities",
        data_end_date="2026-08-28",
        random_state=42,
    )
    assert asdict(cfg) == asdict(cli_shaped)


def test_baseline_arm_matches_the_gate_bar_artifact_on_every_recorded_axis(tmp_path: Path) -> None:
    cfg = asdict(m.build_arm_config("baseline", 42, out_root=tmp_path, data_end_date="2026-08-28"))
    for key, value in GATE_BAR_ARTIFACT_CONFIG.items():
        assert cfg[key] == value, key
    # And the two fields the ablation script silently drifted are at the recipe's values.
    assert cfg["sample_weight_halflife_days"] == 90
    assert cfg["compute_pbo"] is False


def test_treatment_differs_from_baseline_in_exactly_the_lever(tmp_path: Path) -> None:
    b = asdict(m.build_arm_config("baseline", 7, out_root=tmp_path, data_end_date="2026-08-28"))
    t = asdict(m.build_arm_config("treatment", 7, out_root=tmp_path, data_end_date="2026-08-28"))
    diff = {k for k in b if b[k] != t[k]}
    assert diff == {"output_dir", "use_meta_features"}
    assert t["use_meta_features"] is True
    assert t["meta_feature_top_n"] == 30
    assert t["random_state"] == b["random_state"] == 7


def test_seed_pairs_arms_and_unknown_arm_is_rejected(tmp_path: Path) -> None:
    for seed in m.DEFAULT_SEEDS:
        b = m.build_arm_config("baseline", seed, out_root=tmp_path, data_end_date="2026-08-28")
        t = m.build_arm_config("treatment", seed, out_root=tmp_path, data_end_date="2026-08-28")
        assert b.random_state == t.random_state == seed
    with pytest.raises(ValueError, match="arm must be one of"):
        m.build_arm_config("control", 1, out_root=tmp_path, data_end_date="2026-08-28")


def test_default_seeds_are_the_preregistered_ones() -> None:
    from sibyl.domains.equities.paired_lever_trial import PINNED

    assert m.DEFAULT_SEEDS == PINNED.seeds == (42, 7, 101)


def test_dry_run_trains_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(m, "run_arm", lambda cfg: pytest.fail("dry-run must not train"))
    rc = m.main(["--out-root", str(tmp_path), "--data-end-date", "2026-08-28", "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "--- baseline seed=42 ---" in out and "--- treatment seed=101 ---" in out
    assert not (tmp_path / "manifest.json").exists()


def test_treatment_refuses_to_run_before_every_baseline_seed_exists(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(m, "run_arm", lambda cfg: pytest.fail("must not train"))
    rc = m.main(
        ["--out-root", str(tmp_path), "--data-end-date", "2026-08-28", "--arms", "treatment"]
    )
    assert rc == 1


def _fake_train(cfg, *, ics_by_arm: dict[str, list[float]]):
    """Write just enough artifacts for load_arm_run + is_trained."""
    out = Path(cfg.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    arm = "treatment" if cfg.use_meta_features else "baseline"
    ics = ics_by_arm[arm]
    (out / "metadata.json").write_text(
        json.dumps(
            {
                "metrics": {
                    "rank_ic": sum(ics) / len(ics),
                    "rank_ic_ir": 1.0,
                    "n_periods": len(ics),
                    "basis": "shared_calendar_cross_section",
                },
                "best_iteration": 3,
                "random_state": cfg.random_state,
            }
        )
    )
    names = ["a", "b"] + (["a_zscore"] if arm == "treatment" else [])
    (out / "feature_names.json").write_text(json.dumps(names))
    (out / "rank_ic_per_period.json").write_text(
        json.dumps(
            {
                "period_keys": [f"2025-01-{i + 1:02d}" for i in range(len(ics))],
                "ics": ics,
                "n_per_period": [431] * len(ics),
                "basis": "shared_calendar_cross_section",
            }
        )
    )
    return {"metrics": {"rank_ic": sum(ics) / len(ics)}, "seconds": 0.1}


def test_full_run_orders_baseline_first_writes_manifest_and_verdict(
    tmp_path: Path, monkeypatch
) -> None:
    calls: list[tuple[str, int]] = []
    ics = {"baseline": [0.05] * 50, "treatment": [0.05] * 50}

    def fake(cfg):
        calls.append(("treatment" if cfg.use_meta_features else "baseline", cfg.random_state))
        return _fake_train(cfg, ics_by_arm=ics)

    monkeypatch.setattr(m, "run_arm", fake)
    monkeypatch.setattr(m, "snapshot_store", lambda d: {"data_dir": d, "n_price_files": 0})
    monkeypatch.setattr(m, "environment_manifest", lambda: {"git_sha": "test"})

    # Typed in the WRONG order on purpose: baseline must still run first.
    rc = m.main(
        [
            "--out-root",
            str(tmp_path),
            "--data-end-date",
            "2026-08-28",
            "--arms",
            "treatment,baseline",
        ]
    )
    assert rc == 0
    assert calls == [
        ("baseline", 42),
        ("baseline", 7),
        ("baseline", 101),
        ("treatment", 42),
        ("treatment", 7),
        ("treatment", 101),
    ]

    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["gate_bar_recipe"] == m.GATE_BAR_RECIPE
    assert manifest["configs"]["baseline"]["42"]["data_end_date"] == "2026-08-28"
    assert manifest["configs"]["treatment"]["42"]["use_meta_features"] is True
    assert (tmp_path / "aa_report.json").exists()
    verdict = json.loads((tmp_path / "verdict.json").read_text())
    assert verdict["branch"] == "HOLD"
    assert verdict["stats"]["D"] == 0.0

    # Resumable: a second invocation trains nothing and re-scores.
    calls.clear()
    rc = m.main(["--out-root", str(tmp_path), "--data-end-date", "2026-08-28"])
    assert rc == 0 and calls == []


def test_baseline_only_run_writes_the_aa_report_and_no_verdict(tmp_path: Path, monkeypatch) -> None:
    ics = {"baseline": [0.05] * 50, "treatment": [0.05] * 50}
    monkeypatch.setattr(m, "run_arm", lambda cfg: _fake_train(cfg, ics_by_arm=ics))
    monkeypatch.setattr(m, "snapshot_store", lambda d: {"data_dir": d})
    monkeypatch.setattr(m, "environment_manifest", lambda: {})
    rc = m.main(
        ["--out-root", str(tmp_path), "--data-end-date", "2026-08-28", "--arms", "baseline"]
    )
    assert rc == 0
    report = json.loads((tmp_path / "aa_report.json").read_text())
    assert [r["seed"] for r in report["baseline"]] == [42, 7, 101]
    assert set(report["baseline_aa_pairs_mean_delta"]) == {"7-42", "7-101", "42-101"}
    assert report["treatment_present"] == []
    assert not (tmp_path / "verdict.json").exists()


def test_invalid_verdict_exits_two(tmp_path: Path, monkeypatch) -> None:
    # Treatment above the ADR-028 guilty-on-sight ceiling → INVALID → exit 2.
    ics = {"baseline": [0.05] * 50, "treatment": [0.15] * 50}
    monkeypatch.setattr(m, "run_arm", lambda cfg: _fake_train(cfg, ics_by_arm=ics))
    monkeypatch.setattr(m, "snapshot_store", lambda d: {"data_dir": d})
    monkeypatch.setattr(m, "environment_manifest", lambda: {})
    rc = m.main(["--out-root", str(tmp_path), "--data-end-date", "2026-08-28"])
    assert rc == 2
    assert json.loads((tmp_path / "verdict.json").read_text())["branch"] == "INVALID"


def test_training_failure_is_recorded_and_exits_one(tmp_path: Path, monkeypatch) -> None:
    def boom(cfg):
        raise RuntimeError("store unreadable")

    monkeypatch.setattr(m, "run_arm", boom)
    monkeypatch.setattr(m, "snapshot_store", lambda d: {"data_dir": d})
    monkeypatch.setattr(m, "environment_manifest", lambda: {})
    rc = m.main(["--out-root", str(tmp_path), "--data-end-date", "2026-08-28"])
    assert rc == 1
    arm_manifest = json.loads((tmp_path / "baseline_seed42" / "arm_manifest.json").read_text())
    assert "RuntimeError: store unreadable" in arm_manifest["error"]


def test_driver_never_auto_registers() -> None:
    src = _SCRIPT.read_text()
    assert "_auto_register_model" not in src.replace("never calls `_auto_register_model`", "")
    assert "v8_alpha_preset(" not in src
