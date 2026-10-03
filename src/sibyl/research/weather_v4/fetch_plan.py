"""What the v4 falsifier's build fetches from outside the venue, planned before any request.

DATES (FALSIFIER_PREREG §1, as corrected): TRAIN′ = 2026-05-05 .. 06-07 (pre-unseal correction
(5), #2445) and TEST = 2026-08-01 .. 09-28.

IEM (§2's floor and feature A): one ``asos.py`` request per (date, cutoff instant), for the
stations whose 10:00-local cutoff is that instant, over [the earliest LST climate-day start
among them, the cutoff). ``ets`` is the cutoff itself, so every reading a request can return
was observed before that date's 10:00-local cutoff: a TEST date's high is never fetched (the
PM's label-blind rule). The build still applies §2's as-of rule (obs + 10 min ≤ t_c).
Routine (3) and special (4) METARs, as the prereg's "METAR temperature readings"; IEM's
high-frequency stream (1) is not asked for.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

from sibyl.research.weather_v4.climate_day import climate_day_utc, cutoff_utc
from sibyl.research.weather_v4.stations import STATIONS

TRAIN_PRIME = (date(2026, 5, 5), date(2026, 6, 7))
TEST = (date(2026, 8, 1), date(2026, 9, 28))
IEM_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"


def days(span: tuple[date, date]) -> list[date]:
    first, last = span
    return [first + timedelta(days=k) for k in range((last - first).days + 1)]


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%MZ")


@dataclass(frozen=True)
class IemRequest:
    day: date
    start: datetime
    end: datetime  # the stations' common 10:00-local cutoff, exclusive
    stations: tuple[str, ...]  # IEM ids

    @property
    def name(self) -> str:
        d = self.day  # already a civil day: spelled, not derived
        return f"{d.year:04d}{d.month:02d}{d.day:02d}_{self.end:%H%M}Z"

    def url(self) -> str:
        params: list[tuple[str, str]] = [("station", s) for s in self.stations]
        params += [
            ("data", "metar"),
            ("tz", "Etc/UTC"),
            ("format", "onlycomma"),
            ("latlon", "no"),
            ("elev", "no"),
            ("missing", "M"),
            ("trace", "T"),
            ("direct", "no"),
            ("report_type", "3"),
            ("report_type", "4"),
            ("sts", _iso(self.start)),
            ("ets", _iso(self.end)),
        ]
        return f"{IEM_URL}?{urlencode(params)}"


def iem_requests(dates: list[date]) -> list[IemRequest]:
    out: list[IemRequest] = []
    for day in dates:
        groups: dict[datetime, list] = defaultdict(list)
        for st in STATIONS:
            groups[cutoff_utc(st.tz, day)].append(st)
        for cutoff in sorted(groups):
            members = groups[cutoff]
            start = min(climate_day_utc(st.tz, day)[0] for st in members)
            out.append(IemRequest(day, start, cutoff, tuple(sorted(st.iem_id for st in members))))
    return out
