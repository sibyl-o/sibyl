"""The falsifier's 20 settlement stations (FALSIFIER_PREREG rev 3 §1, F13).

A COPY of R1's 20 non-deferred rows (series, ICAO, IANA zone), held here because R1's table is
FROZEN until v3's look-1 and may not be imported from src/ (its freeze test). The copy is
pinned to R1's table by ``tests/unit/research/weather_v4/test_fetch_plan.py``, so a drift in
either fails that test.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Station:
    series: str
    icao: str
    tz: str

    @property
    def iem_id(self) -> str:
        """IEM's ASOS id: the ICAO without the leading K (all 20 are K stations)."""
        if not self.icao.startswith("K"):
            raise ValueError(f"{self.icao} is not a K station")
        return self.icao[1:]


STATIONS: tuple[Station, ...] = (
    Station("KXHIGHAUS", "KAUS", "America/Chicago"),
    Station("KXHIGHCHI", "KMDW", "America/Chicago"),
    Station("KXHIGHDEN", "KDEN", "America/Denver"),
    Station("KXHIGHLAX", "KLAX", "America/Los_Angeles"),
    Station("KXHIGHMIA", "KMIA", "America/New_York"),
    Station("KXHIGHNY", "KNYC", "America/New_York"),
    Station("KXHIGHPHIL", "KPHL", "America/New_York"),
    Station("KXHIGHTATL", "KATL", "America/New_York"),
    Station("KXHIGHTBOS", "KBOS", "America/New_York"),
    Station("KXHIGHTDAL", "KDFW", "America/Chicago"),
    Station("KXHIGHTDC", "KDCA", "America/New_York"),
    Station("KXHIGHTHOU", "KHOU", "America/Chicago"),
    Station("KXHIGHTLV", "KLAS", "America/Los_Angeles"),
    Station("KXHIGHTMIN", "KMSP", "America/Chicago"),
    Station("KXHIGHTNOLA", "KMSY", "America/Chicago"),
    Station("KXHIGHTOKC", "KOKC", "America/Chicago"),
    Station("KXHIGHTPHX", "KPHX", "America/Phoenix"),
    Station("KXHIGHTSATX", "KSAT", "America/Chicago"),
    Station("KXHIGHTSEA", "KSEA", "America/Los_Angeles"),
    Station("KXHIGHTSFO", "KSFO", "America/Los_Angeles"),
)

BY_SERIES: dict[str, Station] = {s.series: s for s in STATIONS}
