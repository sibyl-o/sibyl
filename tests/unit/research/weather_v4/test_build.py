"""One event assembled end to end: the real KXHIGHCHI-26MAY05 legs, METARs and NBM bulletins
built in code (the parsers are tested on real bytes elsewhere), and every exclusion reason."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.research.weather_v4 import build as bd
from sibyl.research.weather_v4 import dataset as ds
from sibyl.research.weather_v4 import members as mb
from sibyl.research.weather_v4 import metar
from sibyl.research.weather_v4 import nbm_text as nt

FIX = Path(__file__).parent / "fixtures" / "event_KXHIGHCHI-26MAY05.json"
DAY = date(2026, 5, 5)
T_C = datetime(2026, 5, 5, 15, tzinfo=UTC)  # 10:00 CDT
H = timedelta(hours=1)


def _legs() -> list[ds.Leg]:
    doc = json.loads(FIX.read_text())
    return [ds.leg_from_records(x["market"], x["candles"]["body"]) for x in doc["legs"]]


def _readings() -> list[metar.Reading]:
    # Hourly routines at :53 from 06:53Z (00:53 CST); the 14:53Z one is known only at 15:03Z.
    return [
        metar.Reading("MDW", datetime(2026, 5, 5, h, 53, tzinfo=UTC), 10.0 + 0.5 * (h - 6), True)
        for h in range(6, 15)
    ]


def _nbs(cycle: datetime) -> nt.StationBulletin | None:
    if cycle != datetime(2026, 5, 5, 12, tzinfo=UTC):
        return None  # 13Z carries no D max; 12Z does
    valid = (datetime(2026, 5, 5, 18, tzinfo=UTC), datetime(2026, 5, 6, 0, tzinfo=UTC))
    return nt.StationBulletin("KMDW", "NBS", "5.0", cycle, valid, {"TXN": (None, 63)})


def _nbh(cycle: datetime) -> nt.StationBulletin | None:
    valid = tuple(cycle + (k + 1) * H for k in range(25))
    return nt.StationBulletin(
        "KMDW", "NBH", "5.0", cycle, valid, {"TMP": tuple(50 + k for k in range(25))}
    )


def _row(**kw):
    args = {"legs": _legs(), "readings": _readings(), "get_nbs": _nbs, "get_nbh": _nbh}
    args.update(kw)
    return bd.assemble("KXHIGHCHI", "KXHIGHCHI-26MAY05", DAY, "train", **args)


def test_a_clean_event() -> None:
    row = _row()
    assert row["excluded"] is None and row["reasons"] == []
    assert row["t_c"] == "2026-05-05T15:00:00Z" and row["cutoff"] == "2026-05-05T15:00:00Z"
    assert row["edges"] == [57.5, 59.5, 61.5, 63.5, 65.5]
    assert row["q"] == pytest.approx([0.005, 0.005, 0.705, 0.235, 0.035, 0.015])
    assert row["median"] == pytest.approx(mb.median(row["q"], row["edges"]))
    assert (row["N_txn"], row["N_depth"], row["N_age_h"]) == (63, 1, 3.0)
    assert row["N"] == pytest.approx(63 - row["median"])
    last = _readings()[-2]  # 13:53Z
    assert row["last_reading_obs"] == "2026-05-05T13:53:00Z"
    # (b′): landed 13Z; 13:53 needs a cycle starting at or before 13:53 -> 12Z, depth 1.
    assert (row["A_cycle"], row["A_depth"]) == ("2026-05-05T12:00:00Z", 1)
    assert row["A"] == pytest.approx(last.temp_f - (50 + 53 / 60))
    assert row["floor_f"] == pytest.approx(last.temp_f) and row["floor_tenths"] is True
    assert row["floor_active"] is False  # 14.0 degC = 57.2 F kills nothing
    assert [leg["result"] for leg in row["legs"]].count("yes") == 1  # carried verbatim


def test_no_recent_reading() -> None:
    row = _row(readings=[r for r in _readings() if r.obs.hour < 13])  # last 12:53, 127 min old
    assert row["excluded"] == "no_reading_90min"


def test_no_readings_at_all_is_also_unbracketed() -> None:
    row = _row(readings=[])
    assert row["reasons"] == ["no_reading_90min", "a_unbracketed"]


def test_no_txn() -> None:
    assert _row(get_nbs=lambda c: None)["excluded"] == "no_txn"


def test_a_missing_nbh_file_is_unbracketed() -> None:
    assert _row(get_nbh=lambda c: None)["excluded"] == "a_unbracketed"


def test_an_unquotable_leg_excludes_the_event() -> None:
    legs = _legs()
    ts = int(T_C.timestamp())
    legs[0] = dataclasses.replace(legs[0], quotes={**legs[0].quotes, ts: (0, 100)})
    row = _row(legs=legs)
    assert row["excluded"] == "unquotable" and row["q"] is None


def test_a_missing_leg_is_not_a_partition() -> None:
    row = _row(legs=_legs()[:5])
    assert row["reasons"][0] == "not_a_partition"


def test_a_late_only_candle_set_is_too_early() -> None:
    legs = [
        dataclasses.replace(
            leg, quotes={t: v for t, v in leg.quotes.items() if t <= T_C.timestamp() - 3 * 3600}
        )
        for leg in _legs()
    ]
    row = _row(legs=legs)
    assert row["t_c"] == "2026-05-05T12:00:00Z" and row["excluded"] == "t_c_too_early"


def test_a_hot_floor_is_floor_active_but_never_excludes_by_itself() -> None:
    hot = _readings() + [metar.Reading("MDW", datetime(2026, 5, 5, 12, 10, tzinfo=UTC), 20.0, True)]
    row = _row(readings=hot)  # 68.0 F: kills every cell up to [63.5, 65.5) (65.5 + 1 <= 68)
    assert row["floor_active"] is True and row["excluded"] is None


def test_the_nbm_landing_qa() -> None:
    early = lambda product, cycle: cycle + timedelta(minutes=66)  # noqa: E731
    late = lambda product, cycle: T_C + timedelta(minutes=1)  # noqa: E731
    assert _row(last_modified=early)["nbm_landed_by_t_c"] is True
    assert _row(last_modified=late)["nbm_landed_by_t_c"] is False
    assert _row()["nbm_landed_by_t_c"] is None  # no stamps: not checked


def test_a_date_whose_bulletin_is_not_real_time_is_excluded_whole() -> None:
    """Pre-unseal correction (7): 2026-05-05's bucket NBS differs from the real-time copy."""
    row = bd.apply_date_exclusions(_row())
    assert row["excluded"] == "bulletin_not_real_time" and row["reasons"] == [
        "bulletin_not_real_time"
    ]
    assert bd.apply_date_exclusions(row) == row  # idempotent
    other = {**_row(), "day": "2026-05-06"}
    assert bd.apply_date_exclusions(other) == other
    assert bd.REASONS[0] == "bulletin_not_real_time"


def test_an_unquotable_event_is_not_also_reported_as_lacking_a_txn() -> None:
    """no_txn means the TXN walk-back found nothing, never 'no median to subtract'."""
    legs = _legs()
    ts = int(T_C.timestamp())
    legs[0] = dataclasses.replace(legs[0], quotes={**legs[0].quotes, ts: (0, 100)})
    row = _row(legs=legs)
    assert row["reasons"] == ["unquotable"]
    assert row["N_txn"] == 63 and row["N"] is None  # the TXN is read; N needs the median


def test_floor_active_does_not_need_quotes() -> None:
    """The overlap report's flag reads only the edges and the floor (correction (8), R2)."""
    legs = _legs()
    ts = int(T_C.timestamp())
    legs[0] = dataclasses.replace(legs[0], quotes={**legs[0].quotes, ts: (0, 100)})
    hot = _readings() + [metar.Reading("MDW", datetime(2026, 5, 5, 12, 10, tzinfo=UTC), 20.0, True)]
    assert _row(legs=legs)["floor_active"] is False and _row(legs=legs)["q"] is None
    assert _row(legs=legs, readings=hot)["floor_active"] is True
