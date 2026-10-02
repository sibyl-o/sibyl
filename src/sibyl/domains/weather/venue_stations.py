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
``test_venue_stations_freeze.py`` fails if any file under ``src/sibyl``, ``scripts/`` or
``tools/`` other than this module and the R4 probe imports it. The scanner is a tripwire
against an ACCIDENTAL consumer, not a security boundary: it reads literal module names, so
a computed string, ``spec_from_file_location`` or ``exec`` is out of its scope.

Four series are listed but thin (median event volume below about 13k contracts, worst leg
spread 10-18c; brief A, 2026-09-30). They are in the table, flagged ``deferred``, because
a table of what the venue settles must not omit what it lists.
"""

from __future__ import annotations

import ast
import json
import re
import unicodedata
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

#: Typography that changes no word (#2397 round 3): curly apostrophes and quotes fold to
#: their ASCII forms, and invisible format characters (Unicode category Cf, e.g. a
#: zero-width space) are dropped.
_TYPOGRAPHY = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u02bc": "'", "\u201c": '"', "\u201d": '"'}
)


def normalise_rules_text(text: str) -> str:
    """``rules_primary`` with its SPELLING normalised and every word kept: Unicode NFC,
    curly quotes and apostrophes folded, invisible format characters dropped, and every
    run of whitespace (a no-break space included) one space, trimmed. Both halves of the
    venue-rules check read text through this, so they agree on what is a change."""
    folded = unicodedata.normalize("NFC", text).translate(_TYPOGRAPHY)
    visible = "".join(c for c in folded if unicodedata.category(c) != "Cf")
    return " ".join(visible.split())


#: The venue has spelled the station both ways: "Chicago(CLIMDW)" on the first TWC-era
#: event (26AUG14) and "Chicago (CLIMDW)" since. Both are the same station (#2397).
_STATION = re.compile(r"recorded at (?P<city>.+?) ?\((?P<cli>CLI[A-Z]{3})\)")
_SOURCE = re.compile(r"according to (?P<source>[^,.]+)")


def parse_rules(rules_primary: str | None) -> tuple[str, str, str] | None:
    """``(city, CLI code, source)`` from a market's ``rules_primary``, or None.

    Reads only the station and the source. The day and the strike (which roll with every
    market) are not part of the result, so two markets of one series parse the same.
    """
    if not rules_primary:
        return None
    rules_primary = normalise_rules_text(rules_primary)
    station = _STATION.search(rules_primary)
    source = _SOURCE.search(rules_primary)
    if station is None or source is None:
        return None
    return station.group("city"), station.group("cli"), source.group("source").strip()


#: The two phrases of ``rules_primary`` that roll with every market: the day ("for Oct 1,
#: 2026") and the strike ("between 69-70", "less than 76", "greater than 83", before the °).
_DAY = re.compile(r"\bfor [A-Z][a-z]{2,8} \d{1,2}, \d{4}\b")
_NUM = r"-?\d+(?:\.\d+)?"
_STRIKE = re.compile(rf"\b(?:between {_NUM}-{_NUM}|less than {_NUM}|greater than {_NUM})(?=°)")


def rules_template(rules_primary: str | None) -> str | None:
    """``rules_primary`` with its day and strike masked, or None.

    Every other word is kept: "maximum", "°", "fahrenheit", the station, the source, the
    resolution. Every leg of a series' ladder therefore shares one template, and a change
    to what the market settles on ("maximum" to "average", fahrenheit to celsius) does not.
    """
    if not rules_primary:
        return None
    text = normalise_rules_text(rules_primary)
    return _STRIKE.sub("<STRIKE>", _DAY.sub("for <DAY>", text))


_STRIKE_PARTS = re.compile(
    rf"\b(?:between (?P<a>{_NUM})-(?P<b>{_NUM})"
    rf"|less than (?P<c>{_NUM})"
    rf"|greater than (?P<f>{_NUM}))(?=°)"
)
#: The strike fields each venue strike_type is defined by.
_STRIKE_FIELDS = {
    "between": ("floor_strike", "cap_strike"),
    "less": ("cap_strike",),
    "greater": ("floor_strike",),
}


def strike_phrase(rules_primary: str | None) -> tuple[str, float | None, float | None] | None:
    """``(strike_type, floor, cap)`` as the rules TEXT states it, or None if it states none.

    "between a-b" is ``("between", a, b)``; "less than c" is ``("less", None, c)``;
    "greater than f" is ``("greater", f, None)``: the venue's own strike_type names and the
    floor_strike / cap_strike each one uses (all 10,560 archived TRAIN legs agree).
    """
    m = _STRIKE_PARTS.search(rules_primary or "")
    if m is None:
        return None
    if m["a"] is not None:
        return "between", float(m["a"]), float(m["b"])
    if m["c"] is not None:
        return "less", None, float(m["c"])
    return "greater", float(m["f"]), None


def strike_agrees(market: dict[str, Any]) -> bool | None:
    """Does a leg's strike TEXT say what its structured strike fields say?

    ADR-031's T-letter class: the template masks the strike phrase so legs can be compared,
    so the phrase must be checked against the market's own ``strike_type`` /
    ``floor_strike`` / ``cap_strike`` instead. False on any disagreement, a direction first.
    None when the text states no strike, the market has no strike_type, or the type agrees
    but a field it needs is missing.
    """
    phrase = strike_phrase(market.get("rules_primary"))
    got = market.get("strike_type")
    if phrase is None or not isinstance(got, str):
        return None
    kind, floor, cap = phrase
    if got != kind:
        return False
    needed = _STRIKE_FIELDS[kind]
    if any(not isinstance(market.get(k), int | float) for k in needed):
        return None
    want = {"floor_strike": floor, "cap_strike": cap}
    return all(float(market[k]) == want[k] for k in needed)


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
    loaders = _loader_names(tree)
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
        elif isinstance(node, ast.Call) and _call_imports_table(node, loaders, parent, leaf):
            return True
    return False


def _literal(node: ast.AST | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _argument(call: ast.Call, position: int, keyword: str) -> ast.AST | None:
    if len(call.args) > position:
        return call.args[position]
    return next((k.value for k in call.keywords if k.arg == keyword), None)


def _loader_names(tree: ast.AST) -> set[str]:
    """``import_module``, ``__import__`` and any local alias of importlib's import_module."""
    names = {"import_module", "__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "importlib":
            names |= {a.asname or a.name for a in node.names if a.name == "import_module"}
    return names


def _call_imports_table(call: ast.Call, loaders: set[str], parent: str, leaf: str) -> bool:
    """A literal ``import_module(...)`` / ``__import__(...)`` naming this table."""
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    if name not in loaders:
        return False
    target = _literal(_argument(call, 0, "name"))
    if target is None:
        return False
    if name == "__import__":
        fromlist = _argument(call, 3, "fromlist")
        wanted = (
            {_literal(e) for e in fromlist.elts}
            if isinstance(fromlist, ast.List | ast.Tuple)
            else set()
        )
        return (
            target == TABLE_MODULE
            or target.startswith(TABLE_MODULE + ".")
            or (target == parent and leaf in wanted)
        )
    if target.startswith("."):  # import_module(".venue_stations", "sibyl.domains.weather")
        package = _literal(_argument(call, 1, "package"))
        if package is None:
            return False
        rest = target.lstrip(".")
        anchor = package.split(".")
        anchor = anchor[: len(anchor) - (len(target) - len(rest) - 1)]
        target = ".".join([*anchor, *([rest] if rest else [])])
    return target == TABLE_MODULE or target.startswith(TABLE_MODULE + ".")


#: Where a consumer could live, relative to the repository root.
_SCANNED = ("src/sibyl", "scripts", "tools")
_SKIPPED_DIRS = {"site-packages", "node_modules", "__pycache__"}


def importers_of_table(repo_root: Path) -> set[str]:
    """Every file that imports this table, as a repo-relative path.

    The freeze test's scanner, over ``src/sibyl``, ``scripts/`` and ``tools/``. It sees
    ``import``, ``from ... import`` (absolute and relative), ``importlib.import_module``
    (absolute, relative with a package, aliased, by keyword) and ``__import__`` (with or
    without ``fromlist``), each with a LITERAL module name. A tripwire against an
    accidental consumer, not a security boundary: computed names are out of scope.
    """
    found: set[str] = set()
    src = repo_root / "src"
    for top in _SCANNED:
        base = repo_root / top
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            parts = path.relative_to(base).parts
            if any(p.startswith(".") or p in _SKIPPED_DIRS for p in parts):
                continue
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"))
            except (SyntaxError, ValueError):
                continue
            if top.startswith("src/"):
                module = _module_name(path, src)
                is_package = path.name == "__init__.py"
                if is_package:
                    module = module.rpartition(".")[0]
            else:
                module, is_package = "", False  # a script is not a module of the sibyl package
            if _imports_table(tree, module, is_package):
                found.add(path.relative_to(repo_root).as_posix())
    return found
