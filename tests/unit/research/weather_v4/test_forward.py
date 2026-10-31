"""The forward capture's pure half: the climate-day METAR summary, CLI rows, venue rows, join."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

from sibyl.research.weather_v4 import forward as fw
from sibyl.research.weather_v4.stations import BY_SERIES, STATIONS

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


# ── the CLI morning issuances (H1, #2472 round 1) ───────────────────────────────────────


def _afos(*rows: tuple[str, str]) -> dict:
    return {"data": [{"entered": e, "pil": p, "product_id": f"{e}-{p}"} for e, p in rows]}


def test_morning_issuances_on_real_bytes_exclude_the_evening_preliminary(fixture_text):
    payload = json.loads(fixture_text("iem_afos_CLI_20260830.json"))
    got = fw.cli_morning_issuances(payload, date(2026, 8, 29))
    multi = sorted(pil for pil, ids in got.items() if len(ids) > 1)
    assert multi == ["CLIAUS", "CLIDEN", "CLILAX", "CLIMIA", "CLINYC", "CLISAT"]
    assert got["CLIMIA"] == ["202608300824-KMFL-CDUS42-CLIMIA", "202608300910-KMFL-CDUS42-CLIMIA"]
    for pil in ("CLIATL", "CLISFO", "CLIPHX", "CLISEA", "CLILAS", "CLIMSP", "CLIDFW"):
        assert len(got.get(pil, [])) <= 1, pil  # their 00:26Z-03:06Z rows are D's evening
    assert got["CLILAX"] == ["202608300821-KLOX-CDUS46-CLILAX", "202608300840-KLOX-CDUS46-CLILAX"]
    assert set(got) <= {fw.cli_pil(s) for s in STATIONS}  # other PILs are ignored


@pytest.mark.parametrize(
    ("pil", "lst_end"),
    [("CLIMIA", "2026-08-30T05:00:00Z"), ("CLILAX", "2026-08-30T08:00:00Z")],
)
def test_the_lower_bound_is_the_stations_own_lst_day_end_from_both_sides(pil, lst_end):
    before = lst_end  # exactly the LST end: the first instant a final CLI can be entered
    t_end = datetime.fromisoformat(lst_end.replace("Z", "+00:00"))
    just_before = f"{t_end - timedelta(minutes=1):%Y-%m-%dT%H:%M:%SZ}"
    got = fw.cli_morning_issuances(_afos((just_before, pil), (before, pil)), date(2026, 8, 29))
    assert got[pil] == [f"{before}-{pil}"]  # at the end: in; one minute earlier: out


def test_the_upper_bound_is_17z_on_the_next_day_exclusive():
    rows = _afos(("2026-08-30T16:59:00Z", "CLIMIA"), ("2026-08-30T17:00:00Z", "CLIMIA"))
    assert fw.cli_morning_issuances(rows, date(2026, 8, 29)) == {
        "CLIMIA": ["2026-08-30T16:59:00Z-CLIMIA"]
    }
    assert fw.MORNING_END_UTC == time(17, 0)


def test_join_reports_morning_issuances_as_count_and_ids_with_no_reissue_word():
    rows = fw.index_rows([])
    j = fw.join_day(DAY, {}, rows, None, {"CLIMDW": ["A", "B"]})
    chi = next(s for s in j["stations"] if s["series"] == "KXHIGHCHI")
    assert chi["cli_morning_issuances"] == {"count": 2, "ids": ["A", "B"]}
    den = next(s for s in j["stations"] if s["series"] == "KXHIGHDEN")
    assert den["cli_morning_issuances"] == {"count": 0, "ids": []}
    assert not any("reissue" in k for k in chi)
    assert fw.join_day(DAY, {}, rows, None, None)["stations"][0]["cli_morning_issuances"] is None


def test_a_same_minute_cor_replaces_the_original_report():
    rows = _rows(
        (_t(15, 18, 53), "151853Z 30/18 RMK AO2 T03000180"),
        (_t(15, 18, 53), "151853Z COR 33/18 RMK AO2 T03300180"),  # the correction: 33.0 C
    )
    m = fw.metar_day(rows, CHI, DAY)
    assert (m["n"], m["max_f_round"]) == (1, 91)
    rev = _rows(
        (_t(15, 18, 53), "151853Z COR 33/18 RMK AO2 T03300180"),
        (_t(15, 18, 53), "151853Z 30/18 RMK AO2 T03000180"),  # an original after its COR
    )
    assert fw.metar_day(rev, CHI, DAY)["max_f_round"] == 91


# ── round 2 (#2472 R2) ──────────────────────────────────────────────────────────────────


def test_venue_values_and_decided_count_only_decided_non_empty_rows():
    d = date(2026, 10, 2)
    tsv = (
        "KXHIGHMIA-26OCT02-B79.5|finalized|no|80\n"
        "KXHIGHMIA-26OCT02-B81.5|finalized|no|\n"  # decided, no value: ignored
        "KXHIGHNY-26OCT02-B70.5|active||\n"
        "KXHIGHNY-26OCT02-B72.5|closed||71\n"  # a value on an undecided row: ignored
        "KXHIGHCHI-26OCT02-B60.5|determined|yes|61.00\n"
    )
    assert fw.venue_values(tsv, d) == {"KXHIGHCHI": ["61.00"], "KXHIGHMIA": ["80"], "KXHIGHNY": []}
    assert fw.venue_decided(tsv, d) is False  # NY has no decided value yet
    assert fw.venue_decided(tsv.replace("|closed||71", "|finalized|no|71"), d) is True
    assert fw.venue_decided("", d) is False
    assert fw.VENUE_DECIDED == frozenset({"finalized", "determined"})


@pytest.mark.parametrize("cor_first", [True, False])
def test_a_same_minute_cor_also_wins_the_24h_group(cor_first):
    orig = (_t(16, 5, 53), "160553Z 25/20 RMK AO2 403000178 T02500200")  # 30.0 C = 86 F
    cor = (_t(16, 5, 53), "160553Z COR 25/20 RMK AO2 403500178 T02500200")  # 35.0 C = 95 F
    rows = _rows(*((cor, orig) if cor_first else (orig, cor)))
    assert fw.metar_day(rows, CHI, DAY)["t24_max_f_round"] == 95


def test_the_day_max_and_the_24h_group_round_half_up_at_exactly_point_5():
    rows = _rows(
        (_t(15, 12, 53), "151253Z 03/01 RMK AO2 T00250010"),  # 2.5 C = 36.5 F
        (_t(16, 5, 53), "160553Z 03/01 RMK AO2 400250010 T00250010"),  # 24 h max 2.5 C
    )
    m = fw.metar_day(rows, CHI, DAY)
    assert (m["max_f"], m["max_f_round"], m["t24_max_f_round"]) == (
        36.5,
        37,
        37,
    )  # round() would give 36


# ── a decided value that is a bracket LABEL (KXHIGHLAX-26OCT22, real) ─────────────────────

_LABEL = json.loads(
    (Path(__file__).parent / "fixtures" / "kxhighlax_26oct22_label.json").read_text("utf-8")
)
LAX_DAY = date(2026, 10, 22)


def _latest_tsv(rows: list[dict]) -> str:
    """The capture's venue read of these rows: the latest per ticker, 5 fields."""
    latest: dict[str, dict] = {}
    for r in sorted(rows, key=lambda r: r["fetched_at"]):
        latest[r["venue_ticker"]] = r
    return "".join(
        f"{t}|{r['venue_status']}|{r['venue_result']}|{r['venue_expiration_value']}|"
        f"{r['venue_rules_primary']}\n"
        for t, r in sorted(latest.items())
    )


