"""R1 (V4_DESIGN.md §3): the venue's daily-HIGH settlement stations, keyed by series.

The table is pinned to the committed venue snapshot (``venue_rules_snapshot.json``), the
series' own ``rules_primary`` and the NWS station metadata. It is not pinned to a
transcription: the parse of the venue's words is the reference.
"""

from __future__ import annotations

import pytest

from sibyl.domains.weather import venue_stations as vs

SNAPSHOT = vs.load_snapshot()


def test_the_table_covers_exactly_the_snapshots_active_series():
    assert set(vs.VENUE_STATIONS) == set(SNAPSHOT["series"])
    assert len(vs.VENUE_STATIONS) == 24


@pytest.mark.parametrize("series", sorted(SNAPSHOT["series"]))
def test_each_row_is_what_the_venue_text_and_nws_say(series):
    row = vs.VENUE_STATIONS[series]
    snap = SNAPSHOT["series"][series]
    assert row.series == series
    assert vs.parse_rules(snap["rules_primary"]) == (row.city, row.cli_code, row.source)
    assert snap["settlement_sources"] == [row.source]
    station = SNAPSHOT["nws_stations"][row.icao]
    assert (row.station_name, row.lat, row.lon, row.tz) == (
        station["name"],
        station["lat"],
        station["lon"],
        station["tz"],
    )


def test_the_icao_is_the_cli_codes_station():
    # The CLI product for CLIxxx is the climate summary of station Kxxx for every
    # listed series (brief A; e.g. CLIMDW is Chicago-Midway, CLINYC is Central Park).
    for row in vs.VENUE_STATIONS.values():
        assert row.icao == "K" + row.cli_code[3:]


def test_chicago_settles_at_midway_not_ohare():
    # The defect R1 exists for: the fetchers read CHI at KORD (O'Hare).
    row = vs.VENUE_STATIONS["KXHIGHCHI"]
    assert (row.cli_code, row.icao) == ("CLIMDW", "KMDW")


def test_exactly_the_four_thin_series_are_deferred():
    deferred = {s for s, row in vs.VENUE_STATIONS.items() if row.deferred}
    assert deferred == {"KXHIGHTSAN", "KXHIGHTTTN", "KXHIGHTEWR", "KXHIGHTSDF"}
    for s in deferred:
        assert vs.VENUE_STATIONS[s].deferred_reason
    for s, row in vs.VENUE_STATIONS.items():
        if s not in deferred:
            assert row.deferred_reason is None


# ── parse_rules: the station and source are read; the day and strike are not ──

_NY = (
    "If the maximum temperature recorded at New York City (CLINYC) for Oct 1, 2026, is "
    "between 75-76° fahrenheit according to The Weather Company, then the market resolves "
    "to Yes."
)


def test_parse_reads_the_city_code_and_source():
    assert vs.parse_rules(_NY) == ("New York City", "CLINYC", "The Weather Company")


@pytest.mark.parametrize(
    "variant",
    [
        _NY.replace("Oct 1, 2026", "Oct 2, 2026"),
        _NY.replace("between 75-76°", "greater than 82°"),
        _NY.replace("between 75-76°", "less than 70°"),
    ],
)
def test_a_new_day_or_strike_parses_to_the_same_station(variant):
    # Must-survive control: the probe compares these, so a daily market roll is not drift.
    assert vs.parse_rules(variant) == vs.parse_rules(_NY)


@pytest.mark.parametrize(
    "text",
    [
        _NY.replace("(CLINYC)", ""),
        _NY.replace("according to The Weather Company", "per the NWS"),
        "",
        None,
    ],
)
def test_text_without_a_station_or_a_source_does_not_parse(text):
    assert vs.parse_rules(text) is None
