"""The forward capture's pure half: the climate-day METAR summary, CLI rows, venue rows, join."""

from __future__ import annotations

from datetime import UTC, date, datetime

from sibyl.research.weather_v4 import forward as fw
from sibyl.research.weather_v4.stations import BY_SERIES

CHI = BY_SERIES["KXHIGHCHI"]  # KMDW, America/Chicago: 2026-07-15 is 06:00Z-06:00Z (LST)
DAY = date(2026, 7, 15)


def _t(d: int, h: int, m: int) -> datetime:
    return datetime(2026, 7, d, h, m, tzinfo=UTC)


def _rows(*rows: tuple[datetime, str]) -> list[fw.Row]:
    return fw.index_rows(("MDW", t, f"KMDW {text}") for t, text in rows)["MDW"]


def test_metar_day_uses_the_lst_window_and_t_group_precision():
    rows = _rows(
        (
            _t(15, 5, 53),
            "150553Z 22/18 RMK AO2 T03500180",
        ),  # previous climate day: hotter, excluded
        (_t(15, 12, 53), "151253Z 32/18 RMK AO2 T03220180"),  # 32.2 C = 89.96 F -> 90
        (_t(15, 20, 53), "152053Z 31/20"),  # no T-group: whole C, 87.8 F
        (_t(16, 6, 10), "160610Z 36/20 RMK AO2 T03600200"),  # next climate day, excluded
    )
    m = fw.metar_day(rows, CHI, DAY)
    assert (m["n"], m["n_tgroup"], m["max_f_round"], m["max_obs"]) == (
        2,
        1,
        90,
        "2026-07-15T12:53Z",
    )
    assert m["max_f"] == 89.96
    assert m["max_gap_min"] == 547  # 20:53Z -> the window's end, 06:00Z


def test_metar_day_window_is_closed_at_start_and_open_at_end():
    start, end = _t(15, 6, 0), _t(16, 6, 0)
    inside = fw.metar_day(_rows((start, "150600Z 30/18 RMK T03000180")), CHI, DAY)
    assert inside["n"] == 1
    outside = fw.metar_day(_rows((end, "160600Z 30/18 RMK T03000180")), CHI, DAY)
    assert outside["n"] == 0 and outside["max_f_round"] is None
    assert outside["max_gap_min"] == 24 * 60


def test_t24_group_is_taken_from_the_report_nearest_the_days_end_within_60_min():
    rows = _rows(
        (_t(16, 4, 59), "160459Z 25/20 RMK AO2 401000050"),  # 61 min before the end: ignored
        (_t(16, 5, 53), "160553Z 25/20 RMK AO2 403220178 T02500200"),  # 7 min before: used
    )
    assert fw.metar_day(rows, CHI, DAY)["t24_max_f_round"] == 90
    far = _rows((_t(16, 4, 59), "160459Z 25/20 RMK AO2 401000050"))
    assert fw.metar_day(far, CHI, DAY)["t24_max_f_round"] is None
    assert fw.t24_max_c("KMDW 160553Z 25/20 RMK AO2 410221178") == -2.2
    assert fw.t24_max_c("KMDW 160553Z 25/20 403220178") is None  # not in the remarks


def test_round_half_up():
    assert [fw.round_half_up(x) for x in (89.5, 89.49, -0.5, 90.0)] == [90, 89, 0, 90]


def test_cli_rows_reads_missing_as_none():
    payload = {
        "results": [
            {"valid": "2026-08-29", "high": 85, "high_time": "511 AM", "product": "P1"},
            {"valid": "2026-08-30", "high": "M", "high_time": "MM", "product": "P2"},
            {"valid": "2026-08-31", "high": True, "product": "P3"},
        ]
    }
    rows = fw.cli_rows(payload)
    assert rows["2026-08-29"] == {"high": 85, "high_time": "511 AM", "product": "P1"}
    assert rows["2026-08-30"]["high"] is None and rows["2026-08-31"]["high"] is None


def test_event_suffix_and_venue_values_filter_by_day():
    assert fw.event_suffix(date(2026, 10, 2)) == "26OCT02"
    tsv = (
        "KXHIGHMIA-26OCT02-B88.5|finalized|no|90\n"
        "KXHIGHMIA-26OCT02-T90|finalized|yes|90\n"
        "KXHIGHNY-26OCT02-B70.5|active||\n"
        "KXHIGHNY-26OCT03-B70.5|finalized|no|71\n"
    )
    assert fw.venue_values(tsv, date(2026, 10, 2)) == {"KXHIGHMIA": ["90"], "KXHIGHNY": []}


def test_span_window_covers_every_zone():
    start, end = fw.span_window([date(2026, 10, 2)])
    assert start == datetime(2026, 10, 2, 5, 0, tzinfo=UTC)  # Eastern LST midnight
    assert end == datetime(2026, 10, 3, 8, 0, tzinfo=UTC)  # Pacific LST midnight


def test_join_day_differences_cli_and_metar():
    rows = fw.index_rows([("MDW", _t(15, 12, 53), "KMDW 151253Z 32/18 RMK T03220180")])
    cli = {"KMDW": {"2026-07-15": {"high": 91, "high_time": "1 PM", "product": "P"}}}
    j = fw.join_day(DAY, cli, rows, {"KXHIGHCHI": ["91"]})
    chi = next(s for s in j["stations"] if s["series"] == "KXHIGHCHI")
    assert (chi["cli_high"], chi["metar_max_f_round"], chi["cli_minus_metar"]) == (91, 90, 1)
    assert chi["venue_values"] == ["91"]
    den = next(s for s in j["stations"] if s["series"] == "KXHIGHDEN")
    assert (
        den["cli_high"] is None and den["cli_minus_metar"] is None and den["venue_values"] is None
    )


def test_cli_pil_is_cli_plus_the_icao_without_k():
    assert fw.cli_pil(BY_SERIES["KXHIGHMIA"]) == "CLIMIA"
    assert fw.cli_pil(BY_SERIES["KXHIGHNY"]) == "CLINYC"
    assert fw.cli_pil(CHI) == "CLIMDW"


def test_afos_morning_takes_next_days_issuances_before_17z_from_both_sides():
    def row(t, pil="CLIMIA", pid=None):
        return {"entered": t, "pil": pil, "product_id": pid or f"{t}-{pil}"}

    payload = {
        "data": [
            row("2026-08-30T08:24:00Z"),
            row("2026-08-30T16:59:00Z"),  # before 17:00Z: still the morning issuance
            row("2026-08-30T17:00:00Z"),  # at 17:00Z: the afternoon preliminary (excluded)
            row("2026-08-29T23:59:00Z"),  # the day itself: excluded
            row("2026-08-31T08:00:00Z"),  # two days later: excluded
        ]
    }
    got = fw.afos_morning(payload, date(2026, 8, 29))
    assert got == {"CLIMIA": ["2026-08-30T08:24:00Z-CLIMIA", "2026-08-30T16:59:00Z-CLIMIA"]}
    assert fw.afos_url(date(2026, 8, 30)).endswith(
        "/api/1/nws/afos/list.json?pil=CLI&date=2026-08-30"
    )