def test_the_real_label_is_the_yes_rungs_closed_interval_by_the_venues_own_objects():
    rows, market = _LABEL["venue_determination_rows"], _LABEL["market_KXHIGHLAX-26OCT22-B70.5"]
    assert len(rows) == 12 and {r["venue_expiration_value"] for r in rows} == {"70° to 71°"}
    tsv = _latest_tsv(rows)
    assert fw.venue_values(tsv, LAX_DAY) == {"KXHIGHLAX": ["70° to 71°"]}
    # the rules text of the one YES rung gives the bounds; the venue's market object agrees
    assert fw.venue_yes_bounds(tsv, LAX_DAY) == {"KXHIGHLAX": [(70, 71)]}
    assert (market["floor_strike"], market["cap_strike"]) == (70, 71)
    assert market["expiration_value"] == market["yes_sub_title"] == "70° to 71°"
    v = fw.read_venue_value("70° to 71°")
    assert (v.kind, v.lo, v.hi) == ("interval", 70, 71)


@pytest.mark.parametrize(("cli", "ne"), [(69, True), (70, False), (71, False), (72, True)])
def test_a_label_is_compared_as_the_closed_interval_from_both_sides(cli, ne):
    got = fw.venue_vs_cli(["70° to 71°"], [[70, 71]], cli)
    assert got == {"ne_cli": ne, "unparsed": [], "label_bounds_unknown": [], "label_mismatch": []}


