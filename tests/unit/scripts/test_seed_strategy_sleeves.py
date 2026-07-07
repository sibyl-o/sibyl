"""tests/unit/scripts/test_seed_strategy_sleeves.py — pure planner logic."""

import sys
from pathlib import Path

import pytest

from sibyl.trading.sleeves.manifest import ManifestRow

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from seed_strategy_sleeves import SeedAction, plan_seed  # noqa: E402


def _row(name, runner="ocaml", status="active", domain="options", reason=""):
    return ManifestRow(
        name=name,
        runner=runner,
        domain=domain,
        status=status,
        thesis="t",
        benchmark="b",
        cost_model="c",
        min_sample=30,
        kill_criteria="k",
        reason=reason,
    )


def test_plan_seed_active_ocaml_rows_get_units_and_configs():
    rows = [_row("dispersion"), _row("butterfly")]
    actions = plan_seed(rows, config_exists=lambda p: True)
    assert actions == [
        SeedAction(
            "dispersion",
            "options",
            "sibyl-strat@dispersion.service",
            "configs/paper_alpaca_dispersion.toml",
        ),
        SeedAction(
            "butterfly",
            "options",
            "sibyl-strat@butterfly.service",
            "configs/paper_alpaca_butterfly.toml",
        ),
    ]


def test_plan_seed_python_rows_have_no_unit():
    actions = plan_seed(
        [_row("futures_tsmom_mop", runner="python", domain="futures")],
        config_exists=lambda p: True,
    )
    assert actions == [SeedAction("futures_tsmom_mop", "futures", None, None)]


def test_plan_seed_excluded_rows_are_not_planned():
    actions = plan_seed(
        [_row("ratio_spread", status="excluded", reason="ledger under-books 2x leg")],
        config_exists=lambda p: True,
    )
    assert actions == []


def test_plan_seed_missing_config_refuses_loudly():
    with pytest.raises(SystemExit, match="dispersion"):
        plan_seed([_row("dispersion")], config_exists=lambda p: False)
