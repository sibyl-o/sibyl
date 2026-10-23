"""wx_quotes rows from the v4 replay: the venue clock (ADR-031: the venue rules snapshot
wins over stations.py), the column contract, the row rules, and the ledger comparison."""

from __future__ import annotations

import gzip
import re
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from sibyl.domains.weather import venue_stations as vs
from sibyl.research import hunt_weather
from sibyl.research.weather_v4 import hunt_quotes as hq
from sibyl.research.weather_v4.stations import STATIONS

REPO = Path(__file__).resolve().parents[4]
CLOCKS = hq.load_clocks()


def ns(text: str) -> int:
    return hq.iso_to_ns(text)


# ── the clock ─────────────────────────────────────────────────────────────────────────


def test_every_recorded_series_has_a_venue_clock() -> None:
    assert {s.series for s in STATIONS} <= set(CLOCKS)


def test_stations_py_and_the_venue_snapshot_agree_on_all_20_series() -> None:
    # tau 2026-10-23: where they disagree the VENUE wins and each disagreement is pinned.
    # Measured on this snapshot: none (station and zone agree for 20 of 20 series).
    assert hq.disagreements(STATIONS, CLOCKS) == []


def test_disagreements_reports_a_station_or_zone_that_differs() -> None:
    from sibyl.research.weather_v4.stations import Station

    wrong = [Station("KXHIGHCHI", "KORD", "America/Chicago"),
             Station("KXHIGHDEN", "KDEN", "America/Phoenix"),
             Station("KXHIGHZZZ", "KZZZ", "UTC")]  # fmt: skip
    assert hq.disagreements(wrong, CLOCKS) == [
        ("KXHIGHCHI", "icao", "KORD", "KMDW"),
        ("KXHIGHDEN", "tz", "America/Phoenix", "America/Denver"),
        ("KXHIGHZZZ", "series", "KXHIGHZZZ", None),
    ]


def test_the_clock_matches_the_venue_station_table_row_for_row() -> None:
    # venue_stations.py is R1's table derived from the same snapshot (frozen: read here in a
    # TEST only). Our snapshot read must give the same station and zone for every series.
    for series, clk in CLOCKS.items():
        row = vs.VENUE_STATIONS[series]
        assert (clk.cli_code, clk.icao, clk.tz) == (row.cli_code, row.icao, row.tz), series


def test_the_close_is_the_local_standard_day_end_the_ledger_export_uses() -> None:
    # wx_export_quotes.sql hardcodes the 5 series' standard offsets in its `off` CTE; the
    # venue clock must give the same close for each, in summer (DST) and in winter.
    sql = (REPO / "scripts" / "hunt" / "sql" / "wx_export_quotes.sql").read_text()
    off = dict(re.findall(r"\('(KXHIGH[A-Z]+)',(\d+)\)", sql))
    assert len(off) == 5
    for series, hours in off.items():
        for day in (date(2026, 7, 15), date(2026, 10, 16), date(2026, 12, 15)):
            end = CLOCKS[series].day_end(day)
            assert end == datetime(day.year, day.month, day.day + 1, int(hours), tzinfo=UTC)


def test_phoenix_has_no_dst_and_its_close_is_utc_minus_7() -> None:
    assert CLOCKS["KXHIGHTPHX"].day_end(date(2026, 10, 16)) == datetime(2026, 10, 17, 7, tzinfo=UTC)


# ── rows ──────────────────────────────────────────────────────────────────────────────


def _top(ticker: str, at: str, bid: int | None, ask: int | None) -> hq.GridTop:
    return hq.GridTop(ticker, ns(at), bid, ask)


def _rows(tops: list[hq.GridTop], **kw: object) -> hq.QuoteBuild:
    args: dict = {"clocks": CLOCKS, "train_start": "2026-10-07", "train_end": "2026-10-21",
                  "as_of": "2026-10-22T20:50:00Z", "cadence_s": 3600}  # fmt: skip
    args.update(kw)
    return hq.quote_rows(tops, **args)


def test_rows_have_exactly_the_ledger_export_columns() -> None:
    b = _rows([_top("KXHIGHTPHX-26OCT16-B90.5", "2026-10-16T12:00:00Z", 320_000, 350_000)])
    assert len(b.rows) == 1
    row = b.rows[0]
    assert tuple(row) == hunt_weather.SOURCE_QUOTE_COLUMNS
    assert row == {
        "prediction_id": "v4:KXHIGHTPHX-26OCT16-B90.5@2026-10-16T12:00:00.000000Z",
        "ticker": "KXHIGHTPHX-26OCT16-B90.5", "event_ticker": "KXHIGHTPHX-26OCT16",
        "series": "KXHIGHTPHX", "target_date": "2026-10-16",
        "predicted_at": "2026-10-16T12:00:00.000000Z",
        "quote_observed_at": "2026-10-16T12:00:00.000000Z",
        "yes_bid": 32, "yes_ask": 35, "quote_age_s": 0, "ttc_h": 19.0,
    }  # fmt: skip