@pytest.mark.parametrize("bounds", [[[68, 69]], [[70, 71], [72, 73]], [[70, 72]], [[69, 71]]])
def test_a_label_its_yes_rungs_contradict_is_a_mismatch_never_compared(bounds):
    got = fw.venue_vs_cli(["70° to 71°"], bounds, 71)
    assert got == {"ne_cli": False, "unparsed": [], "label_bounds_unknown": [],
                   "label_mismatch": ["70° to 71°"]}  # fmt: skip


@pytest.mark.parametrize("cli", [71, 80, None])
def test_a_label_with_no_yes_rung_read_is_bounds_unknown_not_a_contradiction(cli):
    """tau's fold 1: a failed or pre-rules venue read gives no bounds; that is not knowing,
    never a refusal, and the value is not compared."""
    got = fw.venue_vs_cli(["70° to 71°"], [], cli)
    assert got == {"ne_cli": False, "unparsed": [], "label_bounds_unknown": ["70° to 71°"],
                   "label_mismatch": []}  # fmt: skip


@pytest.mark.parametrize(
    "raw", ["71° to 70°", "70° or above", "69° or below", "70°to 71°", "70 to 71", "3.4%",
            "Fed maintains rate", "", " 70° to 71°", "70° to 71°x", "1e2", "NaN"],
)  # fmt: skip
def test_any_other_shape_is_unparsed_never_a_guessed_number(raw):
    assert fw.read_venue_value(raw).kind == "unparsed"
    got = fw.venue_vs_cli([raw], [[70, 71]], 71)
    assert got == {"ne_cli": False, "unparsed": [raw], "label_bounds_unknown": [],
                   "label_mismatch": []}  # fmt: skip


def test_a_number_still_rounds_half_up_against_the_cli():
    assert fw.venue_vs_cli(["80.50"], [], 81)["ne_cli"] is False
    assert fw.venue_vs_cli(["80.49"], [], 81)["ne_cli"] is True
    assert fw.venue_vs_cli(["-3"], [], -3)["ne_cli"] is False
    assert fw.venue_vs_cli(["80"], [], None) == {"ne_cli": False, "unparsed": [],
                                                  "label_bounds_unknown": [],
                                                  "label_mismatch": []}  # fmt: skip


def test_yes_bounds_need_a_decided_yes_between_rung_and_old_four_field_files_give_none():
    d = LAX_DAY
    rules = "is between 70-71° fahrenheit"
    assert fw.venue_yes_bounds(
        f"KXHIGHLAX-26OCT22-B70.5|finalized|yes|70° to 71°|{rules}\n", d
    ) == {"KXHIGHLAX": [(70, 71)]}
    # any case, as the exports' ``r ~* 'between'`` (tau's fold 2)
    for word in ("Between", "BETWEEN"):
        assert fw.venue_yes_bounds(
            f"KXHIGHLAX-26OCT22-B70.5|finalized|yes|70° to 71°|is {word} 70-71°\n", d
        ) == {"KXHIGHLAX": [(70, 71)]}, word
    for line in (
        "KXHIGHLAX-26OCT22-B70.5|finalized|yes|70° to 71°\n",  # read before the rules column
        f"KXHIGHLAX-26OCT22-B70.5|finalized|no|70° to 71°|{rules}\n",  # a NO rung
        f"KXHIGHLAX-26OCT22-B70.5|closed|yes||{rules}\n",  # not decided
        "KXHIGHLAX-26OCT22-T71|finalized|yes|72.00|is greater than 71° fahrenheit\n",  # a tail
    ):
        assert fw.venue_yes_bounds(line, d) == {"KXHIGHLAX": []}, line
    # the rules column never changes what venue_values reads
    assert fw.venue_values(f"KXHIGHLAX-26OCT22-B70.5|finalized|yes|72.00|{rules}\n", d) == {
        "KXHIGHLAX": ["72.00"]
    }


# ── venue vs CLI: the standing reality-contact check (fw.venue_cli_check) ─────────────────

