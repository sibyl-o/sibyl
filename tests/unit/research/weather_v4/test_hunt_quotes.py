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
    assert tuple(row) == hunt_weather.QUOTE_COLUMNS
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
