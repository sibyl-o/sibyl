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
