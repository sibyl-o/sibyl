"""The v4 build's external-fetch plan (FALSIFIER_PREREG §1-§2; pre-unseal corrections on #2445).

The property that matters most is the LABEL-BLIND one: no IEM request for a date may return a
reading observed at or after that date's 10:00-local cutoff for any station it asks for, so
the day's high is never fetched for a TEST date.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from urllib.parse import parse_qs, urlsplit

from sibyl.domains.weather.venue_stations import VENUE_STATIONS
from sibyl.research.weather_v4 import fetch_plan as fp
from sibyl.research.weather_v4.climate_day import climate_day_utc, cutoff_utc
from sibyl.research.weather_v4.stations import STATIONS


def test_the_station_table_is_r1s_twenty_non_deferred_rows() -> None:
    expected = {(v.series, v.icao, v.tz) for v in VENUE_STATIONS.values() if not v.deferred}
    assert {(s.series, s.icao, s.tz) for s in STATIONS} == expected
    assert len(STATIONS) == 20


def test_the_dates_are_train_prime_and_test() -> None:
    train = fp.days(fp.TRAIN_PRIME)
    test = fp.days(fp.TEST)
    assert (len(train), train[0], train[-1]) == (34, date(2026, 5, 5), date(2026, 6, 7))
    assert (len(test), test[0], test[-1]) == (59, date(2026, 8, 1), date(2026, 9, 28))


def test_one_request_per_date_and_cutoff_instant() -> None:
    reqs = fp.iem_requests(fp.days(fp.TRAIN_PRIME) + fp.days(fp.TEST))
    assert len(reqs) == 93 * 4  # E, C, M and P/AZ cutoffs differ on every DST date
    assert sum(len(r.stations) for r in reqs) == 93 * 20
    assert len({r.name for r in reqs}) == len(reqs)


def test_no_request_reaches_its_stations_cutoff() -> None:
    by_iem = {s.icao[1:]: s for s in STATIONS}
    for r in fp.iem_requests(fp.days(fp.TRAIN_PRIME) + fp.days(fp.TEST)):
        for sid in r.stations:
            st = by_iem[sid]
            assert r.end == cutoff_utc(st.tz, r.day)  # ets is exclusive at the cutoff
            assert r.start <= climate_day_utc(st.tz, r.day)[0]


def test_the_worked_example_chicago_2026_07_15() -> None:
    (chi,) = [r for r in fp.iem_requests([date(2026, 7, 15)]) if "MDW" in r.stations]
    assert chi.end == datetime(2026, 7, 15, 15, tzinfo=UTC)
    assert chi.start == datetime(2026, 7, 15, 6, tzinfo=UTC)  # 00:00 CST, the prereg's example
    assert set(chi.stations) == {"MDW", "AUS", "DFW", "HOU", "MSP", "MSY", "OKC", "SAT"}


def test_the_url_asks_for_routine_and_special_metars_in_utc() -> None:
    (r,) = [r for r in fp.iem_requests([date(2026, 8, 1)]) if "NYC" in r.stations]
    q = parse_qs(urlsplit(r.url()).query)
    assert urlsplit(r.url()).netloc == "mesonet.agron.iastate.edu"
    assert q["data"] == ["metar"]
    assert sorted(q["report_type"]) == ["3", "4"]
    assert q["format"] == ["onlycomma"]
    assert q["tz"] == ["Etc/UTC"]
    assert q["sts"] == [r.start.strftime("%Y-%m-%dT%H:%MZ")]
    assert q["ets"] == [r.end.strftime("%Y-%m-%dT%H:%MZ")]
    assert sorted(q["station"]) == sorted(r.stations)
