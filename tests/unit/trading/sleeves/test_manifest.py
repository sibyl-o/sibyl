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
    assert len(active) == 10, [r.name for r in active]
    excluded = [r for r in rows if r.status == "excluded"]
    assert len(excluded) == 7, [r.name for r in excluded]
    assert all(r.reason for r in excluded)


def test_checked_in_manifest_first_wave_names():
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    active = {r.name for r in get_active(rows)}
    assert active == {
        "dispersion",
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
        # Killed 2026-11-28 on their pre-registered kill criterion (drawdown > 20%).
        "gamma_scalp",
        "butterfly",
    }


def test_checked_in_manifest_family_sizes():
    """Drift gate: pins the pre-registered PER-DOMAIN family sizes the PSR
    multiple-testing deflation uses (n_trials). Update DELIBERATELY when the
    wave changes — a silent change here silently re-scales every PSR point."""
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    # 8 OCaml arms + vrp_harvest_paper: 11 until gamma_scalp and butterfly were killed
    # (2026-11-28), which shrank the family every PSR point deflates by.
    assert family_size(rows, domain="options") == 9
    assert family_size(rows, domain="futures") == 1  # futures_tsmom_mop


def test_control_1n_is_not_a_manifest_row_so_family_size_cannot_count_it():
    """W1-D exclusion pin: family_size only reads manifest rows, and control_1n
    must never appear there — the 1/N benchmark is not a hypothesis."""
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    assert "control_1n" not in {r.name for r in rows}
    assert family_size(rows, domain="options") == 9  # unchanged by the control


# --- Task-4 review rider R1: reserved-name guard (control_1n collision) ---


def test_reserved_name_control_1n_raises(tmp_path):
    """A manifest row named control_1n would silently collide with the 1/N
    benchmark's own scoreboard series via upsert — fail closed instead."""
    with pytest.raises(ManifestError, match="control_1n"):
        load_manifest(_write(tmp_path, _VALID_ROW.replace('"dispersion"', '"control_1n"')))


def test_reserved_name_benchmark_putwrite_raises(tmp_path):
    # Same collision argument as control_1n (Task-4 review rider R1): a manifest
    # row named after the benchmark series would let family_size count the
    # yardstick as a hypothesis and collide with its returns stem.
    with pytest.raises(ManifestError, match="benchmark_putwrite"):
        load_manifest(_write(tmp_path, _VALID_ROW.replace('"dispersion"', '"benchmark_putwrite"')))


# --- Phase-5 W1-F: typed kill-criteria fields (optional, fail-closed types) ---

_KILL_FIELDS = "\npsr_floor = 0.2\nkill_min_obs = 60\nmax_drawdown_pct = 20.0\n"


def test_kill_fields_parse_when_present(tmp_path):
    rows = load_manifest(_write(tmp_path, _VALID_ROW + _KILL_FIELDS))
    assert rows[0].psr_floor == 0.2
    assert rows[0].kill_min_obs == 60
    assert rows[0].max_drawdown_pct == 20.0


def test_kill_fields_default_none_when_absent(tmp_path):
    rows = load_manifest(_write(tmp_path, _VALID_ROW))
    assert rows[0].psr_floor is None
    assert rows[0].kill_min_obs is None
    assert rows[0].max_drawdown_pct is None


def test_kill_fields_bad_types_fail_closed(tmp_path):
    with pytest.raises(ManifestError, match="psr_floor"):
        load_manifest(_write(tmp_path, _VALID_ROW + '\npsr_floor = "high"\n'))
    with pytest.raises(ManifestError, match="kill_min_obs"):
        load_manifest(_write(tmp_path, _VALID_ROW + "\nkill_min_obs = true\n"))
    with pytest.raises(ManifestError, match="kill_min_obs"):
        load_manifest(_write(tmp_path, _VALID_ROW + "\nkill_min_obs = 0\n"))
    with pytest.raises(ManifestError, match="max_drawdown_pct"):
        load_manifest(_write(tmp_path, _VALID_ROW + "\nmax_drawdown_pct = 0\n"))


def test_checked_in_manifest_kill_fields_backfilled():
    """Drift gate: the 10 active rows carry typed fields matching THEIR OWN prose.
    The two Python rows' prose has NO drawdown clause — the typed field must not
    invent one."""
    rows = load_manifest(_REPO_ROOT / DEFAULT_MANIFEST_PATH)
    active = get_active(rows)
    assert all(r.psr_floor == 0.2 for r in active)
    assert all(r.kill_min_obs == 60 for r in active)
    ocaml_rows = [r for r in active if r.runner == "ocaml"]
    assert len(ocaml_rows) == 8
    assert all(r.max_drawdown_pct == 20.0 for r in ocaml_rows)
    python_rows = [r for r in active if r.runner == "python"]
    assert {r.name for r in python_rows} == {"vrp_harvest_paper", "futures_tsmom_mop"}
    assert all(r.max_drawdown_pct is None for r in python_rows)
    excluded = [r for r in rows if r.status == "excluded"]
    assert all(
        r.psr_floor is None and r.kill_min_obs is None and r.max_drawdown_pct is None
        for r in excluded
    )