def test_subcent_quotes_round_against_the_taker_and_are_counted() -> None:
    b = _rows([_top("KXHIGHCHI-26OCT16-B71.5", "2026-10-16T12:00:00Z", 325_000, 345_000)])
    assert (b.rows[0]["yes_bid"], b.rows[0]["yes_ask"]) == (32, 35)
    assert b.census["subcent_rounded"] == 1


def test_row_filters_each_counted() -> None:
    b = _rows([
        _top("KXHIGHCHI-26OCT16-B71.5", "2026-10-16T12:05:00Z", 1, 2),  # off cadence
        _top("KXHIGHCHI-26OCT22-B71.5", "2026-10-21T12:00:00Z", 10_000, 20_000),  # after TE
        _top("KXHIGHCHI-26OCT06-B71.5", "2026-10-06T12:00:00Z", 10_000, 20_000),  # before TS
        _top("KXHIGHCHI-26OCT16-B71.5", "2026-10-16T13:00:00Z", None, 20_000),  # one-sided
        _top("KXHIGHCHI-26OCT16-B71.5", "2026-10-17T06:00:00Z", 10_000, 20_000),  # ttc 0
        _top("KXHIGHCHI-26OCT16-B71.5", "2026-10-15T05:00:00Z", 10_000, 20_000),  # ttc 49
        _top("KXHIGHCHI-26OCT16-B71.5", "2026-10-15T06:00:00Z", 10_000, 20_000),  # ttc 48: in
    ])  # fmt: skip
    assert b.census == {"grid_tops": 7, "on_cadence": 6, "outside_train_dates": 2,
                        "one_sided": 1, "ttc_out_of_range": 2, "rows": 1}  # fmt: skip
    assert b.rows[0]["ttc_h"] == 48.0


def test_a_quote_at_or_after_as_of_is_excluded() -> None:
    b = _rows([_top("KXHIGHCHI-26OCT16-B71.5", "2026-10-16T12:00:00Z", 1, 2)],
              as_of="2026-10-16T12:00:00Z")  # fmt: skip
    assert b.rows == [] and b.census["at_or_after_as_of"] == 1


def test_a_series_without_a_venue_clock_is_refused_never_guessed() -> None:
    with pytest.raises(hq.QuoteSourceError, match="no venue clock"):
        _rows([_top("KXHIGHZZZ-26OCT16-B71.5", "2026-10-16T12:00:00Z", 1, 2)])


def test_read_grid_and_stats_from_an_extract(tmp_path: Path) -> None:
    p = tmp_path / "x.csv.gz"
    with gzip.open(p, "wt") as fh:
        fh.write("G,KXHIGHCHI-26OCT16-B71.5,1792152000000000000,40000,,1792151981732845185\n")
        fh.write("P,k,,,,,\n")
        fh.write('S,{"deltas": 3}\n')
    assert list(hq.read_grid(p)) == [
        hq.GridTop("KXHIGHCHI-26OCT16-B71.5", 1792152000000000000, 40000, None)
    ]
    assert hq.read_stats(p) == {"deltas": 3}
    with gzip.open(p, "wt") as fh:
        fh.write("G,KXHIGHCHI-26OCT16-B71.5,1,2,3,4\n")
    with pytest.raises(hq.QuoteSourceError, match="no S"):
        hq.read_stats(p)


# ── the ledger comparison ─────────────────────────────────────────────────────────────


def test_compare_classes_and_signed_diffs() -> None:
    ledger = [
        {"prediction_id": "a", "yes_bid": 30, "yes_ask": 33},
        {"prediction_id": "b", "yes_bid": 30, "yes_ask": 33},
        {"prediction_id": "c", "yes_bid": 30, "yes_ask": 33},
        {"prediction_id": "d", "yes_bid": 30, "yes_ask": 33},
        {"prediction_id": "e", "yes_bid": 30, "yes_ask": 33},
        {"prediction_id": "f", "yes_bid": 30, "yes_ask": 33},
    ]
    probes = hq.parse_probes([
        "P,a,T,1,300000,330000,1\n",
        "P,b,T,1,310000,330000,1\n",
        "P,c,,,,,\n",
        "P,d,T,1,,330000,1\n",
        "P,e,T,1,280000,340000,1\n",
    ])  # fmt: skip
    exact = hq.compare(ledger, probes, tol_c=0)
    assert exact["n"] == 6
    assert exact["classes"] == {"match": 1, "mismatch": 2, "no_probe": 1, "no_valid_book": 1,
                                "one_sided": 1}  # fmt: skip
    assert exact["mismatch_diffs"] == {"bid": {-2: 1, 1: 1}, "ask": {1: 1}}
    assert hq.compare(ledger, probes, tol_c=1)["classes"]["match"] == 2


