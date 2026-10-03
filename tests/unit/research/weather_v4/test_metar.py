"""METAR readings from IEM's asos.py (REAL responses: fixtures/iem_metar_*.csv).

FALSIFIER_PREREG rev 3 §2 (the floor):
- precision: the RMK T-group's tenths of °C where present, otherwise the whole-°C field;
  °F = °C × 9/5 + 32, unrounded;
- a reading's as-of time is obs + 10 min, because IEM archives no receipt stamp (asos.py's
  documented fields; the API's obhistory has only utc_valid/local_valid);
- the floor is the maximum over readings observed in [climate-day start, t_c] and known
  (as-of) by t_c.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.research.weather_v4 import metar as mt


def _z(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=UTC)


def test_a_day_of_routine_reports_parses_with_t_group_precision(fixture_text):
    readings = mt.parse_iem_csv(fixture_text("iem_metar_MDW_20260715.csv"))
    assert len(readings) == 24
    assert all(r.station == "MDW" and r.tenths for r in readings)
    first = readings[0]
    assert first.obs == _z(2026, 7, 15, 0, 53)
    assert first.temp_c == pytest.approx(32.2)  # T03220222
    assert first.temp_f == pytest.approx(32.2 * 9 / 5 + 32)
    assert first.as_of == first.obs + timedelta(minutes=10) == first.obs + mt.AS_OF_LAG


def test_a_special_without_a_t_group_falls_back_to_whole_degrees(fixture_text):
    readings = mt.parse_iem_csv(fixture_text("iem_metar_PHL_NYC_20260709.csv"))
    whole = [r for r in readings if not r.tenths]
    assert len(whole) == 4  # the fixture's own count, stated in its header
    phl = next(r for r in whole if r.station == "PHL" and r.obs == _z(2026, 7, 9, 15, 48))
    assert phl.temp_c == 26.0 and phl.temp_f == pytest.approx(78.8)


@pytest.mark.parametrize(
    ("metar", "expected"),
    [
        ("KMDW 150053Z 24011KT 10SM FEW060 32/22 A3010 RMK AO2 SLP179 T03220222", (32.2, True)),
        ("KXXX 150053Z 00000KT 10SM CLR M05/M10 A3010 RMK AO2 T10501100", (-5.0, True)),
        ("KXXX 150053Z 00000KT 10SM CLR M05/M10 A3010 RMK AO2", (-5.0, False)),
        ("KXXX 150053Z 00000KT 10SM CLR 26/ A3010 RMK AO2", (26.0, False)),  # no dew point
        ("KXXX 150053Z 00000KT 10SM CLR A3010 RMK AO2", None),  # no temperature at all
        # "TSB40" in the remarks is a thunderstorm, never a T-group.
        ("KPHL 091548Z 22010KT 6SM -TSRA OVC055 26/23 A2994 RMK AO2 TSB40", (26.0, False)),
    ],
)
def test_the_temperature_grammar(metar, expected):
    got = mt.temp_c(metar)
    if expected is None:
        assert got is None
    else:
        assert got[0] == pytest.approx(expected[0]) and got[1] is expected[1]


def test_the_floor_counts_only_readings_known_by_the_cutoff(fixture_text):
    readings = mt.parse_iem_csv(fixture_text("iem_metar_MDW_20260715.csv"))
    start, t_c = _z(2026, 7, 15, 6), _z(2026, 7, 15, 15)  # CHI: LST day start, 10:00 CDT
    known = [r for r in readings if r.obs >= start and r.as_of <= t_c]
    assert max(r.obs for r in known) == _z(2026, 7, 15, 13, 53)  # 14:53 is known at 15:03
    assert mt.floor_max_f(readings, start, t_c) == pytest.approx(max(r.temp_f for r in known))
    assert mt.last_reading(readings, t_c).obs == _z(2026, 7, 15, 13, 53)


def test_the_floor_excludes_readings_before_the_climate_day():
    early = mt.Reading("MDW", _z(2026, 7, 15, 5, 53), 40.0, True)  # hotter, but before 06Z
    inside = mt.Reading("MDW", _z(2026, 7, 15, 6, 53), 30.0, True)
    assert mt.floor_max_f([early, inside], _z(2026, 7, 15, 6), _z(2026, 7, 15, 15)) == (
        pytest.approx(30.0 * 9 / 5 + 32)
    )
    assert mt.floor_max_f([early], _z(2026, 7, 15, 6), _z(2026, 7, 15, 15)) is None
