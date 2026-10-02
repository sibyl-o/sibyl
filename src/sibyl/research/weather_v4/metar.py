"""METAR readings from IEM's ASOS archive (FALSIFIER_PREREG rev 3 §2, the floor and feature A).

SOURCES:
- IEM's ASOS service, mesonet.agron.iastate.edu/cgi-bin/request/asos.py?help (read
  2026-09-30): ``data=metar`` returns the raw METAR keyed by ``valid`` (requested in UTC);
  a 1 s per-IP throttle. It documents NO receipt, insert or update time, and the IEM API's
  /obhistory has only utc_valid/local_valid. So a reading's as-of time is the prereg's own
  fallback, obs + 10 min, for EVERY reading (pre-unseal note, #2445).
- Precision (§2): the remarks' T-group in tenths of °C where present (``T03220222`` = 32.2 °C),
  otherwise the body's whole-°C field (``26/23``; ``M05`` = −5). °F = °C × 9/5 + 32, unrounded.
  In a real sample (20 stations, 2026-07-09..16) 38 of 3,840 reports carry no T-group; all
  are specials.
- The floor (§2): the maximum over readings OBSERVED in [climate-day start, t_c] and KNOWN
  (as-of) by t_c.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

AS_OF_LAG = timedelta(minutes=10)
_T_GROUP = re.compile(r"\bT([01])(\d{3})(?:[01]\d{3})?\b")
_TEMP_FIELD = re.compile(r"(?:^|\s)(M?\d{2})/(M?\d{2})?(?=\s|$)")


@dataclass(frozen=True)
class Reading:
    station: str
    obs: datetime
    temp_c: float | None
    tenths: bool

    @property
    def temp_f(self) -> float | None:
        return None if self.temp_c is None else self.temp_c * 9 / 5 + 32

    @property
    def as_of(self) -> datetime:
        return self.obs + AS_OF_LAG


def _whole(field: str) -> float:
    return -float(field[1:]) if field.startswith("M") else float(field)


def temp_c(metar: str) -> tuple[float, bool] | None:
    """``(°C, from the T-group)`` of one METAR, or None if it reports no temperature."""
    body, _, remarks = metar.partition(" RMK")
    group = _T_GROUP.search(remarks)
    if group:
        value = int(group[2]) / 10
        return (-value if group[1] == "1" else value), True
    field = _TEMP_FIELD.search(body)
    if field:
        return _whole(field[1]), False
    return None


def parse_iem_csv(text: str) -> list[Reading]:
    """IEM asos.py's ``format=onlycomma`` response (station, valid, metar; valid in UTC)."""
    out = []
    for row in csv.DictReader(io.StringIO(text)):
        obs = datetime.strptime(row["valid"], "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
        t = temp_c(row["metar"])
        out.append(Reading(row["station"], obs, t[0] if t else None, t[1] if t else False))
    return out


def _known(readings: Iterable[Reading], start: datetime | None, t_c: datetime) -> list[Reading]:
    return [
        r
        for r in readings
        if r.temp_c is not None and r.as_of <= t_c and (start is None or r.obs >= start)
    ]


def floor_max_f(readings: Iterable[Reading], start: datetime, t_c: datetime) -> float | None:
    """The max °F over readings observed since ``start`` and known by ``t_c``, or None."""
    known = _known(readings, start, t_c)
    return max(r.temp_f for r in known if r.temp_f is not None) if known else None


def last_reading(readings: Iterable[Reading], t_c: datetime) -> Reading | None:
    """The latest-observed reading known by ``t_c``."""
    known = _known(readings, None, t_c)
    return max(known, key=lambda r: r.obs) if known else None
