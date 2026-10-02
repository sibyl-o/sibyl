"""The falsifier's features and exclusions (FALSIFIER_PREREG rev 3 §2; corrections on #2445).

Real bytes: KMDW on 2026-07-15 (IEM METARs; NBM NBS 12Z/13Z and NBH 13Z/14Z). Feature A follows
the pre-unseal correction (b′): the latest LANDED NBH cycle whose valid hours bracket the
reading, walking back at most 3 cycles, else `a_unbracketed`.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from sibyl.research.weather_v4 import features as ft
from sibyl.research.weather_v4 import metar
from sibyl.research.weather_v4 import nbm_text as nt

DAY = date(2026, 7, 15)


def _bulletins(fixture_text, product: str) -> dict[datetime, nt.StationBulletin]:
    out = {}
    for hh in {"nbs": (12, 13), "nbh": (13, 14)}[product]:
        text = fixture_text(f"{product}_20260715_{hh}z.txt")
        out[datetime(2026, 7, 15, hh, tzinfo=UTC)] = nt.parse_block(
            nt.station_blocks(text, ["KMDW"])["KMDW"]
        )
    return out


def _readings(fixture_text) -> list[metar.Reading]:
    return metar.parse_iem_csv(fixture_text("iem_metar_MDW_20260715.csv"))


def test_feature_a_walks_back_to_the_latest_landed_cycle_that_brackets(fixture_text) -> None:
    nbh = _bulletins(fixture_text, "nbh")
    t_c = datetime(2026, 7, 15, 16, tzinfo=UTC)  # landed cycle 14Z; its first valid hour is 15Z
    last = metar.last_reading(_readings(fixture_text), t_c)
    assert last.obs == datetime(
        2026, 7, 15, 14, 53, tzinfo=UTC
    )  # the 15:53 report is known only at 16:03
    pick = ft.feature_a(last, t_c, nbh.get)
    assert (pick.cycle, pick.depth) == (datetime(2026, 7, 15, 13, tzinfo=UTC), 1)
    assert pick.nbh_tmp == pytest.approx(87 + 3 * 53 / 60)
    assert pick.value == pytest.approx(last.temp_f - (87 + 3 * 53 / 60))


def test_feature_a_takes_the_landed_cycle_when_it_brackets(fixture_text) -> None:
    nbh = _bulletins(fixture_text, "nbh")
    t_c = datetime(2026, 7, 15, 16, tzinfo=UTC)
    reading = metar.Reading("MDW", datetime(2026, 7, 15, 15, 20, tzinfo=UTC), 30.0, True)
    pick = ft.feature_a(reading, t_c, nbh.get)
    assert (pick.cycle, pick.depth) == (datetime(2026, 7, 15, 14, tzinfo=UTC), 0)


def test_feature_a_is_unbracketed_beyond_three_cycles_back() -> None:
    t_c = datetime(2026, 7, 15, 16, tzinfo=UTC)  # landed 14Z; depth 3 is 11Z, valid from 12Z
    old = metar.Reading("MDW", datetime(2026, 7, 15, 11, 53, tzinfo=UTC), 25.0, True)
    calls: list[datetime] = []
    assert ft.feature_a(old, t_c, lambda c: calls.append(c)) is None
    assert ft.nbh_cycle_for(old, t_c) is None  # the plan fetches nothing for it


def test_the_nbh_cycle_the_plan_fetches_is_the_one_feature_a_uses(fixture_text) -> None:
    nbh = _bulletins(fixture_text, "nbh")
    t_c = datetime(2026, 7, 15, 16, tzinfo=UTC)
    last = metar.last_reading(_readings(fixture_text), t_c)
    assert ft.nbh_cycle_for(last, t_c) == ft.feature_a(last, t_c, nbh.get).cycle


def test_feature_n_is_txn_minus_the_market_median(fixture_text) -> None:
    nbs = _bulletins(fixture_text, "nbs")
    t_c = datetime(2026, 7, 15, 15, tzinfo=UTC)  # landed 13Z, which lacks D's max
    pick = ft.feature_n(t_c, DAY, nbs.get, market_median=93.25)
    assert (pick.cycle, pick.depth, pick.txn) == (datetime(2026, 7, 15, 12, tzinfo=UTC), 1, 96)
    assert pick.value == pytest.approx(96 - 93.25)
    assert pick.age == timedelta(hours=3)


def test_the_nbs_cycles_the_plan_fetches_cover_the_walk_back() -> None:
    t_c = datetime(2026, 7, 15, 17, tzinfo=UTC)  # PDT: landed 15Z, walks back to 12Z
    assert ft.nbs_cycles_for(t_c, DAY) == [
        datetime(2026, 7, 15, h, tzinfo=UTC) for h in (15, 14, 13, 12)
    ]
    early = datetime(2026, 7, 15, 12, tzinfo=UTC)  # landed 10Z, before 12Z(D)
    assert ft.nbs_cycles_for(early, DAY) == [datetime(2026, 7, 15, 10, tzinfo=UTC)]


def test_the_floor_reading_and_its_margin_flag(fixture_text) -> None:
    start = datetime(2026, 7, 15, 6, tzinfo=UTC)  # 00:00 CST
    t_c = datetime(2026, 7, 15, 16, tzinfo=UTC)
    value, tenths = ft.floor_reading(_readings(fixture_text), start, t_c)
    assert value == pytest.approx(metar.floor_max_f(_readings(fixture_text), start, t_c))
    assert tenths is True


def test_a_tie_at_the_max_with_a_whole_degree_reading_takes_the_wider_margin() -> None:
    start = datetime(2026, 7, 15, 6, tzinfo=UTC)
    t_c = datetime(2026, 7, 15, 16, tzinfo=UTC)
    rs = [
        metar.Reading("MDW", datetime(2026, 7, 15, 13, 53, tzinfo=UTC), 27.0, True),
        metar.Reading("MDW", datetime(2026, 7, 15, 14, 20, tzinfo=UTC), 27.0, False),
    ]
    assert ft.floor_reading(rs, start, t_c) == (pytest.approx(80.6), False)


def test_no_reading_within_90_minutes_is_flagged() -> None:
    t_c = datetime(2026, 7, 15, 16, tzinfo=UTC)
    fresh = metar.Reading("MDW", t_c - timedelta(minutes=90), 25.0, True)
    stale = metar.Reading("MDW", t_c - timedelta(minutes=91), 25.0, True)
    assert ft.reading_is_recent(fresh, t_c) is True
    assert ft.reading_is_recent(stale, t_c) is False
    assert ft.reading_is_recent(None, t_c) is False
