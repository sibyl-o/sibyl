"""VS-10 producer side: the trainer keeps what the aggregate discards, and seeds are a knob.

The 2026-05-31 shadow could not be paired against anything because no equities
artifact ever persisted its per-period IC series or its test predictions — only the
means. These tests pin that the trainer now writes both sidecars, stamps the seed and
early-stopping iteration into metadata, and that no fit site still hard-codes 42.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pandas as pd
import pytest

from sibyl.domains.equities import trainer as trainer_mod
from sibyl.domains.equities.trainer import (
    SAMPLING_BASIS,
    EquitiesModelTrainer,
    EquitiesTrainerConfig,
    _best_iteration_of,
)

_TRAINER_SRC = Path(trainer_mod.__file__).read_text()


class _StubBooster:
    def save_model(self, path: str) -> None:
        Path(path).write_text("{}")


def _trainer(tmp_path: Path, **overrides) -> EquitiesModelTrainer:
    cfg = EquitiesTrainerConfig(
        output_dir=str(tmp_path / "arm"),
        mode="cross_sectional",
        model_type="lambdarank",
        **overrides,
    )
    return EquitiesModelTrainer(cfg)


def _save(trainer: EquitiesModelTrainer) -> Path:
    trainer._save_artifacts(
        classifier=_StubBooster(),
        feature_names=["a", "b"],
        feature_importance={"a": 0.6, "b": 0.4},
        venn_abers=None,
        beta_cal=None,
        metrics={"rank_ic": 0.05, "n_periods": 3},
        boruta_result=None,
        n_features_original=5,
        training_time=1.0,
    )
    return trainer.output_dir


# --------------------------------------------------------------------------- #
#  random_state is a config knob, and nothing still hard-codes 42              #
# --------------------------------------------------------------------------- #


def test_random_state_defaults_to_the_historical_seed() -> None:
    assert EquitiesTrainerConfig().random_state == 42


def test_no_fit_site_hardcodes_the_seed() -> None:
    """Every `random_state=42` / `"random_state": 42` literal must be gone from the fits."""
    literal = re.compile(r"random_state[\"']?\s*[=:]\s*42\b")
    offenders = [
        f"{i}: {line.strip()}"
        for i, line in enumerate(_TRAINER_SRC.splitlines(), 1)
        if literal.search(line) and not line.strip().startswith("#")
    ]
    assert offenders == [], offenders
    # ... and the three consumers read the knob (Boruta, XGB, LGBMRanker).
    assert _TRAINER_SRC.count("cfg.random_state") >= 3


# --------------------------------------------------------------------------- #
#  sidecars                                                                    #
# --------------------------------------------------------------------------- #


def test_save_artifacts_writes_series_and_predictions_when_stashed(tmp_path: Path) -> None:
    t = _trainer(tmp_path, random_state=7)
    t._rank_ic_series = {
        "period_keys": ["2025-01-01", "2025-01-08", "2025-01-15"],
        "ics": [0.04, 0.05, 0.06],
        "n_per_period": [431, 431, 430],
    }
    t._best_iteration = 13
    t._test_predictions = pd.DataFrame(
        {
            "ticker": ["AAPL", "MSFT"],
            "date": pd.to_datetime(["2025-01-01", "2025-01-01"]),
            "pred": [0.7, 0.2],
            "actual": [0.9, 0.1],
        }
    )
    out = _save(t)

    series = json.loads((out / "rank_ic_per_period.json").read_text())
    assert series["period_keys"] == ["2025-01-01", "2025-01-08", "2025-01-15"]
    assert series["ics"] == [0.04, 0.05, 0.06]
    assert series["n_per_period"] == [431, 431, 430]
    assert series["basis"] == SAMPLING_BASIS
    assert series["best_iteration"] == 13
    assert series["random_state"] == 7

    preds = pd.read_parquet(out / "test_predictions.parquet")
    assert list(preds.columns) == ["ticker", "date", "pred", "actual"]
    assert len(preds) == 2

    meta = json.loads((out / "metadata.json").read_text())
    assert meta["random_state"] == 7
    assert meta["best_iteration"] == 13
    assert meta["metrics"]["basis"] == SAMPLING_BASIS


def test_save_artifacts_writes_no_sidecars_without_a_stash(tmp_path: Path) -> None:
    out = _save(_trainer(tmp_path))
    assert not (out / "rank_ic_per_period.json").exists()
    assert not (out / "test_predictions.parquet").exists()
    meta = json.loads((out / "metadata.json").read_text())
    assert meta["random_state"] == 42
    assert meta["best_iteration"] is None


def test_stash_is_reset_per_instance(tmp_path: Path) -> None:
    t = _trainer(tmp_path)
    assert t._rank_ic_series is None
    assert t._test_predictions is None
    assert t._best_iteration is None


# --------------------------------------------------------------------------- #
#  _best_iteration_of                                                          #
# --------------------------------------------------------------------------- #


class _Lgbm:
    best_iteration_ = 13


class _Xgb:
    best_iteration = 4


class _Neither:
    pass


class _Junk:
    best_iteration_ = "n/a"


@pytest.mark.parametrize(
    ("model", "expected"), [(_Lgbm(), 13), (_Xgb(), 4), (_Neither(), None), (_Junk(), None)]
)
def test_best_iteration_of(model, expected) -> None:
    assert _best_iteration_of(model) == expected


# --------------------------------------------------------------------------- #
#  panel F12 additions: provenance lists, execution knobs, atomic writes        #
# --------------------------------------------------------------------------- #


def test_provenance_lists_and_execution_knobs_land_in_metadata(tmp_path: Path) -> None:
    t = _trainer(tmp_path, lgbm_deterministic=True, use_early_stopping=False)
    t._meta_feature_columns = ["a_zscore", "a_instability"]
    t._injected_adopted_features = ["adopted_x"]
    out = _save(t)
    meta = json.loads((out / "metadata.json").read_text())
    assert meta["meta_feature_columns"] == ["a_zscore", "a_instability"]
    assert meta["injected_adopted_features"] == ["adopted_x"]
    assert meta["lgbm_deterministic"] is True and meta["use_early_stopping"] is False


def test_knob_defaults_keep_the_production_recipe() -> None:
    cfg = EquitiesTrainerConfig()
    assert cfg.use_early_stopping is True and cfg.lgbm_deterministic is False


def test_early_stopping_and_determinism_are_wired_at_the_fit_sites() -> None:
    assert "if cfg.use_early_stopping:" in _TRAINER_SRC
    assert 'lgb_params["deterministic"] = True' in _TRAINER_SRC
    assert 'lgb_params["force_row_wise"] = True' in _TRAINER_SRC
    assert _TRAINER_SRC.count("if cfg.use_early_stopping else None") == 2


def test_sidecars_are_written_atomically(tmp_path: Path) -> None:
    t = _trainer(tmp_path)
    t._rank_ic_series = {"period_keys": ["2025-01-01"], "ics": [0.1], "n_per_period": [20]}
    t._test_predictions = pd.DataFrame(
        {"ticker": ["A"], "date": pd.to_datetime(["2025-01-01"]), "pred": [0.1], "actual": [0.2]}
    )
    out = _save(t)
    assert not list(out.glob("*.tmp"))
    assert (out / "rank_ic_per_period.json").exists() and (
        out / "test_predictions.parquet"
    ).exists()


# --------------------------------------------------------------------------- #
#  WHICH FEATURE CODE COMPUTED THIS ARTIFACT                                   #
# --------------------------------------------------------------------------- #
#  `metrics.basis` attests how the metric was SAMPLED. Nothing attested what the
#  FEATURES were — and PR #2115 moves them (a naive `as_of` carrying a time now
#  resolves to an exact-instant cut, so beta / beta_squared / coskewness /
#  downside_beta gain a populated SPY block). The draw series pools artifacts
#  either side of that into one `sd` unless the artifact says which build it is,
#  and pooling is the NARROWING direction: TODOS VS-20 derives a halt floor as
#  `reference - k*sd`, so narrower RAISES the floor and halts a healthy book.


def test_build_sha_lands_in_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SIBYL_BUILD_SHA", "f" * 40)
    meta = json.loads((_save(_trainer(tmp_path)) / "metadata.json").read_text())
    assert meta["build_sha"] == "f" * 40


def test_an_unavailable_build_is_null_and_never_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`build_sha_pinned` (env only), NOT `build_sha`.

    The display resolver falls back to the deploy stamp file and to
    `git rev-parse HEAD`, both of which describe THE CHECKOUT: a fit started
    before a deploy would stamp the sha that landed during it. Unknown is
    recorded as unknown — the draw-series reader names it in `absent_fields`
    rather than inventing a regime.
    """
    monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
    meta = json.loads((_save(_trainer(tmp_path)) / "metadata.json").read_text())
    assert "build_sha" in meta, "the key must be present so its absence is a stated fact"
    assert meta["build_sha"] is None


