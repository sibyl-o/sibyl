"""R1 (V4_DESIGN.md §3): the venue's daily-HIGH settlement stations, keyed by series.

The table is pinned to the committed venue snapshot (``venue_rules_snapshot.json``), the
series' own ``rules_primary`` and the NWS station metadata. It is not pinned to a
transcription: the parse of the venue's words is the reference.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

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


# ── The substitution's own text (#2397, tau's ruling 4): the detector must parse it ──
# The committed 26AUG13/26AUG14 pair is the venue's record of the switch. 26AUG14 spells the
# station with NO space before the code ("Chicago(CLIMDW)"); every later leg has one.

_PAIR = (
    Path(__file__).resolve().parents[3]
    / "unit"
    / "reality"
    / "fixtures"
    / "kxhighchi_26aug13_26aug14.json"
)


def _pair_leg(role: str, ticker: str) -> str:
    markets = json.loads(_PAIR.read_text())["responses"][role]["response"]["markets"]
    (text,) = [m["rules_primary"] for m in markets if m["ticker"] == ticker]
    return text


def test_the_first_twc_era_spelling_parses_to_the_tables_station():
    text = _pair_leg("live_event_twc_era", "KXHIGHCHI-26AUG14-B80.5")
    assert "Chicago(CLIMDW)" in text, "the fixture no longer holds the no-space spelling"
    row = vs.VENUE_STATIONS["KXHIGHCHI"]
    assert vs.parse_rules(text) == (row.city, row.cli_code, row.source)


def test_control_the_nws_era_text_names_no_station_code_and_does_not_parse():
    # Passes before and after: "Chicago Midway, IL ... National Weather Service" has no
    # (CLIxxx) code, so the detector reports it as unparseable, never as a match.
    text = _pair_leg("live_event_nws_era", "KXHIGHCHI-26AUG13-B80.5")
    assert "Chicago Midway" in text
    assert vs.parse_rules(text) is None


def test_the_space_before_the_code_does_not_change_the_station():
    assert vs.parse_rules(_NY.replace(" (CLINYC)", "(CLINYC)")) == vs.parse_rules(_NY)


# ── Q10/Q9 (panel round 2): the template and the strike check, on the venue's REAL text ──
# fixtures/venue_rules_train_sample.json: real TRAIN-era legs (May 5 - Jul 31, 2026) from the
# v4 archive walk. Over the WHOLE TRAIN archive (10,560 legs, 20 series) rules_template gives
# exactly one template per series, and 0 of 10,560 legs have strike text that disagrees with
# their strike fields; this sample carries every (strike type, month spelling) seen.

_TRAIN = json.loads(
    (Path(__file__).parent / "fixtures" / "venue_rules_train_sample.json").read_text()
)["series"]


@pytest.mark.parametrize("series", sorted(_TRAIN))
def test_every_real_leg_of_a_series_masks_to_one_template(series):
    templates = {vs.rules_template(leg["rules_primary"]) for leg in _TRAIN[series]}
    assert len(templates) == 1, templates
    assert {leg["strike_type"] for leg in _TRAIN[series]} == {"between", "less", "greater"}


def test_the_sample_spells_months_both_ways():
    months = {
        re.search(r"\bfor ([A-Za-z]+) \d", leg["rules_primary"]).group(1)
        for legs in _TRAIN.values()
        for leg in legs
    }
    assert {"May", "Jun", "June", "Jul", "July"} <= months


@pytest.mark.parametrize("series", sorted(_TRAIN))
def test_every_real_legs_strike_text_agrees_with_its_strike_fields(series):
    for leg in _TRAIN[series]:
        assert vs.strike_agrees(leg) is True, leg["ticker"]


@pytest.mark.parametrize(
    "flip",
    [
        {"strike_type": "greater"},  # the direction, the T-letter class
        {"floor_strike": 1000, "cap_strike": 1000},  # the numbers
    ],
)
def test_a_leg_whose_fields_are_flipped_disagrees(flip):
    for legs in _TRAIN.values():
        for leg in legs:
            if leg["strike_type"] == "less" and "strike_type" in flip or "floor_strike" in flip:
                assert vs.strike_agrees(leg | flip) is False, leg["ticker"]


def test_a_leg_without_a_strike_phrase_or_fields_has_no_answer():
    assert vs.strike_agrees({"rules_primary": "no strike here", "strike_type": "less"}) is None
    leg = next(iter(_TRAIN.values()))[0]
    assert vs.strike_agrees({**leg, "strike_type": None}) is None