_D2 = date(2026, 10, 2)


def _rules(phrase: str, code: str = "CLIMIA", city: str = "Miami") -> str:
    return (
        f"If the maximum temperature recorded at {city} ({code}) for Oct 2, 2026, is {phrase}° "
        "fahrenheit according to The Weather Company, then the market resolves to Yes."
    )


def _ladder(series: str = "KXHIGHMIA", lo: int = 88, n: int = 5, venue_high: int = 90,
            status: str = "finalized", rules: bool = True) -> str:  # fmt: skip
    """A complete venue ladder for 2026-10-02: 'less than lo', n 'between' rungs of two whole
    degrees, 'greater than' the last cap; each leg's result from ``venue_high``."""
    legs = [(f"T{lo}", f"less than {lo}", venue_high < lo)]
    for i in range(n):
        a = lo + 2 * i
        legs.append((f"B{a}.5", f"between {a}-{a + 1}", a <= venue_high <= a + 1))
    top = lo + 2 * n - 1
    legs.append((f"T{top}", f"greater than {top}", venue_high > top))
    return "".join(
        f"{series}-26OCT02-{sfx}|{status}|{'yes' if y else 'no'}|{venue_high}|"
        f"{_rules(p) if rules else ''}\n"
        for sfx, p, y in legs
    )


def _st(series: str = "KXHIGHMIA", high: int | None = 90, history=None) -> dict:
    hist = history if history is not None else ([] if high is None else [["S1", high, "P"]])
    return {"series": series, "cli_high": high, "cli_history": hist}


def test_strike_yes_is_the_rules_geometry_with_each_bound_pinned_from_both_sides():
    b = ("between", 90.0, 91.0)
    assert [fw.strike_yes(b, h) for h in (89, 90, 91, 92)] == [False, True, True, False]
    assert [fw.strike_yes(("less", None, 88.0), h) for h in (87, 88)] == [True, False]
    assert [fw.strike_yes(("greater", 95.0, None), h) for h in (95, 96)] == [False, True]
    with pytest.raises(ValueError):
        fw.strike_yes(("above", 1.0, None), 2)


def test_venue_cli_check_agrees_when_the_cli_implies_the_venues_yes_rung():
    got = fw.venue_cli_check(_ladder(venue_high=90), _D2, [_st(high=90)])
    assert got == {"checked": 1, "agree": ["KXHIGHMIA"], "disagree": [], "e4_exempt": [],
                   "unreadable": [], "incomplete": []}  # fmt: skip


def test_venue_cli_check_records_a_disagreement_with_both_issuances():
    got = fw.venue_cli_check(_ladder(venue_high=90), _D2, [_st(high=92)])
    assert got["checked"] == 1 and got["agree"] == [] and got["e4_exempt"] == []
    assert got["disagree"] == [{
        "series": "KXHIGHMIA", "date": "2026-10-02",
        "venue_yes": ["KXHIGHMIA-26OCT02-B90.5"], "cli_yes": ["KXHIGHMIA-26OCT02-B92.5"],
        "cli_high_latest": 92, "cli_high_first": 92,
    }]  # fmt: skip


def test_the_mia_08_29_shape_is_e4_exempt_issuances_90_then_85_venue_on_the_first():
    hist = [["S1", 90, "P1"], ["S2", 85, "P2"]]
    got = fw.venue_cli_check(_ladder(venue_high=90), _D2, [_st(high=85, history=hist)])
    assert got["disagree"] == [] and got["checked"] == 1
    assert got["e4_exempt"] == [{
        "series": "KXHIGHMIA", "date": "2026-10-02",
        "venue_yes": ["KXHIGHMIA-26OCT02-B90.5"], "cli_yes": ["KXHIGHMIA-26OCT02-T88"],
        "cli_high_latest": 85, "cli_high_first": 90,
    }]  # fmt: skip


def test_e4_is_not_exempt_when_the_venue_matches_neither_issuance():
    hist = [["S1", 92, "P1"], ["S2", 85, "P2"]]  # first 92, latest 85, venue on 90
    got = fw.venue_cli_check(_ladder(venue_high=90), _D2, [_st(high=85, history=hist)])
    assert got["e4_exempt"] == [] and len(got["disagree"]) == 1
    assert got["disagree"][0]["cli_high_first"] == 92


