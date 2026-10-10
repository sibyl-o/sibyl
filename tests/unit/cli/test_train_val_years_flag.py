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
