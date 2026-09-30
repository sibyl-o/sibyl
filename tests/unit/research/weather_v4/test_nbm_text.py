"""NBM station text bulletins (NBS, NBH), parsed from REAL bytes (fixtures/nb*_20260715_*.txt).

Semantics, from the product's own documentation (NBM v5.0 station card) and the bytes:
- TXN's max for day D covers 12Z(D)-06Z(D+1) and is reported in the 00Z(D+1) column.
- Only a cycle at or before 12Z(D) carries D's max: the 13Z and 19Z cycles of 2026-07-15
  start their TXN row at D+1's min.
- NBS columns are dated by the FHR row (valid = init + FHR); NBH has no FHR or DT row, and
  its column k is valid at init + (k+1) h.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from sibyl.research.weather_v4 import nbm_text as nt


def _z(y, m, d, h=0, mi=0, s=0):
    return datetime(y, m, d, h, mi, s, tzinfo=UTC)


def _bulletin(fixture_text, name, station):
    return nt.parse_block(nt.station_blocks(fixture_text(name), [station])[station])


def test_a_file_splits_into_one_block_per_station(fixture_text):
    blocks = nt.station_blocks(fixture_text("nbs_20260715_12z.txt"))
    assert set(blocks) == {"KMDW", "KNYC", "KPHX"}
    assert blocks["KMDW"][0].startswith(" KMDW    NBM V5.0 NBS GUIDANCE    7/15/2026  1200 UTC")
    only = nt.station_blocks(fixture_text("nbs_20260715_12z.txt"), ["KPHX"])
    assert set(only) == {"KPHX"}


def test_the_header_gives_station_product_and_cycle(fixture_text):
    b = _bulletin(fixture_text, "nbs_20260715_13z.txt", "KMDW")
    assert (b.station, b.product, b.init) == ("KMDW", "NBS", _z(2026, 7, 15, 13))


def test_nbs_columns_are_dated_by_the_forecast_hour(fixture_text):
    b12 = _bulletin(fixture_text, "nbs_20260715_12z.txt", "KMDW")
    assert b12.valid[0] == _z(2026, 7, 15, 18)  # FHR 06
    assert b12.valid[2] == _z(2026, 7, 16, 0)  # FHR 12: the date rolls at 00Z
    assert len(b12.valid) == 23
    b19 = _bulletin(fixture_text, "nbs_20260715_19z.txt", "KMDW")
    assert b19.valid[0] == _z(2026, 7, 16, 0)  # FHR 05


@pytest.mark.parametrize(
    ("name", "station", "day", "expected"),
    [
        ("nbs_20260715_12z.txt", "KMDW", date(2026, 7, 15), 96),
        ("nbs_20260715_12z.txt", "KNYC", date(2026, 7, 15), 99),
        ("nbs_20260715_12z.txt", "KPHX", date(2026, 7, 15), 108),
        # After 12Z(D) the cycle no longer carries D's max...
        ("nbs_20260715_13z.txt", "KMDW", date(2026, 7, 15), None),
        ("nbs_20260715_19z.txt", "KMDW", date(2026, 7, 15), None),
        # ...but it carries D+1's, and never mistakes D+1's MIN (75 at 12Z) for it.
        ("nbs_20260715_13z.txt", "KMDW", date(2026, 7, 16), 91),
        ("nbs_20260715_19z.txt", "KMDW", date(2026, 7, 16), 91),
        ("nbs_20260715_13z.txt", "KPHX", date(2026, 7, 16), 102),
    ],
)
def test_txn_max_is_read_from_the_following_days_00z_column(
    fixture_text, name, station, day, expected
):
    assert nt.txn_max_for_day(_bulletin(fixture_text, name, station), day) == expected


def test_nbh_column_k_is_valid_at_init_plus_k_plus_one_hours(fixture_text):
    b = _bulletin(fixture_text, "nbh_20260715_13z.txt", "KMDW")
    assert b.product == "NBH"
    assert len(b.valid) == 25
    assert b.valid[0] == _z(2026, 7, 15, 14)
    assert b.valid[-1] == _z(2026, 7, 16, 14)
    assert (b.rows["TMP"][0], b.rows["TMP"][10], b.rows["TMP"][-1]) == (87, 91, 85)
    b14 = _bulletin(fixture_text, "nbh_20260715_14z.txt", "KMDW")
    assert (b14.valid[0], b14.rows["TMP"][0]) == (_z(2026, 7, 15, 15), 90)


def test_a_utc_row_that_disagrees_with_the_derived_hours_is_refused(fixture_text):
    lines = nt.station_blocks(fixture_text("nbh_20260715_13z.txt"), ["KMDW"])["KMDW"]
    broken = [lines[0], lines[1].replace(" 14 15", " 15 14", 1), *lines[2:]]
    with pytest.raises(ValueError, match="UTC row"):
        nt.parse_block(broken)


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        (_z(2026, 7, 15, 14), 87.0),  # a valid hour itself
        (_z(2026, 7, 15, 14, 30), 88.5),  # halfway 87 -> 90
        (_z(2026, 7, 15, 14, 20), 88.0),  # a third of the way
        (_z(2026, 7, 16, 14), 85.0),  # the last valid hour
        (_z(2026, 7, 15, 13, 59, 59), None),  # before the first valid hour
        (_z(2026, 7, 16, 14, 0, 1), None),  # after the last
    ],
)
def test_nbh_tmp_is_interpolated_only_between_two_valid_hours(fixture_text, when, expected):
    b = _bulletin(fixture_text, "nbh_20260715_13z.txt", "KMDW")
    got = nt.nbh_tmp_at(b, when)
    assert got == pytest.approx(expected) if expected is not None else got is None


@pytest.mark.parametrize(
    ("t_c", "cycle"),
    [
        (_z(2026, 7, 15, 15), _z(2026, 7, 15, 13)),
        (_z(2026, 7, 15, 14, 5), _z(2026, 7, 15, 13)),  # init + 65 min exactly: landed
        (_z(2026, 7, 15, 14, 4, 59), _z(2026, 7, 15, 12)),  # one second short
        (_z(2026, 7, 16, 0, 30), _z(2026, 7, 15, 23)),  # across midnight
    ],
)
def test_the_landed_cycle_is_the_latest_with_init_plus_65_minutes_by_t_c(t_c, cycle):
    assert nt.landed_cycle(t_c) == cycle
    assert nt.LANDING_LAG == timedelta(minutes=65)


def test_the_txn_walk_back_finds_the_latest_landed_cycle_that_carries_the_day(fixture_text):
    cycles = {
        _z(2026, 7, 15, 12): _bulletin(fixture_text, "nbs_20260715_12z.txt", "KMDW"),
        _z(2026, 7, 15, 13): _bulletin(fixture_text, "nbs_20260715_13z.txt", "KMDW"),
    }
    asked = []

    def fetch(init):
        asked.append(init)
        return cycles.get(init)

    # CHI's cutoff (15:00Z): the landed cycle is 13Z, which lacks D's max; 12Z carries it.
    got = nt.txn_walk_back(_z(2026, 7, 15, 15), date(2026, 7, 15), fetch)
    assert got == nt.TxnPick(cycle=_z(2026, 7, 15, 12), value=96, depth=1)
    assert asked == [_z(2026, 7, 15, 13), _z(2026, 7, 15, 12)]


def test_the_txn_walk_back_is_bounded_and_skips_missing_cycles():
    asked = []

    def fetch(init):
        asked.append(init)
        return None  # nothing landed on S3 for these cycles

    assert nt.txn_walk_back(_z(2026, 7, 15, 15), date(2026, 7, 15), fetch, max_depth=4) is None
    assert len(asked) == 5  # depths 0..4
