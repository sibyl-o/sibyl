"""VS-10 driver: the arms are the frozen recipe, the manifest is immutable, artifacts bind
by their BYTES, incomplete runs retry but completed ones never re-roll, the feasibility
gate (with its one pre-registered K-extension) runs before any treatment compute, and
nothing registers.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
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
        lambda **kw: {"git_sha": "test", "git_dirty": False, "git_diff_sha256": None},
    )
    (tmp_path / "frozen").mkdir()
    # Every phase is gated on a PASSING determinism check bound to this manifest + code.
    assert m.main(_argv(tmp_path, tmp_path / "frozen", "--determinism-check")) == 0
    calls.clear()
    return tmp_path, tmp_path / "frozen", calls, levels


def _argv(root, frozen, *extra):
    return ["--out-root", str(root), "--data-dir", str(frozen), *extra]


def test_dry_run_trains_nothing(wired, monkeypatch, capsys) -> None:
    root, frozen, _, _ = wired
    root = root / "dry"  # a root no earlier invocation touched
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
    ledger = [json.loads(line) for line in (root / "attempts.jsonl").read_text().splitlines()]
    assert ledger[0]["kind"] == "genesis" and ledger[0]["manifest_id"] == manifest["manifest_id"]
    assert ledger[0]["prev_sha256"] is None and ledger[1]["prev_sha256"] is not None
    attempts = [a for a in ledger if a["kind"] == "attempt"]
    assert [a["status"] for a in attempts] == ["started", "completed"] * 6
    assert {a["git_sha"] for a in attempts} == {"test"} and all(
        "git_diff_sha256" in a for a in attempts
    )
    am = json.loads((root / "baseline_seed42" / "arm_manifest.json").read_text())
    assert am["status"] == "completed" and am["slot"] == "baseline_seed42"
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
        lambda **kw: {"git_sha": "other", "git_dirty": True, "git_diff_sha256": "x"},
    )
    assert m.main(_argv(root, frozen)) == 1
    assert not (root / "manifest_amendments.json").exists()
    amend = ("--amendment", "A-1", "--amendment-note", "code moved")
    # A code change also retires the determinism check — it must be re-run under the new code.
    assert m.main(_argv(root, frozen, *amend)) == 1
    assert m.main(_argv(root, frozen, "--determinism-check", *amend)) == 0
    assert m.main(_argv(root, frozen, *amend)) in (0, 3)
    amendments = json.loads((root / "manifest_amendments.json").read_text())
    assert (
        amendments[0]["id"] == "A-1"
        and "code identity (git sha / dirty tree)" in amendments[0]["mismatches"]
    )


def test_supplied_end_date_must_match_the_derived_one(wired) -> None:
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen, "--data-end-date", "2026-08-31")) == 1 and calls == []
    assert m.main(_argv(root, frozen, "--data-end-date", END)) == 0


def _latest(root, slot):
    recs = [json.loads(line) for line in (root / "attempts.jsonl").read_text().splitlines()]
    return [r for r in recs if r.get("kind") == "attempt" and r.get("slot") == slot][-1]


def test_unrecorded_artifacts_are_foreign_and_bound_dirs_need_an_amendment(wired) -> None:
    root, frozen, calls, levels = wired
    cfg = _cfg("baseline", 42, root)
    _fake_train(cfg, level_by_arm_seed=lambda a, s: 0.0)  # artifacts the ledger never recorded
    assert m.main(_argv(root, frozen)) == 1  # FOREIGN: not a free retry
    assert calls == []
    assert m.main(_argv(root, frozen, "--amendment", "A-1", "--amendment-note", "hand-placed")) == 0
    assert list(root.glob("baseline_seed42.superseded.A-1.*"))
    assert _latest(root, "baseline_seed42")["prior_state"] == "foreign"
    calls.clear()
    assert m.main(_argv(root, frozen)) == 0 and calls == []  # bound: nothing retrains
    # An amendment ALONE never touches a bound slot (panel F15: no en-masse re-roll);
    # superseding is by NAME.
    assert m.main(_argv(root, frozen, "--amendment", "A-2", "--amendment-note", "retrain")) == 0
    assert calls == []
    assert (
        m.main(
            _argv(
                root,
                frozen,
                "--amendment",
                "A-2",
                "--amendment-note",
                "retrain seed 42",
                "--supersede",
                "baseline_seed42",
            )
        )
        == 0
    )
    assert [c[:2] for c in calls] == [("baseline", 42)]
    assert _latest(root, "baseline_seed42")["prior_state"] == "bound"
    assert list(root.glob("baseline_seed42.superseded.A-2.*"))


def test_deleting_a_manifest_or_a_directory_is_tampered_not_a_retry(wired) -> None:
    """Panel F14: `rm arm_manifest.json` used to read as 'incomplete' and retrain for free."""
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen)) == 0
    (root / "baseline_seed42" / "arm_manifest.json").unlink()
    calls.clear()
    assert m.main(_argv(root, frozen)) == 1 and calls == []
    (root / "baseline_seed7" / "feature_names.json").write_text(json.dumps(["a", "b", "c"]))
    assert m.main(_argv(root, frozen)) == 1
    shutil.rmtree(root / "treatment_seed101")
    assert m.main(_argv(root, frozen)) == 1
    # Tampered slots are never retrained in place: an amendment archives what is left and
    # the ledger carries prior_state=tampered forever.
    amend = ("--amendment", "A-3", "--amendment-note", "restore three tampered slots")
    assert m.main(_argv(root, frozen, *amend)) == 0
    for slot in ("baseline_seed42", "baseline_seed7", "treatment_seed101"):
        assert _latest(root, slot)["prior_state"] == "tampered"
    assert list(root.glob("baseline_seed42.superseded.A-3.*"))
    assert list(root.glob("baseline_seed7.superseded.A-3.*"))
    assert not list(root.glob("treatment_seed101.superseded.*"))  # nothing was left to archive


def test_a_failed_attempt_is_incomplete_and_its_leftovers_are_archived_before_the_retry(
    wired, monkeypatch
) -> None:
    root, frozen, calls, _ = wired
    real = m.run_arm

    def crash_after_writing(cfg):
        real(cfg)
        raise RuntimeError("killed after the artifacts landed")

    monkeypatch.setattr(m, "run_arm", crash_after_writing)
    assert m.main(_argv(root, frozen)) == 1
    assert _latest(root, "baseline_seed42")["status"] == "failed"
    monkeypatch.setattr(m, "run_arm", real)
    calls.clear()
    assert m.main(_argv(root, frozen)) == 0 and calls[0][:2] == ("baseline", 42)
    assert _latest(root, "baseline_seed42")["prior_state"] == "incomplete"
    assert list(root.glob("baseline_seed42.superseded.incomplete.*"))


def test_a_missing_or_broken_ledger_refuses_and_a_deleted_manifest_is_not_a_fresh_trial(
    wired,
) -> None:
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen)) == 0
    ledger = root / "attempts.jsonl"
    good = ledger.read_text()
    lines = good.splitlines()
    i = next(n for n, ln in enumerate(lines) if '"status": "completed"' in ln)
    lines[i] = lines[i].replace('"completed"', '"complete_"')
    ledger.write_text("\n".join(lines) + "\n")
    assert m.main(_argv(root, frozen)) == 1  # chain broken
    ledger.unlink()
    assert m.main(_argv(root, frozen)) == 1  # no ledger, no judgement
    ledger.write_text(good)
    (root / "manifest.json").unlink()
    assert m.main(_argv(root, frozen)) == 1  # a recreated manifest onto a live ledger
    calls.clear()


def test_the_determinism_check_gates_every_phase(tmp_path, monkeypatch) -> None:
    calls: list = []

    def fake(cfg):
        calls.append(cfg.random_state)
        return _fake_train(cfg, level_by_arm_seed=lambda a, s: 0.0)

    monkeypatch.setattr(m, "run_arm", fake)
    monkeypatch.setattr(m, "snapshot_store", _snapshot())
    monkeypatch.setattr(m, "store_content_hash", lambda d: ("abc", 3))
    monkeypatch.setattr(
        m,
        "environment_manifest",
        lambda **kw: {"git_sha": "test", "git_dirty": False, "git_diff_sha256": None},
    )
    frozen = tmp_path / "frozen"
    frozen.mkdir()
    assert m.main(_argv(tmp_path, frozen)) == 1 and calls == []
    assert m.main(_argv(tmp_path, frozen, "--score-only")) == 1
    assert m.main(_argv(tmp_path, frozen, "--determinism-check")) == 0
    check = json.loads((tmp_path / "determinism_check.json").read_text())
    assert check["identical"] is True and calls == [42, 42, 42, 42]  # both arms, twice each
    assert set(check["config_hashes"]) == {"baseline", "treatment"}
    assert check["store_sha256"] == "abc" and check["ledger_sha256"]
    assert set(check["compared"]) == {
        "test_predictions.parquet",
        "rank_ic_per_period.json",
        "feature_names.json",
    }
    assert m.main(_argv(tmp_path, frozen)) == 0


def test_non_deterministic_training_fails_the_check_and_the_trial_never_launches(
    tmp_path, monkeypatch
) -> None:
    n = {"calls": 0}

    def drifting(cfg):
        n["calls"] += 1
        return _fake_train(cfg, level_by_arm_seed=lambda a, s: 0.001 * n["calls"])

    monkeypatch.setattr(m, "run_arm", drifting)
    monkeypatch.setattr(m, "snapshot_store", _snapshot())
    monkeypatch.setattr(m, "store_content_hash", lambda d: ("abc", 3))
    monkeypatch.setattr(
        m,
        "environment_manifest",
        lambda **kw: {"git_sha": "test", "git_dirty": False, "git_diff_sha256": None},
    )
    frozen = tmp_path / "frozen"
    frozen.mkdir()
    assert m.main(_argv(tmp_path, frozen, "--determinism-check")) == 1
    assert json.loads((tmp_path / "determinism_check.json").read_text())["identical"] is False
    assert m.main(_argv(tmp_path, frozen)) == 1 and n["calls"] == 4


def test_runs_of_one_decision_must_share_a_code_identity(wired, monkeypatch) -> None:
    root, frozen, _, _ = wired
    assert m.main(_argv(root, frozen, "--arms", "baseline")) == 3
    monkeypatch.setattr(
        m,
        "environment_manifest",
        lambda **kw: {"git_sha": "other", "git_dirty": False, "git_diff_sha256": None},
    )
    amend = ("--amendment", "A-1", "--amendment-note", "code moved between phases")
    assert m.main(_argv(root, frozen, "--determinism-check", *amend)) == 0
    # The baseline stays bound (trained under "test"); the treatment trains under "other".
    assert m.main(_argv(root, frozen, "--arms", "treatment", *amend)) == 1
    assert not (root / "verdict.json").exists()


def test_untracked_content_lines_bind_bytes_and_skip_the_trials_own_roots(tmp_path) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.txt").write_text("b")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "artifact").write_text("big")
    rels = ["a.py", "sub/b.txt", "out/artifact", "missing.py", ""]
    lines = m.untracked_content_lines(tmp_path, rels, exclude=[tmp_path / "out"])
    assert [ln.split(":")[0] for ln in lines] == ["a.py", "sub/b.txt"]
    (tmp_path / "a.py").write_text("x = 2\n")  # same name, different bytes → different identity
    assert m.untracked_content_lines(tmp_path, rels, exclude=[tmp_path / "out"]) != lines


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
    assert _latest(root, "baseline_seed42")["status"] == "failed"


def test_a_stale_determinism_license_dies_with_the_store_or_the_ledger(wired, monkeypatch) -> None:
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen)) == 0
    # The store moves: the license was measured against other bytes — refused even
    # under the amendment that records the move, until the check is re-run.
    monkeypatch.setattr(m, "snapshot_store", _snapshot(digest="moved"))
    monkeypatch.setattr(m, "store_content_hash", lambda d: ("moved", 3))
    amend = ("--amendment", "A-1", "--amendment-note", "store regenerated")
    assert m.main(_argv(root, frozen, *amend)) == 1
    assert m.main(_argv(root, frozen, "--determinism-check", *amend)) == 0
    assert m.main(_argv(root, frozen, *amend)) in (0, 3)


def test_cutting_the_ledger_to_genesis_kills_the_determinism_license(wired) -> None:
    root, frozen, calls, _ = wired
    assert m.main(_argv(root, frozen)) == 0
    ledger = root / "attempts.jsonl"
    lines = ledger.read_text().splitlines()
    ledger.write_text(lines[0] + "\n")  # genesis only: chain still verifies
    calls.clear()
    assert m.main(_argv(root, frozen)) == 1 and calls == []  # license gone WITH the tail


def test_an_unavailable_git_identity_is_fatal(wired, monkeypatch) -> None:
    root, frozen, calls, _ = wired
    monkeypatch.setattr(
        m,
        "environment_manifest",
        lambda **kw: {"git_sha": "unavailable: OSError", "git_dirty": None},
    )
    assert m.main(_argv(root, frozen)) == 1 and calls == []


def test_code_identity_includes_the_runtime_hash() -> None:
    env = m.environment_manifest()
    assert isinstance(env.get("runtime_sha256"), str) and len(env["runtime_sha256"]) == 64
    ident = m.code_identity(env)
    assert len(ident) == 4 and ident[3] == env["runtime_sha256"]


def test_archive_names_never_collide_and_amendment_tags_are_slugged(tmp_path) -> None:
    d = tmp_path / "slot"
    for _ in range(3):
        d.mkdir()
        (d / "x").write_text("x")
        m._archive_dir(d, "a b/c")
    archives = sorted(tmp_path.glob("slot.superseded.a_b_c.*"))
    assert len(archives) == 3 and len({a.name for a in archives}) == 3


def test_an_orphan_extension_record_is_archived_under_an_amendment_not_a_dead_end(
    wired,
) -> None:
    root, frozen, _, _ = wired
    (root / "extension.json").write_text(json.dumps({"seeds": [42, 7, 101, 2024, 3]}))
    assert m.main(_argv(root, frozen)) == 1  # without an amendment: refuse
    assert m.main(_argv(root, frozen, "--amendment", "A-1", "--amendment-note", "stale ext")) == 0
    assert list(root.glob("extension.json.superseded.A-1.*"))


def test_driver_never_auto_registers_or_uses_the_preset() -> None:
    src = _SCRIPT.read_text()
    assert src.count("_auto_register_model") == 1  # the docstring's NEVER line only
    assert "v8_alpha_preset(" not in src
