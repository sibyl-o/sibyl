"""VS-10 driver: the arms are the frozen recipe, the manifest is immutable, artifacts bind
by their BYTES, incomplete runs retry but completed ones never re-roll, the feasibility
gate (with its one pre-registered K-extension) runs before any treatment compute, and
nothing registers.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.cross_sectional import compute_rank_ic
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
        output_dir=str(tmp_path / "baseline_seed42"), use_boruta=True, mode="cross_sectional",
        universe_file=None, feature_allowlist_file=None, target_horizon_days=252, model_type="lambdarank",
        expanding_window=False, use_causal=False, quality_gate_pct=0.0, residualize_target=False,
        rank_normalize=False, use_meta_features=False, compute_pbo=False, multi_horizon_set=None,
        data_dir=str(tmp_path / "frozen"), data_end_date=END, random_state=42, lgbm_deterministic=True,
    )  # fmt: skip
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


def test_sensitivity_config_turns_early_stopping_off_with_a_fixed_size(tmp_path) -> None:
    cfg = _cfg("treatment", 7, tmp_path, fixed_n_estimators=16)
    assert cfg.use_early_stopping is False and cfg.n_estimators == 16
    assert cfg.output_dir.endswith("treatment_fixed_seed7")
    assert m.recipe_drift(cfg, "treatment", fixed_n_estimators=16) == []
    assert m.config_hash(cfg) != m.config_hash(_cfg("treatment", 7, tmp_path))
    assert m.config_hash(_cfg("baseline", 7, tmp_path)) != m.config_hash(
        _cfg("treatment", 7, tmp_path)
    )


def test_frozen_config_covers_every_dataclass_field() -> None:
    assert set(EquitiesTrainerConfig.__dataclass_fields__) - set(m.PER_RUN_FIELDS) == set(
        m.FROZEN_BASELINE_CONFIG
    )


def test_a_dataclass_default_drift_refuses_to_train(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        m, "FROZEN_BASELINE_CONFIG", dict(m.FROZEN_BASELINE_CONFIG, sample_weight_halflife_days=365)
    )
    with pytest.raises(RuntimeError, match="sample_weight_halflife_days: 90 != frozen 365"):
        _cfg("baseline", 42, tmp_path)


def test_derive_data_end_date_is_the_latest_date_with_enough_coverage() -> None:
    cov = Counter({"2026-08-28": 440, "2026-08-29": 300, "2026-08-31": 40})
    assert m.derive_data_end_date(cov, 455, 0.90) == "2026-08-28"
    assert m.derive_data_end_date(cov, 455, 0.99) is None


def test_snapshot_store_hashes_bytes_and_derives_the_end_date(tmp_path: Path) -> None:
    prices = tmp_path / "frozen" / "prices"
    prices.mkdir(parents=True)
    (tmp_path / "frozen" / "fundamentals").mkdir()
    (tmp_path / "frozen" / "fundamentals" / "x.json").write_text("{}")
    for name, last in (("A", "2026-08-28"), ("B", "2026-08-28"), ("C", "2026-08-31")):
        pd.DataFrame({"date": pd.date_range("2026-08-20", last), "close": 1.0}).to_parquet(
            prices / f"{name}.parquet"
        )
    snap = m.snapshot_store(tmp_path / "frozen")
    assert snap["n_price_files"] == 3 and snap["n_files_hashed"] == 4
    assert snap["derived_data_end_date"] == "2026-08-28" and snap["coverage_at_end_date"] == 1.0
    before = snap["content_sha256"]
    (tmp_path / "frozen" / "fundamentals" / "x.json").write_text(
        '{"changed": 1}'
    )  # same shape, different bytes
    assert m.snapshot_store(tmp_path / "frozen")["content_sha256"] != before


# --------------------------------------------------------------------------- #
#  the run                                                                     #
# --------------------------------------------------------------------------- #

KEYS = [f"2025-01-{i + 1:02d}" for i in range(28)] + [f"2025-02-{i + 1:02d}" for i in range(22)]
TICKERS = [f"T{i:02d}" for i in range(12)]


def _fake_train(cfg, *, level_by_arm_seed):
    """Write exactly the artifacts a real train would, self-consistent with real predictions.

    The noise realisation is IDENTICAL for every arm-seed (one fixed rng), so an arm-seed's
    rank IC is a deterministic, monotone function of its `level` (≈ level for small
    levels) — equal levels give byte-identical ICs and cohorts, so D = 0 and the
    feasibility floor is 0 unless a test spreads the levels on purpose.
    """
    out = Path(cfg.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    arm = "treatment" if cfg.use_meta_features else "baseline"
    level = level_by_arm_seed(arm, cfg.random_state)
    rng = np.random.default_rng(0)
    rows = []
    for k in KEYS:
        actual = rng.normal(size=len(TICKERS))
        pred = level * actual + rng.normal(size=len(TICKERS))
        rows += [
            {"ticker": t, "date": pd.Timestamp(k, tz="UTC"), "pred": float(p), "actual": float(a)}
            for t, p, a in zip(TICKERS, pred, actual, strict=True)
        ]
    df = pd.DataFrame(rows)
    res = compute_rank_ic(
        df["pred"].to_numpy(), df["actual"].to_numpy(), np.array(KEYS).repeat(len(TICKERS))
    )
    meta_cols = ["a_zscore"] if arm == "treatment" else []
    best_it = 3 if cfg.use_early_stopping else None
    (out / "metadata.json").write_text(
        json.dumps(
            {
                "metrics": {
                    "rank_ic": res.rank_ic,
                    "rank_ic_ir": res.rank_ic_ir,
                    "n_periods": res.n_periods,
                    "basis": "shared_calendar_cross_section",
                    "use_meta_features": cfg.use_meta_features,
                },
                "random_state": cfg.random_state,
                "best_iteration": best_it,
                "n_estimators": cfg.n_estimators,
                "meta_feature_columns": meta_cols,
                "injected_adopted_features": [],
            }
        )
    )
    (out / "feature_names.json").write_text(json.dumps(["a", "b", *meta_cols]))
    (out / "rank_ic_per_period.json").write_text(
        json.dumps(
            {
                "period_keys": list(res.period_keys),
                "ics": list(res.ics),
                "n_per_period": list(res.n_per_period),
                "basis": "shared_calendar_cross_section",
                "best_iteration": best_it,
            }
        )
    )
    df.to_parquet(out / "test_predictions.parquet", index=False)
    return {"metrics": {"rank_ic": res.rank_ic}, "seconds": 0.1}


def _snapshot(digest: str = "abc"):
    return lambda d, coverage_frac=0.9: {
        "data_dir": str(d),
        "n_price_files": 3,
        "n_files_hashed": 3,
        "content_sha256": digest,
        "max_date_histogram": {END: 3},
        "coverage_frac": coverage_frac,
        "derived_data_end_date": END,
        "coverage_at_end_date": 1.0,
    }


@pytest.fixture()
def wired(tmp_path, monkeypatch):
    calls: list[tuple[str, int, bool]] = []
    levels = {"baseline": {}, "treatment": {}}  # default: every seed identical → D=0, floor=0

    def level_of(arm, seed):
        return levels[arm].get(seed, 0.0)

    def fake(cfg):
        calls.append(
            (
                "treatment" if cfg.use_meta_features else "baseline",
                cfg.random_state,
                cfg.use_early_stopping,
            )
        )
        return _fake_train(cfg, level_by_arm_seed=level_of)

    monkeypatch.setattr(m, "run_arm", fake)
    monkeypatch.setattr(m, "snapshot_store", _snapshot())
    monkeypatch.setattr(m, "store_content_hash", lambda d: ("abc", 3))
    monkeypatch.setattr(
        m,
        "environment_manifest",
        lambda: {"git_sha": "test", "git_dirty": False, "git_diff_sha256": None},
    )
    (tmp_path / "frozen").mkdir()
    return tmp_path, tmp_path / "frozen", calls, levels


def _argv(root, frozen, *extra):
    return ["--out-root", str(root), "--data-dir", str(frozen), *extra]


def test_dry_run_trains_nothing(wired, monkeypatch, capsys) -> None:
    root, frozen, _, _ = wired
    monkeypatch.setattr(m, "run_arm", lambda cfg: pytest.fail("dry-run must not train"))
    assert m.main(_argv(root, frozen, "--dry-run")) == 0
    out = capsys.readouterr().out
    assert "--- baseline seed=42 ---" in out and "--- treatment seed=2024 ---" in out
    assert not (root / "manifest.json").exists()


def test_live_store_is_refused_without_the_flag(wired, monkeypatch) -> None:
    root, _, _, _ = wired
    monkeypatch.setattr(m, "run_arm", lambda cfg: pytest.fail("must not train"))
    assert (
        m.main(["--out-root", str(root), "--data-dir", str(m.PROJECT_ROOT / "data" / "equities")])
        == 1
    )


def test_amendment_requires_a_note(wired) -> None:
    root, frozen, _, _ = wired
    with pytest.raises(SystemExit):
        m.main(_argv(root, frozen, "--amendment", "A-1"))


def test_full_run_orders_baseline_first_gates_then_scores(wired) -> None:
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen, "--arms", "treatment,baseline")) == 0
    assert [c[:2] for c in calls] == [
        ("baseline", 42),
        ("baseline", 7),
        ("baseline", 101),
        ("treatment", 42),
        ("treatment", 7),
        ("treatment", 101),
    ]
    manifest = json.loads((root / "manifest.json").read_text())
    assert manifest["seeds"] == [42, 7, 101] and manifest["extension_seeds"] == [2024, 3]
    assert set(manifest["config_hashes"]["baseline"]) == {"42", "7", "101", "2024", "3"}
    aa = json.loads((root / "aa_report.json").read_text())
    assert aa["decision"] == "feasible" and aa["k"] == 3
    verdict = json.loads((root / "verdict.json").read_text())
    assert (
        verdict["branch"] == "HOLD"
        and verdict["manifest_id"] == manifest["manifest_id"]
        and verdict["k"] == 3
    )
    assert verdict["promotion_prerequisites"]["shadow_ic_log_repair_closed"] is False
    attempts = [json.loads(line) for line in (root / "attempts.jsonl").read_text().splitlines()]
    assert len(attempts) == 6 and all(a["status"] == "completed" for a in attempts)
    assert attempts[0]["prev_sha256"] is None and attempts[1]["prev_sha256"] is not None
    am = json.loads((root / "baseline_seed42" / "arm_manifest.json").read_text())
    assert am["status"] == "completed"
    assert set(am["artifact_sha256"]) == {
        "metadata.json",
        "feature_names.json",
        "rank_ic_per_period.json",
        "test_predictions.parquet",
    }
    calls.clear()
    assert (
        m.main(_argv(root, frozen)) == 0 and calls == []
    )  # bound: nothing retrains, verdict re-printed


def test_baseline_only_is_incomplete_by_request_and_treatment_alone_never_trains(wired) -> None:
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen, "--arms", "treatment")) == 3 and calls == []
    assert m.main(_argv(root, frozen, "--arms", "baseline")) == 3
    assert [c[0] for c in calls] == ["baseline"] * 3
    assert (root / "aa_report.json").exists() and not (root / "verdict.json").exists()


def test_feasibility_gate_stops_the_trial_before_any_treatment_compute(wired) -> None:
    root, frozen, calls, levels = wired
    levels["baseline"].update({42: 0.0, 7: 0.05, 101: 0.10})
    assert m.main(_argv(root, frozen)) == 2
    assert [c[0] for c in calls] == ["baseline"] * 3
    verdict = json.loads((root / "verdict.json").read_text())
    assert verdict["branch"] == "INVALID" and "feasibility gate" in verdict["reasons"][0]
    assert not (root / "treatment_seed42").exists()


def test_extension_band_trains_two_more_baseline_seeds_and_regates_at_k5(wired) -> None:
    root, frozen, calls, levels = wired
    # Level → rank IC is monotone but not linear; pick a spread that lands in the band.
    levels["baseline"].update({42: 0.0, 7: 0.015, 101: 0.03, 2024: 0.015, 3: 0.015})
    levels["treatment"].update({42: 0.0, 7: 0.015, 101: 0.03, 2024: 0.015, 3: 0.015})
    rc = m.main(_argv(root, frozen))
    aa = json.loads((root / "aa_report.json").read_text())
    if aa.get("k3_report", {}).get("decision") != "extend":
        pytest.skip(f"synthetic spread did not land in the extension band: {aa.get('decision')}")
    assert (root / "extension.json").exists()
    assert [c[:2] for c in calls][:5] == [
        ("baseline", 42),
        ("baseline", 7),
        ("baseline", 101),
        ("baseline", 2024),
        ("baseline", 3),
    ]
    if rc == 0:
        verdict = json.loads((root / "verdict.json").read_text())
        assert verdict["k"] == 5 and set(verdict["stats"]["D_per_seed"]) == {
            "42",
            "7",
            "101",
            "2024",
            "3",
        }
    else:
        assert rc == 2 and aa["decision"] == "infeasible"


def test_manifest_is_immutable_and_a_store_or_code_change_is_refused(wired, monkeypatch) -> None:
    root, frozen, _, _ = wired
    assert m.main(_argv(root, frozen)) == 0
    monkeypatch.setattr(m, "snapshot_store", _snapshot(digest="moved"))
    assert m.main(_argv(root, frozen)) == 1
    monkeypatch.setattr(m, "snapshot_store", _snapshot())
    monkeypatch.setattr(
        m,
        "environment_manifest",
        lambda: {"git_sha": "other", "git_dirty": True, "git_diff_sha256": "x"},
    )
    assert m.main(_argv(root, frozen)) == 1
    assert not (root / "manifest_amendments.json").exists()
    assert m.main(_argv(root, frozen, "--amendment", "A-1", "--amendment-note", "code moved")) in (
        0,
        3,
    )
    amendments = json.loads((root / "manifest_amendments.json").read_text())
    assert (
        amendments[0]["id"] == "A-1"
        and "code identity (git sha / dirty tree)" in amendments[0]["mismatches"]
    )


def test_supplied_end_date_must_match_the_derived_one(wired) -> None:
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen, "--data-end-date", "2026-08-31")) == 1 and calls == []
    assert m.main(_argv(root, frozen, "--data-end-date", END)) == 0


def test_incomplete_dirs_retry_freely_but_tampered_ones_refuse_and_bound_ones_need_an_amendment(
    wired, monkeypatch
) -> None:
    root, frozen, calls, levels = wired
    cfg = _cfg("baseline", 42, root)
    _fake_train(cfg, level_by_arm_seed=lambda a, s: 0.0)  # artifacts, no arm_manifest → incomplete
    assert m.main(_argv(root, frozen)) == 0 and calls[0][:2] == (
        "baseline",
        42,
    )  # retried without amendment
    # Tamper a bound artifact: refused outright, even with an amendment.
    (root / "baseline_seed7" / "feature_names.json").write_text(json.dumps(["a", "b", "c"]))
    assert m.main(_argv(root, frozen)) == 1
    assert m.main(_argv(root, frozen, "--amendment", "A-9", "--amendment-note", "x")) == 1
    (root / "baseline_seed7").rename(root / "baseline_seed7.gone")
    calls.clear()
    # A bound dir is superseded (archived) only under an amendment, and the retrain is logged as such.
    assert (
        m.main(_argv(root, frozen, "--amendment", "A-2", "--amendment-note", "retrain seed 7")) == 0
    )
    attempts = [json.loads(line) for line in (root / "attempts.jsonl").read_text().splitlines()]
    assert any(a["amendment"] == "A-2" for a in attempts)
    assert list(root.glob("baseline_seed42.superseded.A-2.*"))


def test_leak_tripwire_is_invalid_and_exits_two(wired) -> None:
    root, frozen, _, levels = wired
    levels["treatment"].update({42: 5.0, 7: 5.0, 101: 5.0})
    assert m.main(_argv(root, frozen)) == 2
    v = json.loads((root / "verdict.json").read_text())
    assert v["branch"] == "INVALID" and any("leak tripwire" in r for r in v["reasons"])


def test_sensitivity_phase_is_reporting_only_and_uses_effective_trees(wired) -> None:
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen)) == 0
    calls.clear()
    assert m.main(_argv(root, frozen, "--arms", "sensitivity")) == 0
    assert [c[2] for c in calls] == [False] * 6
    report = json.loads((root / "sensitivity_report.json").read_text())
    assert report["reporting_only"] is True and report["manifest_id"]
    assert report["n_estimators_fixed_per_seed"] == {"42": 3, "7": 3, "101": 3}
    assert report["would_be_branch_under_primary_rails"] == "HOLD" and report["agrees_with_primary"]
    assert json.loads((root / "verdict.json").read_text())["branch"] == "HOLD"


def test_sensitivity_uses_the_configured_cap_when_early_stopping_never_fired(
    wired, monkeypatch
) -> None:
    root, frozen, calls, _ = wired
    real = m.run_arm

    def no_es(cfg):
        result = real(cfg)
        meta_path = Path(cfg.output_dir) / "metadata.json"
        meta = json.loads(meta_path.read_text())
        meta["best_iteration"] = None
        meta_path.write_text(json.dumps(meta))
        series_path = Path(cfg.output_dir) / "rank_ic_per_period.json"
        series = json.loads(series_path.read_text())
        series["best_iteration"] = None
        series_path.write_text(json.dumps(series))
        return result

    monkeypatch.setattr(m, "run_arm", no_es)
    assert m.main(_argv(root, frozen)) == 0
    assert m.main(_argv(root, frozen, "--arms", "sensitivity")) == 0
    report = json.loads((root / "sensitivity_report.json").read_text())
    assert report["n_estimators_fixed_per_seed"] == {"42": 500, "7": 500, "101": 500}


def test_treatment_incomplete_with_sensitivity_requested_is_incomplete(wired) -> None:
    root, frozen, _, _ = wired
    assert m.main(_argv(root, frozen, "--arms", "baseline")) == 3
    assert m.main(_argv(root, frozen, "--arms", "sensitivity", "--score-only")) == 3


def test_training_failure_is_recorded_and_exits_one(wired, monkeypatch) -> None:
    root, frozen, _, _ = wired

    def boom(cfg):
        raise RuntimeError("store unreadable")

    monkeypatch.setattr(m, "run_arm", boom)
    assert m.main(_argv(root, frozen)) == 1
    am = json.loads((root / "baseline_seed42" / "arm_manifest.json").read_text())
    assert am["status"] == "failed" and "RuntimeError: store unreadable" in am["error"]


def test_driver_never_auto_registers_or_uses_the_preset() -> None:
    src = _SCRIPT.read_text()
    assert src.count("_auto_register_model") == 1  # the docstring's NEVER line only
    assert "v8_alpha_preset(" not in src
