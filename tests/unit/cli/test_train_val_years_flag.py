"""`sibyl train equities --val-years N` reaches the trainer's config (2026-10-10).

At --horizon 252 the val->test purge is infeasible at val_years 1 and 2 (the 353-day
embargo covers the whole window, #2185), so the weekly retrain, the quarterly
revalidation and challenger training all refuse. This flag lets a challenger be
trained at a purge-feasible window without a code edit. Without the flag nothing
changes.
"""

from __future__ import annotations

import pytest
from typer.testing import CliRunner


class _Stop(Exception):
    pass


@pytest.mark.parametrize("preset", ["", "v8", "value"])
@pytest.mark.parametrize(("argv", "expected"), [(["--val-years", "3"], 3), ([], None)])
def test_val_years_reaches_the_trainer_config(monkeypatch, preset, argv, expected) -> None:
    import sibyl.domains.equities.trainer as tr
    from sibyl.cli import app

    default = tr.EquitiesTrainerConfig().val_years
    seen: dict = {}

    class _FakeTrainer:
        def __init__(self, config) -> None:
            seen["val_years"] = config.val_years
            raise _Stop

    monkeypatch.setattr(tr, "EquitiesModelTrainer", _FakeTrainer)
    args = ["train", "equities", "--horizon", "252", *argv]
    if preset:
        args += ["--preset", preset]
    result = CliRunner().invoke(app, args)

    assert isinstance(result.exception, _Stop), result.output
    preset_default = (
        tr.EquitiesTrainerConfig.v8_alpha_preset().val_years if preset == "v8"
        else tr.EquitiesTrainerConfig.value_preset().val_years if preset == "value"
        else default
    )  # fmt: skip
    assert seen["val_years"] == (expected if expected is not None else preset_default)


def test_val_years_below_one_is_refused() -> None:
    from sibyl.cli import app

    result = CliRunner().invoke(app, ["train", "equities", "--val-years", "0"])
    assert result.exit_code == 2
    # The range check, not "No such option" (which would also exit 2).
    assert "not in the range" in result.output


def test_multi_horizon_siblings_inherit_the_validation_window(monkeypatch, tmp_path) -> None:
    """PR #2531 review (Mistral): siblings were built from a hand-picked field list that
    dropped val_years, so a --val-years 3 run trained 252d siblings at 1 year."""
    import sibyl.domains.equities.trainer as tr

    seen: list[int] = []

    class _Sibling:
        def __init__(self, config) -> None:
            seen.append(config.val_years)

        def train(self):
            return {"rank_ic": 0.0}

    parent = tr.EquitiesTrainerConfig(
        output_dir=str(tmp_path), target_horizon_days=252, val_years=3, multi_horizon_set=(21, 252)
    )
    trainer = object.__new__(tr.EquitiesModelTrainer)
    trainer.config = parent
    monkeypatch.setattr(tr, "EquitiesModelTrainer", _Sibling)
    trainer._train_multi_horizon_siblings(store=None, universe=None, tickers=None)
    assert seen and all(v == 3 for v in seen), seen
