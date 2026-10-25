"""The METAR receipt logger's rules: parsing, the lens's running max, dedupe and first-seen."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from sibyl.research.weather_v4 import metar_receipt as mr

REF = datetime(2026, 10, 24, 22, 33, tzinfo=UTC)
ROUTINE = "METAR KMDW 242153Z 16006KT 10SM SCT250 20/08 A3036 RMK AO2 SLP280 T02000078"
SIX_HOUR = "METAR KMDW 241753Z 16006KT 10SM CLR 22/08 A3036 RMK AO2 SLP280 T02170083 10228 20150"
SPECI = "SPECI KNYC 241812Z AUTO 00000KT 2SM BR 14/01 A3053 RMK AO2 T01390006"
MAIN_ONLY = "METAR KMDW 241853Z 16006KT 10SM CLR 21/08 A3036"


def _awc(raw: str, **extra: object) -> dict[str, object]:
    row: dict[str, object] = {"icaoId": raw.split()[1], "rawOb": raw}
    row.update(extra)
    return row


# --- parsing ------------------------------------------------------------------------------


def test_a_routine_report_reads_its_t_group_in_tenths_and_half_up_fahrenheit() -> None:
    r = mr.parse_report(ROUTINE, REF)
    assert (r.station, r.kind, r.valid) == (
        "KMDW",
        "METAR",
        datetime(2026, 10, 24, 21, 53, tzinfo=UTC),
    )
    assert (r.t_c10, r.t_f) == (200, 68)
    assert (r.value_f, r.value_src) == (68, "T")


@pytest.mark.parametrize(
    ("group", "c10", "f"),
    [
        ("T00250011", 25, 37),  # 36.5 F: half-up, never to even
        ("T10250011", -25, 28),  # 27.5 F: half-up rounds away from zero
        ("T10221033", -22, 28),  # 28.04 F
        ("T0133", 133, 56),  # no dew point half
    ],
)
def test_the_t_group_sign_and_rounding(group: str, c10: int, f: int) -> None:
    r = mr.parse_report(f"METAR KNYC 241851Z 00000KT 10SM CLR 13/00 A3053 RMK AO2 {group}", REF)
    assert (r.t_c10, r.t_f) == (c10, f)


def test_a_speci_is_a_speci() -> None:
    r = mr.parse_report(SPECI, REF)
    assert (r.kind, r.station, r.t_c10, r.t_f) == ("SPECI", "KNYC", 139, 57)


def test_a_main_group_without_a_t_group_is_the_lens_lower_bound_c_minus_half() -> None:
    r = mr.parse_report(MAIN_ONLY, REF)
    assert r.t_c10 is None and r.t_f is None
    assert (r.main_c, r.value_f, r.value_src) == (21, 69, "main")  # 20.5 C = 68.9 F


def test_a_minus_main_group() -> None:
    r = mr.parse_report("METAR KMSP 241853Z 16006KT 10SM CLR M05/M08 A3036", REF)
    assert (r.main_c, r.value_f) == (-5, 22)  # -5.5 C = 22.1 F


def test_the_six_hour_max_group_at_a_synoptic_hour() -> None:
    r = mr.parse_report(SIX_HOUR, REF)
    assert (r.six_max_c10, r.six_max_f) == (228, 73)  # 73.04 F
    assert r.six_window_start == datetime(2026, 10, 24, 12, 0, tzinfo=UTC)


def test_a_six_hour_shaped_group_off_the_synoptic_hour_is_ignored() -> None:
    r = mr.parse_report(SIX_HOUR.replace("241753Z", "241953Z"), REF)
    assert r.six_max_c10 is None and r.six_max_f is None and r.six_window_start is None


def test_a_six_hour_group_at_a_three_hourly_hour_is_ignored() -> None:
    r = mr.parse_report(SIX_HOUR.replace("241753Z", "242053Z"), REF)  # 21Z: not 00/06/12/18
    assert r.six_max_c10 is None


def test_a_negative_six_hour_max() -> None:
    r = mr.parse_report(SIX_HOUR.replace("10228", "11011"), REF)
    assert (r.six_max_c10, r.six_max_f) == (-11, 30)  # 30.02 F


def test_a_body_group_is_never_read_as_the_six_hour_max() -> None:
    r = mr.parse_report("METAR KMDW 241753Z 16006KT 10SM CLR 22/08 A3036 10228", REF)
    assert r.six_max_c10 is None


def test_no_temperature_at_all() -> None:
    r = mr.parse_report("METAR KMDW 241753Z 16006KT 10SM CLR A3036 RMK AO2", REF)
    assert (r.t_c10, r.main_c, r.value_f, r.value_src) == (None, None, None, None)


def test_the_valid_day_rolls_back_a_month() -> None:
    r = mr.parse_report(
        ROUTINE.replace("242153Z", "312355Z"), datetime(2026, 11, 1, 0, 2, tzinfo=UTC)
    )
    assert r.valid == datetime(2026, 10, 31, 23, 55, tzinfo=UTC)


def test_a_valid_time_slightly_ahead_of_the_receipt_stays_in_this_month() -> None:
    r = mr.parse_report(ROUTINE.replace("242153Z", "242240Z"), REF)
    assert r.valid == datetime(2026, 10, 24, 22, 40, tzinfo=UTC)


def test_a_valid_time_more_than_an_hour_ahead_is_last_month() -> None:
    r = mr.parse_report(ROUTINE.replace("242153Z", "242334Z"), REF)  # 61 min past REF
    assert r.valid == datetime(2026, 9, 24, 23, 34, tzinfo=UTC)
    r = mr.parse_report(ROUTINE.replace("242153Z", "242333Z"), REF)  # exactly REF + 1 h
    assert r.valid == datetime(2026, 10, 24, 23, 33, tzinfo=UTC)


@pytest.mark.parametrize(
    "raw", ["", "METAR", "KMDW 16006KT", "METAR KMDW 16006KT 10SM", "METAR KMDW 993099Z 1KT"]
)
def test_an_unparseable_report_refuses(raw: str) -> None:
    with pytest.raises(mr.ReportError):
        mr.parse_report(raw, REF)


def test_a_bare_report_without_a_type_word_is_a_metar() -> None:
    r = mr.parse_report(ROUTINE.removeprefix("METAR "), REF)
    assert (r.kind, r.station) == ("METAR", "KMDW")


def test_the_type_word_wins_over_the_feed_field() -> None:
    (r,) = mr.parse_awc([_awc(SPECI, metarType="METAR")], REF, stations={"KNYC"})
    assert r.kind == "SPECI"


def test_parse_awc_keeps_only_asked_stations_and_reads_the_feed_fields() -> None:
    rows = [
        _awc(ROUTINE, receiptTime="2026-10-24T21:57:34.273Z", obsTime=1792878780),
        _awc("METAR KORD 242151Z 16006KT 10SM CLR 20/08 A3036"),
    ]
    (r,) = mr.parse_awc(rows, REF, stations={"KMDW"})
    assert r.station == "KMDW"
    assert r.feed_receipt == datetime(2026, 10, 24, 21, 57, 34, 273000, tzinfo=UTC)
    assert r.feed_obs == datetime(2026, 10, 24, 21, 53, tzinfo=UTC)


def test_parse_awc_skips_and_counts_a_bad_row() -> None:
    bad: list[str] = []
    out = mr.parse_awc([_awc(ROUTINE), {"rawOb": 7}, _awc("METAR KMDW junk")], REF, {"KMDW"}, bad)
    assert len(out) == 1 and len(bad) == 2


# --- the lens's running max ---------------------------------------------------------------


def test_the_running_max_takes_t_main_and_in_day_six_hour_values() -> None:
    start, end = datetime(2026, 10, 24, 5, tzinfo=UTC), datetime(2026, 10, 25, 5, tzinfo=UTC)
    reps = [mr.parse_report(x, REF) for x in (ROUTINE, SIX_HOUR, MAIN_ONLY)]
    assert mr.running_max_f(reps, start, end) == 73  # the six-hour group's 73 F


def test_a_six_hour_window_that_starts_before_the_climate_day_is_not_counted() -> None:
    reps = [mr.parse_report(x, REF) for x in (ROUTINE, SIX_HOUR)]
    start, end = datetime(2026, 10, 24, 13, tzinfo=UTC), datetime(2026, 10, 25, 13, tzinfo=UTC)
    assert mr.running_max_f(reps, start, end) == 71  # SIX_HOUR's own T-group, 21.7 C


def test_readings_outside_the_climate_day_are_not_counted() -> None:
    reps = [mr.parse_report(ROUTINE, REF)]
    assert mr.running_max_f(reps, REF, REF + timedelta(hours=24)) is None


# --- receipt clock, dedupe and first-seen -------------------------------------------------


class _Clock:
    def __init__(self, wall: float, mono: int) -> None:
        self.wall, self.mono = wall, mono

    def time(self) -> float:
        return self.wall

    def monotonic_ns(self) -> int:
        return self.mono


def test_the_receipt_clock_follows_monotonic_not_a_stepped_wall() -> None:
    c = _Clock(REF.timestamp(), 10**12)
    clock = mr.ReceiptClock(c.time, c.monotonic_ns)
    c.mono += 5 * 10**9
    c.wall -= 3600  # NTP steps the wall clock back an hour
    now = clock.now()
    assert now.receipt == REF + timedelta(seconds=5)
    assert now.wall == REF - timedelta(seconds=3600)  # the fake wall did not tick


def _rep(raw: str = ROUTINE) -> mr.Report:
    return mr.parse_report(raw, REF)


def test_a_report_seen_again_in_a_later_poll_is_not_new() -> None:
    t = mr.Tracker()
    first = t.observe([_rep()], REF)
    again = t.observe([_rep()], REF + timedelta(seconds=30))
    assert [r.raw for r, _ in first] == [ROUTINE] and again == []


def test_whitespace_differences_are_the_same_report() -> None:
    t = mr.Tracker()
    t.observe([_rep()], REF)
    assert (
        t.observe([_rep(ROUTINE.replace(" RMK", "  RMK") + "=")], REF + timedelta(seconds=30)) == []
    )


def test_a_correction_is_a_new_report() -> None:
    t = mr.Tracker()
    t.observe([_rep()], REF)
    corrected = ROUTINE.replace("242153Z", "242153Z COR")
    assert len(t.observe([_rep(corrected)], REF + timedelta(seconds=30))) == 1


@pytest.mark.parametrize("raw", ["METAR COR KMDW 242153Z 20/08", "METAR KMDW COR 242153Z 20/08"])
def test_a_cor_word_before_the_station_or_the_time_parses(raw: str) -> None:
    r = mr.parse_report(raw, REF)
    assert (r.station, r.valid.hour, r.main_c) == ("KMDW", 21, 20)


def test_the_same_report_twice_in_one_poll_is_recorded_once() -> None:
    assert len(mr.Tracker().observe([_rep(), _rep()], REF)) == 1


def test_the_first_poll_after_a_start_is_flagged_backfill_and_later_ones_are_not() -> None:
    t = mr.Tracker()
    ((_, b1),) = t.observe([_rep()], REF)
    ((_, b2),) = t.observe([_rep(SPECI)], REF + timedelta(seconds=30))
    assert (b1, b2) == (True, False)


def test_an_empty_first_poll_still_ends_the_backfill() -> None:
    t = mr.Tracker()
    t.observe([], REF)
    ((_, backfill),) = t.observe([_rep()], REF + timedelta(seconds=30))
    assert backfill is False


def test_a_seeded_key_is_not_recorded_again_after_a_restart() -> None:
    t = mr.Tracker(seen={mr.dedupe_key("KMDW", ROUTINE)})
    assert t.observe([_rep()], REF) == []


# --- records, files, the seen set ---------------------------------------------------------


def test_the_record_carries_receipt_valid_feed_and_temperatures() -> None:
    rep = mr.parse_awc([_awc(ROUTINE, receiptTime="2026-10-24T21:57:34.273Z")], REF, {"KMDW"})[0]
    now = mr.Now(REF, REF + timedelta(seconds=1))
    rec = mr.record(rep, now, backfill=False, poll={"http_date": "x", "age": "12"})
    assert rec["station"] == "KMDW" and rec["kind"] == "METAR" and rec["raw"] == ROUTINE
    assert rec["valid_utc"] == "2026-10-24T21:53:00+00:00"
    assert rec["receipt_utc"] == "2026-10-24T22:33:00+00:00"
    assert rec["receipt_wall_utc"] == "2026-10-24T22:33:01+00:00"
    assert rec["receipt_lag_s"] == 2400.0
    assert rec["feed"] == "awc" and rec["feed_receipt_utc"] == "2026-10-24T21:57:34.273000+00:00"
    assert (rec["t_c10"], rec["t_f"], rec["value_f"], rec["value_src"]) == (200, 68, 68, "T")
    assert rec["backfill"] is False and rec["poll"] == {"http_date": "x", "age": "12"}
    json.dumps(rec)


def test_append_writes_under_the_receipt_date_and_reload_seeds_the_seen_set(tmp_path) -> None:
    rep = _rep()
    late = mr.Now(datetime(2026, 10, 25, 0, 0, 1, tzinfo=UTC), REF)
    paths = mr.append(tmp_path, [mr.record(rep, late, backfill=False, poll={})])
    assert paths == [tmp_path / "2026-10-25" / "receipts.jsonl"]
    assert mr.load_seen(tmp_path, datetime(2026, 10, 25, 3, tzinfo=UTC)) == {
        mr.dedupe_key("KMDW", ROUTINE)
    }


def test_load_seen_reads_yesterday_and_skips_a_torn_last_line(tmp_path) -> None:
    mr.append(tmp_path, [mr.record(_rep(), mr.Now(REF, REF), backfill=False, poll={})])
    with (tmp_path / "2026-10-24" / "receipts.jsonl").open("a") as fh:
        fh.write('{"station": "KMDW", "raw"')
    assert len(mr.load_seen(tmp_path, REF + timedelta(days=1))) == 1
    assert mr.load_seen(tmp_path, REF + timedelta(days=2)) == set()


def test_decimal_rounding_is_the_lens_rule() -> None:
    assert mr.c_to_f(Decimal("2.5")) == 37 and mr.c_to_f(Decimal("-2.5")) == 28
