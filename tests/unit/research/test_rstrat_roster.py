from pathlib import Path

import pytest

from sibyl.research.rstrat_roster import RosterError, RosterRow, load_roster, roster_row


def _write(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "roster.toml"
    p.write_text(body)
    return p


def test_load_roster_parses_rows(tmp_path):
    p = _write(
        tmp_path,
        '[kalman_trend]\nkind = "strategy"\ntheme = "trend"\ntimeout_s = 900\n'
        'cost_bps = 2.0\nbook = "long_only"\nassumed_daily_turnover = 0.05\n'
        '[null_equal_weight]\nkind = "null"\ntheme = "null"\n',
    )
    roster = load_roster(p)
    assert roster["kalman_trend"].cost_bps == 2.0
    assert roster["kalman_trend"].book == "long_only"
    assert roster["null_equal_weight"].kind == "null"
    assert roster["null_equal_weight"].weights is False


def test_unknown_kind_fails_closed(tmp_path):
    p = _write(tmp_path, '[x]\nkind = "experimental"\n')
    with pytest.raises(RosterError):
        load_roster(p)


def test_unknown_field_fails_closed(tmp_path):
    p = _write(tmp_path, '[x]\nkind = "strategy"\ntimeout = 100\n')  # timeout != timeout_s
    with pytest.raises(RosterError):
        load_roster(p)


def test_missing_file_is_empty(tmp_path):
    assert load_roster(tmp_path / "absent.toml") == {}


def test_default_row_for_unlisted():
    row = roster_row({}, "brand_new_sleeve")
    assert row == RosterRow(name="brand_new_sleeve")
    assert row.kind == "strategy" and row.timeout_s == 900 and row.cost_bps == 5.0
    assert row.assumed_daily_turnover == 0.25 and row.pit_confidence == "high"
    assert row.edge == "" and row.pkg == ""


def test_edge_and_pkg_parse(tmp_path):
    p = _write(
        tmp_path,
        '[kalman_trend]\nkind = "strategy"\nedge = "State-space local-linear-trend following"\n'
        'pkg = "KFAS"\n',
    )
    roster = load_roster(p)
    assert roster["kalman_trend"].edge == "State-space local-linear-trend following"
    assert roster["kalman_trend"].pkg == "KFAS"
