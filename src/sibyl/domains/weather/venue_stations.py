"""The venue's daily-HIGH settlement stations, keyed by SERIES (weather v4, R1).

WHY THIS EXISTS. The weather code resolves a contract's station through a chain: parser
city, then ``city_codes._COMPACT_TO_COORDS``, then several ``CITY_*`` maps. That chain is
wrong for the venue in ways a test of the code against itself cannot see. Chicago is read
at O'Hare (``KORD``) while every KXHIGHCHI market settles at Midway (``CLIMDW``). The
forecast points are city centroids up to 30.9 km from the settlement station. And 19 of
the 24 listed daily-HIGH series do not parse at all (V4_DESIGN.md §1, brief A). This table
is keyed by what the venue lists, and each row is derived from the venue's own words:
``rules_primary`` ("recorded at <city> (CLIxxx) ... according to <source>") plus the NWS
record of that station (``api.weather.gov/stations/<ICAO>``). Both are captured in
``venue_rules_snapshot.json`` with their read time. ``test_venue_stations.py`` pins every
row to that snapshot, and the R4 doctor probe (``doctor/probes/venue_rules.py``) re-reads
the venue daily and reports CRITICAL on any drift.

FROZEN UNTIL v3's LOOK-1 (V4_DESIGN.md §9). This table has NO live consumer. The fetchers'
``CITY_STATIONS`` / ``CITY_COORDS``, the realized-scalar reader and the settle gate stay
as they are, because the settle gate feeds the ``settled_at`` that v3's weekly windows
read. ``importers_of_table`` makes the freeze mechanical:
``test_venue_stations_freeze.py`` fails if any module under ``src/sibyl`` other than this
one and the R4 probe imports it.

Four series are listed but thin (median event volume below about 13k contracts, worst leg
spread 10-18c; brief A, 2026-09-30). They are in the table, flagged ``deferred``, because
a table of what the venue settles must not omit what it lists.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: The dated venue snapshot every row is derived from and pinned to.
SNAPSHOT_PATH = Path(__file__).with_name("venue_rules_snapshot.json")

#: The module this table lives in, as importers name it.
TABLE_MODULE = "sibyl.domains.weather.venue_stations"

_THIN = "thin: median event volume below ~13k contracts (v4 brief A, 2026-09-30)"


@dataclass(frozen=True)
class VenueStation:
    """One daily-HIGH series and the station the venue settles it on."""

    series: str
    #: The rules text's own name for the place ("New York City").
    city: str
    #: The NWS climate report ID the rules name ("CLINYC").
    cli_code: str
    #: That climate report's observing station ("KNYC").
    icao: str
    #: The NWS station record's name, coordinates and time zone.
    station_name: str
    lat: float
    lon: float
    tz: str
    #: The settlement source the rules name ("The Weather Company").
    source: str
    deferred: bool = False
    deferred_reason: str | None = None


VENUE_STATIONS: dict[str, VenueStation] = {
    "KXHIGHAUS": VenueStation(
        "KXHIGHAUS",
        "Austin",
        "CLIAUS",
        "KAUS",
        "Austin-Bergstrom International Airport",
        30.18304,
        -97.67987,
        "America/Chicago",
        "The Weather Company",
    ),
    "KXHIGHCHI": VenueStation(
        "KXHIGHCHI",
        "Chicago",
        "CLIMDW",
        "KMDW",
        "Chicago, Chicago Midway Airport",
        41.78417,
        -87.75528,
        "America/Chicago",
        "The Weather Company",
    ),
    "KXHIGHDEN": VenueStation(
        "KXHIGHDEN",
        "Denver",
        "CLIDEN",
        "KDEN",
        "Denver, Denver International Airport",
        39.84658,
        -104.65622,
        "America/Denver",
        "The Weather Company",
    ),
    "KXHIGHLAX": VenueStation(
        "KXHIGHLAX",
        "Los Angeles",
        "CLILAX",
        "KLAX",
        "Los Angeles, Los Angeles International Airport",
        33.93806,
        -118.38889,
        "America/Los_Angeles",
        "The Weather Company",
    ),
    "KXHIGHMIA": VenueStation(
        "KXHIGHMIA",
        "Miami",
        "CLIMIA",
        "KMIA",
        "Miami, Miami International Airport",
        25.79056,
        -80.31639,
        "America/New_York",
        "The Weather Company",
    ),
    "KXHIGHNY": VenueStation(
        "KXHIGHNY",
        "New York City",
        "CLINYC",
        "KNYC",
        "New York City, Central Park",
        40.78333,
        -73.96667,
        "America/New_York",
        "The Weather Company",
    ),
    "KXHIGHPHIL": VenueStation(
        "KXHIGHPHIL",
        "Philadelphia",
        "CLIPHL",
        "KPHL",
        "Philadelphia, Philadelphia International Airport",
        39.87327,
        -75.22678,
        "America/New_York",
        "The Weather Company",
    ),
    "KXHIGHTATL": VenueStation(
        "KXHIGHTATL",
        "Atlanta",
        "CLIATL",
        "KATL",
        "Atlanta, Hartsfield - Jackson Atlanta International Airport",
        33.64028,
        -84.42694,
        "America/New_York",
        "The Weather Company",
    ),
    "KXHIGHTBOS": VenueStation(
        "KXHIGHTBOS",
        "Boston",
        "CLIBOS",
        "KBOS",
        "Boston, Logan International Airport",
        42.36056,
        -71.01056,
        "America/New_York",
        "The Weather Company",
    ),
    "KXHIGHTDAL": VenueStation(
        "KXHIGHTDAL",
        "Dallas",
        "CLIDFW",
        "KDFW",
        "Dallas/Fort Worth International Airport",
        32.89743,
        -97.02196,
        "America/Chicago",
        "The Weather Company",
    ),
    "KXHIGHTDC": VenueStation(
        "KXHIGHTDC",
        "Washington DC",
        "CLIDCA",
        "KDCA",
        "Washington/Reagan National Airport, DC",
        38.84833,
        -77.03417,
        "America/New_York",
        "The Weather Company",
    ),
    "KXHIGHTEWR": VenueStation(
        "KXHIGHTEWR",
        "Newark",
        "CLIEWR",
        "KEWR",
        "Newark, Newark International Airport",
        40.6825,
        -74.16944,
        "America/New_York",
        "The Weather Company",
        deferred=True,
        deferred_reason=_THIN,
    ),
    "KXHIGHTHOU": VenueStation(
        "KXHIGHTHOU",
        "Houston",
        "CLIHOU",
        "KHOU",
        "Houston, Houston Hobby Airport",
        29.6375,
        -95.2825,
        "America/Chicago",
        "The Weather Company",
    ),
    "KXHIGHTLV": VenueStation(
        "KXHIGHTLV",
        "Las Vegas",
        "CLILAS",
        "KLAS",
        "Harry Reid International Airport",
        36.07188,
        -115.1634,
        "America/Los_Angeles",
        "The Weather Company",
    ),
    "KXHIGHTMIN": VenueStation(
        "KXHIGHTMIN",
        "Minneapolis",
        "CLIMSP",
        "KMSP",
        "Minneapolis, Minneapolis-St. Paul International Airport",
        44.88306,
        -93.22889,
        "America/Chicago",
        "The Weather Company",
    ),
    "KXHIGHTNOLA": VenueStation(
        "KXHIGHTNOLA",
        "New Orleans",
        "CLIMSY",
        "KMSY",
        "New Orleans, New Orleans International Airport",
        29.99278,
        -90.25083,
        "America/Chicago",
        "The Weather Company",
    ),
    "KXHIGHTOKC": VenueStation(
        "KXHIGHTOKC",
        "Oklahoma City",
        "CLIOKC",
        "KOKC",
        "Oklahoma City, Will Rogers World Airport",
        35.38861,
        -97.60028,
        "America/Chicago",
        "The Weather Company",
    ),
    "KXHIGHTPHX": VenueStation(
        "KXHIGHTPHX",
        "Phoenix",
        "CLIPHX",
        "KPHX",
        "Phoenix, Phoenix Sky Harbor International Airport",
        33.427799,
        -112.003465,
        "America/Phoenix",
        "The Weather Company",
    ),
    "KXHIGHTSAN": VenueStation(
        "KXHIGHTSAN",
        "San Diego",
        "CLISAN",
        "KSAN",
        "San Diego International Airport",
        32.73361,
        -117.18306,
        "America/Los_Angeles",
        "The Weather Company",
        deferred=True,
        deferred_reason=_THIN,
    ),
    "KXHIGHTSATX": VenueStation(
        "KXHIGHTSATX",
        "San Antonio",
        "CLISAT",
        "KSAT",
        "San Antonio, San Antonio International Airport",
        29.53278,
        -98.46361,
        "America/Chicago",
        "The Weather Company",
    ),
    "KXHIGHTSDF": VenueStation(
        "KXHIGHTSDF",
        "Louisville",
        "CLISDF",
        "KSDF",
        "Louisville Muhammad Ali International Airport",
        38.17406,
        -85.7365,
        "America/Kentucky/Louisville",
        "The Weather Company",
        deferred=True,
        deferred_reason=_THIN,
    ),
    "KXHIGHTSEA": VenueStation(
        "KXHIGHTSEA",
        "Seattle",
        "CLISEA",
        "KSEA",
        "Seattle, Seattle-Tacoma International Airport",
        47.44472,
        -122.31361,
        "America/Los_Angeles",
        "The Weather Company",
    ),
    "KXHIGHTSFO": VenueStation(
        "KXHIGHTSFO",
        "San Francisco",
        "CLISFO",
        "KSFO",
        "San Francisco, San Francisco International Airport",
        37.61961,
        -122.36558,
        "America/Los_Angeles",
        "The Weather Company",
    ),
    "KXHIGHTTTN": VenueStation(
        "KXHIGHTTTN",
        "Trenton",
        "CLITTN",
        "KTTN",
        "Trenton-Mercer Airport",
        40.27639,
        -74.81639,
        "America/New_York",
        "The Weather Company",
        deferred=True,
        deferred_reason=_THIN,
    ),
}

_STATION = re.compile(r"recorded at (?P<city>.+?) \((?P<cli>CLI[A-Z]{3})\)")
_SOURCE = re.compile(r"according to (?P<source>[^,.]+)")


def parse_rules(rules_primary: str | None) -> tuple[str, str, str] | None:
    """``(city, CLI code, source)`` from a market's ``rules_primary``, or None.

    Reads only the station and the source. The day and the strike (which roll with every
    market) are not part of the result, so two markets of one series parse the same.
    """
    if not rules_primary:
        return None
    station = _STATION.search(rules_primary)
    source = _SOURCE.search(rules_primary)
    if station is None or source is None:
        return None
    return station.group("city"), station.group("cli"), source.group("source").strip()


def load_snapshot() -> dict[str, Any]:
    """The committed venue snapshot (read-only)."""
    with SNAPSHOT_PATH.open(encoding="utf-8") as fh:
        snapshot: dict[str, Any] = json.load(fh)
    return snapshot


def _module_name(path: Path, src_root: Path) -> str:
    return ".".join(path.relative_to(src_root).with_suffix("").parts)


def _imports_table(tree: ast.AST, module: str, is_package: bool) -> bool:
    package = module if is_package else module.rpartition(".")[0]
    parent, _, leaf = TABLE_MODULE.rpartition(".")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(
                a.name == TABLE_MODULE or a.name.startswith(TABLE_MODULE + ".") for a in node.names
            ):
                return True
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")
                anchor = anchor[: len(anchor) - (node.level - 1)]
                base = ".".join([*anchor, *([node.module] if node.module else [])])
            if base == TABLE_MODULE or base.startswith(TABLE_MODULE + "."):
                return True
            if base == parent and any(a.name == leaf for a in node.names):
                return True
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            arg = node.args[0]
            if (
                name in ("import_module", "__import__")
                and isinstance(arg, ast.Constant)
                and arg.value == TABLE_MODULE
            ):
                return True
    return False


def importers_of_table(src_root: Path) -> set[str]:
    """Every module under ``src_root/sibyl`` that imports this table, as ``sibyl/...py``.

    The freeze test's scanner. It sees ``import``, ``from ... import`` (absolute and
    relative) and ``importlib.import_module`` / ``__import__`` with the module's name.
    """
    found: set[str] = set()
    for path in sorted((src_root / "sibyl").rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        module = _module_name(path, src_root)
        is_package = path.name == "__init__.py"
        if is_package:
            module = module.rpartition(".")[0]
        if _imports_table(tree, module, is_package):
            found.add(path.relative_to(src_root).as_posix())
    return found