def test_probe_lines_use_the_quote_instant_in_ns() -> None:
    line = hq.probe_lines([{"prediction_id": "p", "ticker": "T",
                            "quote_observed_at": "2026-10-16T12:00:00.000001Z"}])  # fmt: skip
    assert line == f"p,T,{ns('2026-10-16T12:00:00Z') + 1000}\n"


# ── the recorder's daily same-day hole ────────────────────────────────────────────────


def _hourly(ticker: str, day: str, hours: range) -> list[dict]:
    td = ticker.split("-")[1]
    return [{"series": ticker.split("-")[0], "target_date": day,
             "event_ticker": f"{ticker.split('-')[0]}-{td}",
             "predicted_at": f"{d}T{h % 24:02d}:00:00.000000Z"}
            for h in hours for d in [day if h < 24 else "2026-10-17"]]  # fmt: skip


def _hole(rows: list[dict], as_of: str = "2026-10-22T00:00:00Z") -> dict:
    return hq.same_day_hole(rows, clocks=CLOCKS, cadence_s=3600, as_of=as_of)


# NY's 2026-10-16 climate day is 05:00Z 10-16 .. 05:00Z 10-17 (EST, UTC-5).
NY_ALL = range(5, 29)


def test_the_hole_is_measured_from_the_rows_not_declared() -> None:
    rows = _hourly("KXHIGHNY-26OCT16-T60", "2026-10-16", range(5, 6))
    rows += _hourly("KXHIGHNY-26OCT16-T60", "2026-10-16", range(14, 29))
    h = _hole(rows)
    assert h["window_utc"] == ["06:00Z", "14:00Z"]
    assert (h["missing_in_window"], h["slots_in_window"]) == (8, 8)
    assert (h["missing_outside_window"], h["slots_outside_window"]) == (0, 16)
    assert h["series"] == ["KXHIGHNY"] and h["events"] == 1
    assert h["missing_fraction_threshold"] == hq.HOLE_MISSING_FRACTION == 0.9
    assert "between 06:00Z and 14:00Z daily" in hq.hole_note(h)
    assert "8 of 8 same-day slots" in hq.hole_note(h)


def test_a_bin_below_the_missing_threshold_is_not_hole() -> None:
    # 10 events; 06:00Z is missing on 9 of 10 (0.9 -> hole), 07:00Z on 8 of 10 (not hole)
    rows: list[dict] = []
    for k in range(10):
        day = f"2026-10-{8 + k:02d}"
        tk = f"KXHIGHNY-26OCT{8 + k:02d}-T60"
        hours = [h for h in NY_ALL if not (h == 6 and k < 9) and not (h == 7 and k < 8)]
        rows += [{"series": "KXHIGHNY", "target_date": day, "event_ticker": tk[:-4],
                  "predicted_at": (datetime.fromisoformat(day + "T00:00:00+00:00")
                                   .replace(tzinfo=UTC).timestamp() + h * 3600)}
                 for h in hours]  # fmt: skip
    for r in rows:
        r["predicted_at"] = datetime.fromtimestamp(r["predicted_at"], UTC).strftime(
            "%Y-%m-%dT%H:%M:%S.000000Z"
        )
    h = _hole(rows)
    assert h["window_utc"] == ["06:00Z", "07:00Z"]
    assert (h["missing_in_window"], h["slots_in_window"]) == (9, 10)


def test_only_the_zone_s_series_count() -> None:
    rows = _hourly("KXHIGHCHI-26OCT16-T60", "2026-10-16", range(6, 7))  # Chicago: Central
    rows += _hourly("KXHIGHNY-26OCT16-T60", "2026-10-16", NY_ALL)
    h = _hole(rows)
    assert h["series"] == ["KXHIGHNY"] and h["window_utc"] == [None, None]
    assert (h["missing_outside_window"], h["slots_outside_window"]) == (0, 24)
    assert hq.hole_note(h).startswith("recorder hole: none near-total")
    assert h["partial_utc"] == [] and "missing: none (" in hq.hole_note(h)


