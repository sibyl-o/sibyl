"""tests/unit/trading/sleeves/test_manifest.py"""

from pathlib import Path

import pytest

from sibyl.trading.sleeves.manifest import (
    DEFAULT_MANIFEST_PATH,
    ManifestError,
    ManifestRow,
    family_size,
    get_active,
    load_manifest,
)

_VALID_ROW = """
[[strategy]]
name = "dispersion"
runner = "ocaml"
domain = "options"
status = "active"
thesis = "index vol trades rich vs constituent vol"
benchmark = "zero-return (PSR vs 0)"
cost_model = "limit-price booking, $0 Alpaca options commissions"
min_sample = 30
kill_criteria = "PSR < 0.2 after 60 obs"
"""


def _write(tmp_path, text):
    p = tmp_path / "m.toml"
    p.write_text(text)
    return p


def test_load_valid_row(tmp_path):
    rows = load_manifest(_write(tmp_path, _VALID_ROW))
    assert rows == [
        ManifestRow(
            name="dispersion",
            runner="ocaml",
            domain="options",
            status="active",
            thesis="index vol trades rich vs constituent vol",
            benchmark="zero-return (PSR vs 0)",
            cost_model="limit-price booking, $0 Alpaca options commissions",
            min_sample=30,
            kill_criteria="PSR < 0.2 after 60 obs",
            reason="",
        )
    ]


def test_missing_field_raises(tmp_path):
    broken = _VALID_ROW.replace('kill_criteria = "PSR < 0.2 after 60 obs"\n', "")
    with pytest.raises(ManifestError, match="kill_criteria"):
        load_manifest(_write(tmp_path, broken))


def test_unknown_status_raises(tmp_path):
    with pytest.raises(ManifestError, match="status"):
        load_manifest(_write(tmp_path, _VALID_ROW.replace('"active"', '"shadow"')))


def test_unknown_runner_raises(tmp_path):
    with pytest.raises(ManifestError, match="runner"):
        load_manifest(_write(tmp_path, _VALID_ROW.replace('"ocaml"', '"rust"')))


def test_excluded_without_reason_raises(tmp_path):
    with pytest.raises(ManifestError, match="reason"):
        load_manifest(_write(tmp_path, _VALID_ROW.replace('"active"', '"excluded"')))


def test_duplicate_name_raises(tmp_path):
    with pytest.raises(ManifestError, match="duplicate"):
        load_manifest(_write(tmp_path, _VALID_ROW + _VALID_ROW))


def test_min_sample_must_be_int_ge_2(tmp_path):
    with pytest.raises(ManifestError, match="min_sample"):
        load_manifest(_write(tmp_path, _VALID_ROW.replace("min_sample = 30", "min_sample = 1")))


def test_get_active_filters():
    rows = [
        ManifestRow("a", "ocaml", "options", "active", "t", "b", "c", 30, "k"),
        ManifestRow("b", "python", "futures", "active", "t", "b", "c", 30, "k"),
        ManifestRow("c", "ocaml", "options", "excluded", "t", "b", "c", 30, "k", reason="r"),
    ]
    assert [r.name for r in get_active(rows)] == ["a", "b"]
    assert [r.name for r in get_active(rows, runner="ocaml")] == ["a"]
    assert [r.name for r in get_active(rows, domain="futures")] == ["b"]


def test_family_size_is_domain_scoped_and_floored():
    rows = [
        ManifestRow("a", "ocaml", "options", "active", "t", "b", "c", 30, "k"),
        ManifestRow("b", "python", "options", "active", "t", "b", "c", 30, "k"),
        ManifestRow("c", "python", "futures", "active", "t", "b", "c", 30, "k"),
        ManifestRow("d", "ocaml", "options", "excluded", "t", "b", "c", 30, "k", reason="r"),
    ]
    assert family_size(rows, domain="options") == 2  # runner-agnostic, excluded dropped
    assert family_size(rows, domain="futures") == 1
    assert family_size(rows, domain="commodity") == 1  # empty domain floors at 1


def test_valid_domains_match_scoreboard():
    from sibyl.monitoring.scoreboard import STRATEGY_DOMAINS
    from sibyl.trading.sleeves.manifest import VALID_DOMAINS

    assert VALID_DOMAINS == frozenset(STRATEGY_DOMAINS)


# --- CI drift gate over the CHECKED-IN manifest (the pre-registration record) ---

_REPO_ROOT = Path(__file__).resolve().parents[4]


def test_checked_in_manifest_loads():
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    active = get_active(rows)
    assert len(active) == 12, [r.name for r in active]
    excluded = [r for r in rows if r.status == "excluded"]
    assert len(excluded) == 5, [r.name for r in excluded]
    assert all(r.reason for r in excluded)


def test_checked_in_manifest_first_wave_names():
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    active = {r.name for r in get_active(rows)}
    assert active == {
        "dispersion",
        "gamma_scalp",
        "butterfly",
        "collar",
        "protective_put",
        "iron_condor",
        "earnings_straddle",
        "calendar_spread",
        "vol_arb",
        "vrp_harvest",  # the OCaml Vrp_strategy self-name (Strategy_intf.name)
        "vrp_harvest_paper",  # Python scripts/paper_vrp.py measurement tap
        "futures_tsmom_mop",  # Python multi-horizon TSMOM challenger
    }
    excluded = {r.name for r in rows if r.status == "excluded"}
    assert excluded == {
        "copy_trader",
        "edge_harvester",
        "market_maker",
        "options_composite",
        "ratio_spread",
    }


def test_checked_in_manifest_family_sizes():
    """Drift gate: pins the pre-registered PER-DOMAIN family sizes the PSR
    multiple-testing deflation uses (n_trials). Update DELIBERATELY when the
    wave changes — a silent change here silently re-scales every PSR point."""
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    assert family_size(rows, domain="options") == 11  # 10 OCaml arms + vrp_harvest_paper
    assert family_size(rows, domain="futures") == 1  # futures_tsmom_mop


def test_control_1n_is_not_a_manifest_row_so_family_size_cannot_count_it():
    """W1-D exclusion pin: family_size only reads manifest rows, and control_1n
    must never appear there — the 1/N benchmark is not a hypothesis."""
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    assert "control_1n" not in {r.name for r in rows}
    assert family_size(rows, domain="options") == 11  # unchanged by the control