def test_a_single_issuance_disagreement_is_never_exempt_even_if_history_repeats_it():
    """first == latest is not E4: a history of one value (or a product-only change) never exempts."""
    hist = [["S1", 85, "P1"], ["S2", 85, "P1-COR"]]
    got = fw.venue_cli_check(_ladder(venue_high=90), _D2, [_st(high=85, history=hist)])
    assert got["e4_exempt"] == [] and len(got["disagree"]) == 1


def test_e4_needs_the_first_issuance_to_imply_the_venue_set_exactly():
    hist = [["S1", 91, "P1"], ["S2", 85, "P2"]]  # 91 is in the venue's B90.5 too: exempt
    got = fw.venue_cli_check(_ladder(venue_high=90), _D2, [_st(high=85, history=hist)])
    assert len(got["e4_exempt"]) == 1 and got["disagree"] == []


def test_an_unsettled_event_or_no_cli_high_is_not_checked():
    open_ = _ladder(status="active").replace("|yes|", "||").replace("|no|", "||")
    assert fw.venue_cli_check(open_, _D2, [_st(high=90)])["checked"] == 0
    closed = _ladder(status="closed")
    assert fw.venue_cli_check(closed, _D2, [_st(high=90)])["checked"] == 0
    one_open = _ladder().replace("-T88|finalized|", "-T88|active|", 1)
    assert fw.venue_cli_check(one_open, _D2, [_st(high=90)])["checked"] == 0
    assert fw.venue_cli_check(_ladder(), _D2, [_st(high=None)])["checked"] == 0
    # decided status but an empty result on one leg (seen on gmk: decided rows with no value)
    no_result = _ladder().replace("-T88|finalized|no|", "-T88|finalized||", 1)
    assert fw.venue_cli_check(no_result, _D2, [_st(high=90)])["checked"] == 0
    assert fw.venue_cli_check("", _D2, [_st(high=90)]) == {
        "checked": 0, "agree": [], "disagree": [], "e4_exempt": [], "unreadable": [],
        "incomplete": []}  # fmt: skip
    assert fw.venue_cli_check(None, _D2, [_st(high=90)])["checked"] == 0


def test_a_leg_whose_rules_the_probe_parser_rejects_is_unreadable_never_compared():
    bad = _ladder(venue_high=90).replace("between 92-93°", "between 92 and 93°")
    got = fw.venue_cli_check(bad, _D2, [_st(high=50)])  # 50 would disagree if compared
    assert got["checked"] == 1 and got["disagree"] == [] and got["agree"] == []
    assert got["unreadable"] == [
        {"series": "KXHIGHMIA", "date": "2026-10-02", "tickers": ["KXHIGHMIA-26OCT02-B92.5"]}
    ]
    blank = fw.venue_cli_check(_ladder(rules=False), _D2, [_st(high=90)])
    assert len(blank["unreadable"][0]["tickers"]) == 7  # a read without the rules column


def test_a_minimum_or_celsius_rule_is_unreadable_for_a_cli_high():
    low = _ladder().replace("maximum temperature", "minimum temperature")
    assert fw.venue_cli_check(low, _D2, [_st(high=90)])["unreadable"]
    cel = _ladder().replace("° fahrenheit", "° celsius")
    assert fw.venue_cli_check(cel, _D2, [_st(high=90)])["unreadable"]


def test_venue_cli_check_reads_only_its_days_legs_and_known_series():
    other_day = _ladder().replace("-26OCT02-", "-26OCT03-")
    assert fw.venue_cli_check(other_day, _D2, [_st(high=90)])["checked"] == 0
    two = _ladder() + _ladder(series="KXHIGHNY", venue_high=95)
    got = fw.venue_cli_check(two, _D2, [_st(high=90), _st("KXHIGHNY", high=95)])
    assert got["checked"] == 2 and got["agree"] == ["KXHIGHMIA", "KXHIGHNY"]
    unknown = _ladder(series="KXHIGHZZZ")
    assert fw.venue_cli_check(unknown, _D2, [_st(high=90)])["checked"] == 0


def test_the_ticker_legs_reader_keeps_the_old_readers_byte_identical():
    tsv = _ladder() + "KXHIGHNY-26OCT02-B70.5|finalized|no|80\n"
    assert fw.venue_values(tsv, _D2) == {"KXHIGHMIA": ["90"], "KXHIGHNY": ["80"]}
    assert fw.venue_yes_bounds(tsv, _D2) == {"KXHIGHMIA": [(90, 91)], "KXHIGHNY": []}