def test_slots_at_or_after_as_of_are_not_counted() -> None:
    rows = _hourly("KXHIGHNY-26OCT16-T60", "2026-10-16", range(5, 10))
    h = _hole(rows, as_of="2026-10-16T10:00:00Z")
    assert h["slots_outside_window"] + h["slots_in_window"] == 5
    assert h["window_utc"] == [None, None]


def test_of_two_equally_long_runs_the_earliest_is_the_hole() -> None:
    hours = [h for h in NY_ALL if h not in (7, 8, 20, 21)]
    h = _hole([
        r for r in _hourly("KXHIGHNY-26OCT16-T60", "2026-10-16", NY_ALL)
        if int(r["predicted_at"][11:13]) + (24 if r["predicted_at"][8:10] == "17" else 0) in hours
    ])  # fmt: skip
    assert h["window_utc"] == ["07:00Z", "09:00Z"]
    assert (h["missing_outside_window"], h["slots_outside_window"]) == (2, 22)


def _ny(k: int, missing: set[int]) -> list[dict]:
    """NY's event on 2026-10-(08+k): a quote at every hour of its climate day (05:00Z that
    day = hour 5 .. hour 28 = 04:00Z next day) except the ``missing`` hours."""
    day = date(2026, 10, 8 + k)
    base = datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp()
    return [{"series": "KXHIGHNY", "target_date": day.isoformat(),
             "event_ticker": f"KXHIGHNY-26OCT{8 + k:02d}",
             "predicted_at": datetime.fromtimestamp(base + h * 3600, UTC).strftime(
                 "%Y-%m-%dT%H:%M:%S.000000Z")}
            for h in NY_ALL if h not in missing]  # fmt: skip


def test_an_evening_hole_across_midnight_is_one_run() -> None:
    # the 4-bin run across 00:00Z beats a shorter 2-bin daytime run (10:00-12:00Z)
    h = _hole(_ny(0, {10, 11, 22, 23, 24, 25}) + _ny(1, {10, 11, 22, 23, 24, 25}))
    assert h["window_utc"] == ["22:00Z", "02:00Z"]
    assert (h["missing_in_window"], h["slots_in_window"]) == (8, 8)
    assert (h["missing_outside_window"], h["slots_outside_window"]) == (4, 40)
    assert h["partial_utc"] == [["10:00Z", "12:00Z"], ["22:00Z", "02:00Z"]]
    assert "between 22:00Z and 02:00Z daily" in hq.hole_note(h)


def test_every_hour_over_half_missing_is_named_even_below_the_hole_threshold() -> None:
    # hour 9: 2 of 3 missing (partial, not hole); 10: 3 of 3 (hole); 15: 1 of 3 (neither)
    rows = _ny(0, {9, 10, 15}) + _ny(1, {9, 10}) + _ny(2, {10})
    h = _hole(rows)
    assert h["window_utc"] == ["10:00Z", "11:00Z"]
    assert h["partial_utc"] == [["09:00Z", "11:00Z"]]
    assert h["partial_fraction_threshold"] == hq.HOLE_PARTIAL_FRACTION == 0.5
    assert h["by_hour_utc"]["09:00Z"] == [2, 3] and h["by_hour_utc"]["15:00Z"] == [1, 3]
    assert h["by_hour_utc"]["12:00Z"] == [0, 3] and len(h["by_hour_utc"]) == 24
    assert "missing: 09:00Z-11:00Z (" in hq.hole_note(h)


def test_exactly_half_missing_is_not_named() -> None:
    h = _hole(_ny(0, {9}) + _ny(1, set()))
    assert h["by_hour_utc"]["09:00Z"] == [1, 2] and h["partial_utc"] == []


def test_a_run_over_most_of_the_day_wraps_past_midnight() -> None:
    rows = _ny(0, set(NY_ALL) - {5})  # one quote keeps the event; 23 of 24 hours missing
    h = _hole(rows + _ny(1, set(NY_ALL) - {6}))
    assert h["window_utc"] == ["07:00Z", "05:00Z"]  # 05:00Z and 06:00Z are each 1 of 2
    assert h["partial_utc"] == [["07:00Z", "05:00Z"]]


def test_every_bin_in_the_hole_is_the_whole_day() -> None:
    # 10 events, each quoted at ONE hour (05:00Z..14:00Z): every bin misses >= 9 of 10
    rows = [r for k in range(10) for r in _ny(k, set(NY_ALL) - {5 + k})]
    h = _hole(rows)
    assert h["window_utc"] == ["00:00Z", "24:00Z"]
    assert (h["missing_in_window"], h["slots_in_window"]) == (230, 240)
    assert h["slots_outside_window"] == 0