def test_a_harvest_of_the_trainers_own_artifact_recovers_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loop that matters: the live append is fail-soft, so the harvester is
    the back-fill — and it never stamps its own build. If the trainer did not
    write the sha into the artifact, a back-filled row would be blind."""
    from sibyl.domains.equities.draw_series import (
        CODE_BUILD_FIELD,
        CODE_BUILD_SOURCE_ARTIFACT,
        CODE_BUILD_SOURCE_FIELD,
        harvest,
    )

    monkeypatch.setenv("SIBYL_BUILD_SHA", "f" * 40)
    models = tmp_path / "models"
    # Named with the harvester's default `equities` prefix — `_trainer` always
    # writes to `arm/`, which the walk correctly declines to consider.
    _save(
        EquitiesModelTrainer(
            EquitiesTrainerConfig(
                output_dir=str(models / "equities_v9_test"),
                mode="cross_sectional",
                model_type="lambdarank",
            )
        )
    )

    series = tmp_path / "series.jsonl"
    monkeypatch.setenv("SIBYL_BUILD_SHA", "e" * 40)  # harvested later, under a DIFFERENT build
    result = harvest(models, series)

    assert result.appended_draws == 1, "the trainer's artifact was not admitted"
    row = json.loads(series.read_text().splitlines()[0])
    assert row[CODE_BUILD_FIELD] == "f" * 40, "the producer's build was lost"
    assert row[CODE_BUILD_SOURCE_FIELD] == CODE_BUILD_SOURCE_ARTIFACT