def _partial(keep: tuple[str, ...], venue_high: int = 90) -> str:
    """The complete ladder's legs whose ticker suffix is in ``keep`` (a partial venue read)."""
    return "".join(ln + "\n" for ln in _ladder(venue_high=venue_high).splitlines()
                   if ln.split("|", 1)[0].rsplit("-", 1)[1] in keep)  # fmt: skip


def test_a_partial_ladder_with_neither_yes_rung_is_incomplete_never_agree():
    """Fold 1 (review, 2026-10-30): with the venue's YES rung and the CLI-implied rung both
    absent from the read, the two YES sets are both empty, and that is NOT an agreement."""
    got = fw.venue_cli_check(_partial(("B88.5", "B94.5")), _D2, [_st(high=92)])
    assert got["agree"] == [] and got["disagree"] == [] and got["checked"] == 1
    assert got["incomplete"] == [{"series": "KXHIGHMIA", "date": "2026-10-02",
                                  "tickers": ["KXHIGHMIA-26OCT02-B88.5",
                                              "KXHIGHMIA-26OCT02-B94.5"]}]  # fmt: skip


def test_a_partial_ladder_where_the_venue_says_no_on_the_implied_rung_disagrees():
    """The CLI-implied rung is read and the venue settled it NO (its YES rung is outside
    the read): a disagreement, not incomplete."""
    got = fw.venue_cli_check(_partial(("B88.5", "B92.5")), _D2, [_st(high=92)])
    assert got["incomplete"] == [] and got["agree"] == []
    assert got["disagree"][0]["venue_yes"] == []
    assert got["disagree"][0]["cli_yes"] == ["KXHIGHMIA-26OCT02-B92.5"]


def test_a_partial_ladder_holding_the_agreed_yes_rung_agrees():
    got = fw.venue_cli_check(_partial(("B88.5", "B90.5")), _D2, [_st(high=90)])
    assert got["agree"] == ["KXHIGHMIA"] and got["incomplete"] == []


def test_a_partial_ladder_holding_only_the_venues_yes_rung_disagrees():
    """The venue's YES rung is read and the CLI implies a rung outside the read: the venue
    says YES where the CLI says no, a disagreement, not incomplete."""
    got = fw.venue_cli_check(_partial(("B88.5", "B90.5")), _D2, [_st(high=92)])
    assert got["incomplete"] == [] and got["agree"] == []
    assert got["disagree"][0]["venue_yes"] == ["KXHIGHMIA-26OCT02-B90.5"]
    assert got["disagree"][0]["cli_yes"] == []


def test_an_e4_exemption_never_rests_on_empty_sets():
    """Fold 2 (tau): a partial read where every leg is NO, with E4 issuances. B84.5 is NO,
    the CLI's latest 85 implies B84.5, its first 90 implies a rung outside the read. Both the
    venue's and the first-implied set are empty, and that is no exemption: the venue said NO
    on the rung the latest implies, so it is a disagreement."""
    legs = "".join(ln + "\n" for ln in _ladder(lo=80, venue_high=90).splitlines()
                   if ln.split("|", 1)[0].endswith("-B84.5"))  # fmt: skip
    hist = [["S1", 90, "P1"], ["S2", 85, "P2"]]
    got = fw.venue_cli_check(legs, _D2, [_st(high=85, history=hist)])
    assert got["e4_exempt"] == [] and got["incomplete"] == []
    assert got["disagree"] == [{
        "series": "KXHIGHMIA", "date": "2026-10-02", "venue_yes": [],
        "cli_yes": ["KXHIGHMIA-26OCT02-B84.5"], "cli_high_latest": 85, "cli_high_first": 90,
    }]  # fmt: skip


def test_the_nws_worded_rules_read_through_the_same_check():
    """Events up to 2026-08-13 name the NWS CLI (0c's audit); the check reads them alike."""
    nws = _ladder(venue_high=90).replace(
        "according to The Weather Company",
        "according to the National Weather Service's Climatological Report (Daily)",
    )
    assert "National Weather Service" in nws and "Weather Company" not in nws
    assert fw.venue_cli_check(nws, _D2, [_st(high=90)])["agree"] == ["KXHIGHMIA"]
    assert len(fw.venue_cli_check(nws, _D2, [_st(high=92)])["disagree"]) == 1
