"""The falsifier's features and the NBM files they need (FALSIFIER_PREREG rev 3 §2).

FEATURE A (pre-unseal correction (b′), #2445): the last METAR known by t_c, minus the NBH TMP
linearly interpolated at its obs time, from the latest LANDED NBH cycle (init + 65 min ≤ t_c)
whose valid hours bracket that obs time, walking back at most 3 cycles; else `a_unbracketed`.
An NBH cycle's valid hours are init+1h .. init+25h, so the cycle is fixed by the obs time alone:
the latest init ≤ obs − 1h, capped at the landed cycle. ``nbh_cycle_for`` is that choice, and
the fetch plan uses the same function, so the plan fetches exactly the cycle A reads.

FEATURE N (§2): NBM deterministic TXN for the target day, minus the market-implied median, from
the latest landed NBS cycle that carries the day's max (``nbm_text.txn_walk_back``).

THE FLOOR (§2, F3): the max reading observed in [climate-day start, t_c] and known by t_c. Its
margin (§3) is 1.0°F for a T-group reading and 2.0°F for whole °C. When readings TIE at the max
and any of them is whole-°C, the wider margin is used. The prereg does not cover the tie; this
is the conservative choice, because a whole-°C reading's true value can exceed its rounding.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sibyl.research.weather_v4 import metar
from sibyl.research.weather_v4 import nbm_text as nt

A_MAX_WALK_BACK = 3
RECENT_READING = timedelta(minutes=90)


@dataclass(frozen=True)
class FeatureA:
    value: float
    nbh_tmp: float
    cycle: datetime
    depth: int


@dataclass(frozen=True)
class FeatureN:
    value: float
    txn: int
    cycle: datetime
    depth: int
    age: timedelta


def _hour(t: datetime) -> datetime:
    return t.replace(minute=0, second=0, microsecond=0)


def nbh_cycle_for(reading: metar.Reading | None, t_c: datetime) -> datetime | None:
    """The NBH cycle (b′) picks for this reading, or None if it is more than 3 back."""
    if reading is None:
        return None
    landed = nt.landed_cycle(t_c)
    cycle = min(landed, _hour(reading.obs - timedelta(hours=1)))
    depth = int((landed - cycle) / timedelta(hours=1))
    return cycle if depth <= A_MAX_WALK_BACK else None


def feature_a(
    reading: metar.Reading | None,
    t_c: datetime,
    get_nbh: Callable[[datetime], nt.StationBulletin | None],
) -> FeatureA | None:
    cycle = nbh_cycle_for(reading, t_c)
    if cycle is None or reading is None or reading.temp_f is None:
        return None
    bulletin = get_nbh(cycle)
    if bulletin is None:
        return None
    tmp = nt.nbh_tmp_at(bulletin, reading.obs)
    if tmp is None:
        return None
    depth = int((nt.landed_cycle(t_c) - cycle) / timedelta(hours=1))
    return FeatureA(reading.temp_f - tmp, tmp, cycle, depth)


def nbs_cycles_for(t_c: datetime, day: date) -> list[datetime]:
    """The NBS cycles N's walk-back may read: landed back to 12Z(D), or the landed one alone."""
    landed = nt.landed_cycle(t_c)
    twelve = datetime.combine(day, datetime.min.time(), tzinfo=landed.tzinfo).replace(hour=12)
    if landed < twelve:
        return [landed]
    return [
        landed - timedelta(hours=k) for k in range(int((landed - twelve) / timedelta(hours=1)) + 1)
    ]


def feature_n(
    t_c: datetime,
    day: date,
    get_nbs: Callable[[datetime], nt.StationBulletin | None],
    market_median: float,
) -> FeatureN | None:
    pick = nt.txn_walk_back(t_c, day, get_nbs)
    if pick is None:
        return None
    return FeatureN(
        pick.value - market_median, pick.value, pick.cycle, pick.depth, t_c - pick.cycle
    )


def floor_reading(
    readings: Iterable[metar.Reading], start: datetime, t_c: datetime
) -> tuple[float, bool] | None:
    """(the floor °F, whether its margin is the T-group's) or None if no reading counts."""
    known = [r for r in readings if r.temp_f is not None and r.obs >= start and r.as_of <= t_c]
    if not known:
        return None
    top = max(r.temp_f for r in known if r.temp_f is not None)
    at_top = [r for r in known if r.temp_f == top]
    return top, all(r.tenths for r in at_top)


def reading_is_recent(reading: metar.Reading | None, t_c: datetime) -> bool:
    """§2's exclusion: a reading observed within the 90 min before t_c (and known by it)."""
    return reading is not None and reading.obs >= t_c - RECENT_READING
