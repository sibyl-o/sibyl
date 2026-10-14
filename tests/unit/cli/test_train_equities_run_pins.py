"""`sibyl train equities` run pins: --seed, --equities-data-dir, --data-end-date,
--lgbm-deterministic and --no-register (2026-10-14, gate-bar re-measure S3).

The pre-registered re-measure of the equities gate bar trains the weekly recipe at
8 seeds on ONE frozen copy of the data, with deterministic LightGBM, and must not put
research draws into the model registry. The trainer already had every knob
(`random_state`, `data_dir`, `data_end_date`, `lgbm_deterministic`); the CLI reached
none of them, so every CLI run was seed 42 on the live store.

Two contracts, both driven through the real CLI (a fake trainer captures the config):
  * each flag reaches `EquitiesTrainerConfig`, after every preset branch;
  * WITHOUT the flags the config is the one the CLI built before they existed — the
    weekly retrain and the deployed recipe do not move. That pin is green on both
    sides of the change by design; it fails only if a default leaks.
"""

from __future__ import annotations

import dataclasses

import pytest
from typer.testing import CliRunner

# The weekly retrain's exact train flags (scripts/retrain_equities_weekly.sh, #2539).
WEEKLY_FLAGS = [
    "--val-season",
    "2026",
    "--ranker",
    "lambdarank",
    "--horizon",
    "252",
    "--boruta",
    "--val-years",
    "3",
]


class _Stop(Exception):
    pass


def _capture(monkeypatch, argv: list[str]) -> tuple[dict, str]:
    """Run `sibyl <argv>` through the real CLI; return (asdict(config), output)."""
    import sibyl.domains.equities.trainer as tr
    from sibyl.cli import app

    seen: dict = {}

    class _FakeTrainer:
        def __init__(self, config) -> None:
            seen["config"] = dataclasses.asdict(config)
            raise _Stop

    monkeypatch.setattr(tr, "EquitiesModelTrainer", _FakeTrainer)
    result = CliRunner().invoke(app, argv)
    assert isinstance(result.exception, _Stop), result.output
    return seen["config"], result.output


def test_the_weekly_recipe_without_the_new_flags_builds_the_pre_change_config(
    monkeypatch, tmp_path
) -> None:
    """PIN: the deployed recipe. This is the constructor call `_train_equities` made
    before the run pins existed, written out by hand; any leaked default fails it."""
    from sibyl.domains.equities.trainer import EquitiesTrainerConfig

    out = str(tmp_path / "equities_v9_x")
    got, _ = _capture(monkeypatch, ["train", "equities", "--output", out, *WEEKLY_FLAGS])

    expected = EquitiesTrainerConfig(
        output_dir=out,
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
        val_years=3,
    )
    assert got == dataclasses.asdict(expected)
    # And the four run-pin fields are at the trainer's own defaults.
    assert got["random_state"] == 42
    assert got["data_dir"] == "data/equities"
    assert got["data_end_date"] is None
    assert got["lgbm_deterministic"] is False


@pytest.mark.parametrize("preset", ["", "v8", "value"])
def test_without_the_flags_every_preset_keeps_its_own_values(monkeypatch, preset) -> None:
    from sibyl.domains.equities.trainer import EquitiesTrainerConfig

    argv = ["train", "equities", "--horizon", "252"]
    if preset:
        argv += ["--preset", preset]
    got, output = _capture(monkeypatch, argv)
    base = {
        "v8": EquitiesTrainerConfig.v8_alpha_preset,
        "value": EquitiesTrainerConfig.value_preset,
    }.get(preset, EquitiesTrainerConfig)()
    for field in ("random_state", "data_dir", "data_end_date", "lgbm_deterministic"):
        assert got[field] == getattr(base, field), field
    # No new header lines either: a run without the flags prints what it printed.
    for label in ("Seed:", "Data dir:", "Data end:", "LGBM deterministic:", "Registry:"):
        assert label not in output, label


@pytest.mark.parametrize("preset", ["", "v8", "value"])
def test_each_run_pin_reaches_the_trainer_config(monkeypatch, tmp_path, preset) -> None:
    store = tmp_path / "frozen" / "store"
    argv = [
        "train",
        "equities",
        *WEEKLY_FLAGS,
        "--seed",
        "7",
        "--equities-data-dir",
        str(store),
        "--data-end-date",
        "2025-09-30",
        "--lgbm-deterministic",
    ]
    if preset:
        argv += ["--preset", preset]
    got, output = _capture(monkeypatch, argv)
    assert got["random_state"] == 7
    assert got["data_dir"] == str(store)
    assert got["data_end_date"] == "2025-09-30"
    assert got["lgbm_deterministic"] is True
    assert "Seed:" in output and "7" in output
    assert "LGBM deterministic:" in output


def test_the_run_pins_change_only_their_own_fields(monkeypatch, tmp_path) -> None:
    """With the pins, the config is the weekly one plus exactly the pinned fields."""
    out = str(tmp_path / "seed_3")
    base, _ = _capture(monkeypatch, ["train", "equities", "--output", out, *WEEKLY_FLAGS])
    pinned, _ = _capture(
        monkeypatch,
        [
            "train",
            "equities",
            "--output",
            out,
            *WEEKLY_FLAGS,
            "--seed",
            "3",
            "--equities-data-dir",
            "/frozen/store",
            "--data-end-date",
            "2025-09-30",
            "--lgbm-deterministic",
            "--no-register",
        ],
    )
    diff = {k for k in base if base[k] != pinned[k]}
    assert diff == {"random_state", "data_dir", "data_end_date", "lgbm_deterministic"}


@pytest.mark.parametrize("bad", ["2025-02-30", "20250930", "yesterday", "2025-9-30"])
def test_a_malformed_data_end_date_is_refused_before_training(bad) -> None:
    from sibyl.cli import app

    result = CliRunner().invoke(app, ["train", "equities", "--data-end-date", bad])
    assert result.exit_code == 2, result.output
    assert "YYYY-MM-DD" in result.output


def test_a_negative_seed_is_refused() -> None:
    from sibyl.cli import app

    result = CliRunner().invoke(app, ["train", "equities", "--seed", "-1"])
    assert result.exit_code == 2
    assert "not in the range" in result.output


def _run_to_registration(monkeypatch, tmp_path, extra: list[str]) -> list[tuple]:
    import sibyl.cli.training as training
    import sibyl.domains.equities.trainer as tr
    from sibyl.cli import app

    class _FakeTrainer:
        def __init__(self, config) -> None:
            self.config = config

        def train(self, progress_cb=None) -> dict:
            return {"rank_ic": 0.01}

    calls: list[tuple] = []
    monkeypatch.setattr(tr, "EquitiesModelTrainer", _FakeTrainer)
    monkeypatch.setattr(training, "_auto_register_model", lambda *a: calls.append(a))
    out = str(tmp_path / "m")
    result = CliRunner().invoke(app, ["train", "equities", "--output", out, *WEEKLY_FLAGS, *extra])
    assert result.exit_code == 0, result.output
    return calls


def test_registration_is_unchanged_by_default(monkeypatch, tmp_path) -> None:
    calls = _run_to_registration(monkeypatch, tmp_path, [])
    assert calls == [(str(tmp_path / "m"), "equities", {"rank_ic": 0.01})]


def test_no_register_keeps_a_research_draw_out_of_the_registry(monkeypatch, tmp_path) -> None:
    calls = _run_to_registration(monkeypatch, tmp_path, ["--no-register"])
    assert calls == []
