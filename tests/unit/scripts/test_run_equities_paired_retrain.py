"""VS-10 driver: the arms are the frozen recipe, the manifest is immutable, artifacts bind.

The voided 2026-05-31 shadow was trained by the ablation script off `v8_alpha_preset`
(halflife 365, compute_pbo True) — never a one-variable change from v7's recipe. These
tests pin that the baseline arm IS the gate-bar recipe on every axis, that a dataclass
default drift REFUSES to run, that the manifest cannot be overwritten, that every train
is logged and the first completed attempt binds, that the feasibility gate stops the
trial before any treatment compute, and that nothing registers.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path

import pandas as pd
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
END = "2026-08-28"


def _cfg(arm, seed, tmp_path, **kw):
    return m.build_arm_config(
        arm, seed, out_root=tmp_path, data_end_date=END, data_dir=str(tmp_path / "frozen"), **kw
    )


# --------------------------------------------------------------------------- #
#  the recipe                                                                  #
# --------------------------------------------------------------------------- #


def test_baseline_arm_is_the_weekly_recipe_plus_the_pins(tmp_path: Path) -> None:
    cfg = _cfg("baseline", 42, tmp_path)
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
        # the trial's pins
        data_dir=str(tmp_path / "frozen"),
        data_end_date=END,
        random_state=42,
        lgbm_deterministic=True,
    )
    assert asdict(cfg) == asdict(cli_shaped)


def test_baseline_arm_matches_the_gate_bar_artifact_on_every_recorded_axis(tmp_path) -> None:
    cfg = asdict(_cfg("baseline", 42, tmp_path))
    for key, value in GATE_BAR_ARTIFACT_CONFIG.items():
        assert cfg[key] == value, key
    assert cfg["sample_weight_halflife_days"] == 90 and cfg["compute_pbo"] is False


def test_treatment_differs_from_baseline_in_exactly_the_lever(tmp_path: Path) -> None:
    b, t = asdict(_cfg("baseline", 7, tmp_path)), asdict(_cfg("treatment", 7, tmp_path))
    assert {k for k in b if b[k] != t[k]} == {"output_dir", "use_meta_features"}
    assert t["use_meta_features"] is True and t["meta_feature_top_n"] == 30
    assert t["random_state"] == b["random_state"] == 7


def test_sensitivity_config_turns_early_stopping_off_with_a_fixed_size(tmp_path) -> None:
    cfg = _cfg("treatment", 7, tmp_path, fixed_n_estimators=16)
    assert cfg.use_early_stopping is False and cfg.n_estimators == 16
    assert cfg.output_dir.endswith("treatment_fixed_seed7")
    assert m.recipe_drift(cfg, "treatment", fixed_n_estimators=16) == []


def test_frozen_config_covers_every_dataclass_field() -> None:
    fields = set(EquitiesTrainerConfig.__dataclass_fields__) - set(m.PER_RUN_FIELDS)
    assert fields == set(m.FROZEN_BASELINE_CONFIG)


def test_a_dataclass_default_drift_refuses_to_train(tmp_path: Path, monkeypatch) -> None:
    drifted = dict(m.FROZEN_BASELINE_CONFIG, sample_weight_halflife_days=365)
    monkeypatch.setattr(m, "FROZEN_BASELINE_CONFIG", drifted)
    with pytest.raises(RuntimeError, match="sample_weight_halflife_days: 90 != frozen 365"):
        _cfg("baseline", 42, tmp_path)


def test_default_seeds_are_the_preregistered_ones() -> None:
    from sibyl.domains.equities.paired_lever_trial import PINNED

    assert m.DEFAULT_SEEDS == PINNED.seeds == (42, 7, 101)


def test_derive_data_end_date_is_the_latest_date_with_enough_coverage() -> None:
    cov = Counter({"2026-08-28": 440, "2026-08-29": 300, "2026-08-31": 40})
    assert m.derive_data_end_date(cov, 455, 0.90) == "2026-08-28"
    assert m.derive_data_end_date(cov, 455, 0.99) is None


# --------------------------------------------------------------------------- #
#  the run                                                                     #
# --------------------------------------------------------------------------- #

KEYS = [f"2025-01-{i + 1:02d}" for i in range(28)] + [f"2025-02-{i + 1:02d}" for i in range(22)]
TICKERS = [f"T{i:02d}" for i in range(12)]


def _fake_train(cfg, *, ics_by_arm: dict[str, list[float]]):
    """Write exactly the artifacts a real train would, with honest identity fields."""
    out = Path(cfg.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    arm = "treatment" if cfg.use_meta_features else "baseline"
    ics = ics_by_arm[arm]
    meta_cols = ["a_zscore"] if arm == "treatment" else []
    (out / "metadata.json").write_text(
        json.dumps(
            {
                "metrics": {
                    "rank_ic": sum(ics) / len(ics),
                    "rank_ic_ir": 1.0,
                    "n_periods": len(ics),
                    "basis": "shared_calendar_cross_section",
                    "use_meta_features": cfg.use_meta_features,
                },
                "random_state": cfg.random_state,
                "best_iteration": None if not cfg.use_early_stopping else 3,
                "meta_feature_columns": meta_cols,
                "injected_adopted_features": [],
            }
        )
    )
    (out / "feature_names.json").write_text(json.dumps(["a", "b", *meta_cols]))
    (out / "rank_ic_per_period.json").write_text(
        json.dumps(
            {
                "period_keys": KEYS,
                "ics": ics,
                "n_per_period": [len(TICKERS)] * len(ics),
                "basis": "shared_calendar_cross_section",
            }
        )
    )
    rows = [
        {"ticker": t, "date": pd.Timestamp(k, tz="UTC"), "pred": 0.1, "actual": 0.2}
        for k in KEYS
        for t in TICKERS
    ]
    pd.DataFrame(rows).to_parquet(out / "test_predictions.parquet", index=False)
    return {"metrics": {"rank_ic": sum(ics) / len(ics)}, "seconds": 0.1}


def _snapshot(digest: str = "abc"):
    return lambda d, coverage_frac=0.9: {
        "data_dir": str(d),
        "n_price_files": 3,
        "content_sha256": digest,
        "per_file_sha256": {},
        "max_date_histogram": {END: 3},
        "coverage_frac": coverage_frac,
        "derived_data_end_date": END,
        "coverage_at_end_date": 1.0,
    }


@pytest.fixture()
def wired(tmp_path, monkeypatch):
    calls: list[tuple[str, int, bool]] = []
    ics = {"baseline": [0.05] * 50, "treatment": [0.05] * 50}

    def fake(cfg):
        calls.append(
            (
                "treatment" if cfg.use_meta_features else "baseline",
                cfg.random_state,
                cfg.use_early_stopping,
            )
        )
        return _fake_train(cfg, ics_by_arm=ics)

    monkeypatch.setattr(m, "run_arm", fake)
    monkeypatch.setattr(m, "snapshot_store", _snapshot())
    monkeypatch.setattr(m, "environment_manifest", lambda: {"git_sha": "test", "git_dirty": False})
    frozen = tmp_path / "frozen"
    frozen.mkdir()
    return tmp_path, frozen, calls, ics


def _argv(root, frozen, *extra):
    return ["--out-root", str(root), "--data-dir", str(frozen), *extra]


def test_dry_run_trains_nothing(wired, monkeypatch, capsys) -> None:
    root, frozen, _, _ = wired
    monkeypatch.setattr(m, "run_arm", lambda cfg: pytest.fail("dry-run must not train"))
    assert m.main(_argv(root, frozen, "--dry-run")) == 0
    out = capsys.readouterr().out
    assert "--- baseline seed=42 ---" in out and "--- treatment seed=101 ---" in out
    assert not (root / "manifest.json").exists()


def test_live_store_is_refused_without_the_flag(wired, monkeypatch) -> None:
    root, _, _, _ = wired
    live = m.PROJECT_ROOT / "data" / "equities"
    monkeypatch.setattr(m, "run_arm", lambda cfg: pytest.fail("must not train"))
    assert m.main(["--out-root", str(root), "--data-dir", str(live)]) == 1


def test_full_run_orders_baseline_first_gates_then_scores(wired) -> None:
    root, frozen, calls, _ = wired
    rc = m.main(_argv(root, frozen, "--arms", "treatment,baseline"))  # wrong order on purpose
    assert rc == 0
    assert calls == [
        ("baseline", 42, True), ("baseline", 7, True), ("baseline", 101, True),
        ("treatment", 42, True), ("treatment", 7, True), ("treatment", 101, True),
    ]  # fmt: skip
    manifest = json.loads((root / "manifest.json").read_text())
    assert manifest["data_end_date"] == END and manifest["gate_bar_recipe"] == m.GATE_BAR_RECIPE
    assert manifest["trial_execution_pins"] == {"lgbm_deterministic": True}
    assert manifest["configs"]["treatment"]["42"]["use_meta_features"] is True
    aa = json.loads((root / "aa_report.json").read_text())
    assert aa["feasible"] is True and aa["noise_floor"] == 0.0
    verdict = json.loads((root / "verdict.json").read_text())
    assert verdict["branch"] == "HOLD" and verdict["manifest_id"] == manifest["manifest_id"]
    attempts = [json.loads(line) for line in (root / "attempts.jsonl").read_text().splitlines()]
    assert len(attempts) == 6 and all(a["status"] == "completed" for a in attempts)
    am = json.loads((root / "baseline_seed42" / "arm_manifest.json").read_text())
    assert am["status"] == "completed" and am["manifest_id"] == manifest["manifest_id"]
    assert set(am["artifact_sha256"]) == {
        "metadata.json", "feature_names.json", "rank_ic_per_period.json", "test_predictions.parquet"
    }  # fmt: skip
    # Bound: a second invocation trains nothing and re-scores to the same verdict.
    calls.clear()
    assert m.main(_argv(root, frozen)) == 0 and calls == []


def test_baseline_only_is_incomplete_by_request(wired) -> None:
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen, "--arms", "baseline")) == 3
    assert [c[0] for c in calls] == ["baseline"] * 3
    assert (root / "aa_report.json").exists() and not (root / "verdict.json").exists()


def test_treatment_never_trains_before_the_baseline_exists(wired) -> None:
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen, "--arms", "treatment")) == 3
    assert calls == []


def test_feasibility_gate_stops_the_trial_before_any_treatment_compute(wired, monkeypatch) -> None:
    root, frozen, calls, _ = wired
    levels = {42: 0.0, 7: 0.05, 101: 0.10}  # sd 0.05 → floor 0.041 > 0.01

    def fake(cfg):
        arm = "treatment" if cfg.use_meta_features else "baseline"
        calls.append((arm, cfg.random_state, cfg.use_early_stopping))
        return _fake_train(cfg, ics_by_arm={arm: [levels[cfg.random_state]] * 50})

    monkeypatch.setattr(m, "run_arm", fake)
    rc = m.main(_argv(root, frozen))
    assert rc == 2
    assert [c[0] for c in calls] == ["baseline"] * 3  # no treatment train
    verdict = json.loads((root / "verdict.json").read_text())
    assert verdict["branch"] == "INVALID" and "feasibility gate" in verdict["reasons"][0]
    assert not (root / "treatment_seed42").exists()


def test_manifest_is_immutable_and_a_store_change_is_refused(wired, monkeypatch) -> None:
    root, frozen, _, _ = wired
    assert m.main(_argv(root, frozen)) == 0
    monkeypatch.setattr(m, "snapshot_store", _snapshot(digest="moved"))
    assert m.main(_argv(root, frozen)) == 1
    assert not (root / "manifest_amendments.json").exists()
    assert m.main(_argv(root, frozen, "--amendment", "A-1")) in (0, 3)
    amendments = json.loads((root / "manifest_amendments.json").read_text())
    assert amendments[0]["id"] == "A-1" and "store content hash" in amendments[0]["mismatches"]


def test_supplied_end_date_must_match_the_derived_one(wired) -> None:
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen, "--data-end-date", "2026-08-31")) == 1
    assert calls == []
    assert m.main(_argv(root, frozen, "--data-end-date", END)) == 0


def test_stale_artifacts_are_refused_and_retrained_only_under_amendment(wired) -> None:
    root, frozen, calls, ics = wired
    cfg = _cfg("baseline", 42, root)
    _fake_train(cfg, ics_by_arm=ics)  # artifacts present, no arm_manifest → stale
    assert m.main(_argv(root, frozen)) == 1
    assert calls == []
    assert m.main(_argv(root, frozen, "--amendment", "A-2")) == 0
    attempts = [json.loads(line) for line in (root / "attempts.jsonl").read_text().splitlines()]
    assert attempts[0]["amendment"] == "A-2"


def test_leak_tripwire_is_invalid_and_exits_two(wired) -> None:
    root, frozen, _, ics = wired
    ics["treatment"][:] = [0.15] * 50
    assert m.main(_argv(root, frozen)) == 2
    v = json.loads((root / "verdict.json").read_text())
    assert v["branch"] == "INVALID" and any("leak tripwire" in r for r in v["reasons"])


def test_sensitivity_phase_is_reporting_only(wired) -> None:
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen)) == 0
    calls.clear()
    assert m.main(_argv(root, frozen, "--arms", "sensitivity")) == 0
    assert calls == [
        ("baseline", 42, False), ("baseline", 7, False), ("baseline", 101, False),
        ("treatment", 42, False), ("treatment", 7, False), ("treatment", 101, False),
    ]  # fmt: skip
    report = json.loads((root / "sensitivity_report.json").read_text())
    assert report["reporting_only"] is True
    assert report["n_estimators_fixed_per_seed"] == {"42": 3, "7": 3, "101": 3}
    assert report["would_be_branch_under_primary_rails"] == "HOLD"
    assert json.loads((root / "verdict.json").read_text())["branch"] == "HOLD"  # untouched


def test_training_failure_is_recorded_and_exits_one(wired, monkeypatch) -> None:
    root, frozen, _, _ = wired

    def boom(cfg):
        raise RuntimeError("store unreadable")

    monkeypatch.setattr(m, "run_arm", boom)
    assert m.main(_argv(root, frozen)) == 1
    am = json.loads((root / "baseline_seed42" / "arm_manifest.json").read_text())
    assert am["status"] == "failed" and "RuntimeError: store unreadable" in am["error"]
    attempts = [json.loads(line) for line in (root / "attempts.jsonl").read_text().splitlines()]
    assert attempts[0]["status"] == "failed"


def test_driver_never_auto_registers_or_uses_the_preset() -> None:
    src = _SCRIPT.read_text()
    assert src.count("_auto_register_model") == src.count("Never calls `_auto_register_model`")
    assert "v8_alpha_preset(" not in src
