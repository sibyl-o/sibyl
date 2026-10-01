"""NBM station text bulletins: NBS (TXN) and NBH (hourly TMP), and the landed cycle.

SOURCES:
- The product: the NBM v5.0 station card, vlab.noaa.gov/web/mdl/nbm-textcard-v5.0 (read
  2026-09-30): "TXN = 18-hour maximum and minimum temperatures, degrees F. Min is between
  00Z-18Z and reported at 12Z ... Max is between 12z(current day)-06Z(next day) and reported
  at 00z(following day)". TXN is in NBS/NBE/NBX/NBP, not NBH; TMP is in NBH.
- The archive: vlab.noaa.gov/web/mdl/nbm-text-archives: ``noaa-nbm-grib2-pds`` on AWS,
  ``blend.YYYYMMDD/HH/text/blend_nb{s,h,e}tx.tHHz``, one file per cycle, every station.
- The layout, from REAL bulletins (2026-07-15, KMDW/KNYC/KPHX; tests/.../fixtures):
  - each station block starts `` KMDW    NBM V5.0 NBS GUIDANCE    7/15/2026  1200 UTC`` and
    ends at a blank line; rows are a 3-letter label then right-aligned 3-character columns;
  - NBS dates its columns by the FHR row (valid = init + FHR) and also prints the UTC hour;
  - NBH has no FHR or date row: column k is valid at init + (k+1) h (13Z starts at 14Z);
  - only a cycle at or before 12Z(D) carries D's max: the 12Z cycle prints it under 00Z(D+1)
    (KMDW 96), the 13Z and 19Z cycles start their TXN row at D+1's min. So for every
    10:00-local cutoff the walk-back lands on the 12Z(D) cycle.
- The landing lag: FALSIFIER_PREREG §1 ("init + 65 min ≤ t_c"). Measured on S3 for the
  2026-07-15 13Z cycle: NBH +64.6 min, NBS +65.85, NBE +67.1 (LastModified); the label-blind
  QA check is LastModified ≤ t_c for every file used.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

LANDING_LAG = timedelta(minutes=65)
_HEADER = re.compile(
    r"^ (?P<station>[A-Z0-9]{4}) +NBM V(?P<version>[\d.]+) (?P<product>NB[A-Z]) GUIDANCE"
    r" +(?P<m>\d{1,2})/(?P<d>\d{1,2})/(?P<y>\d{4}) +(?P<hh>\d{2})00 UTC"
)
_NOT_DATA = {"UTC", "FHR", "DT"}


@dataclass(frozen=True)
class StationBulletin:
    station: str
    product: str
    version: str
    init: datetime
    valid: tuple[datetime, ...]
    rows: dict[str, tuple[int | None, ...]]


@dataclass(frozen=True)
class TxnPick:
    cycle: datetime
    value: int
    depth: int


def station_blocks(text: str, stations: Iterable[str] | None = None) -> dict[str, list[str]]:
    """Each wanted station's block of one bulletin file: its header line to the blank line."""
    wanted = set(stations) if stations is not None else None
    lines = text.splitlines()
    out: dict[str, list[str]] = {}
    i = 0
    while i < len(lines):
        m = _HEADER.match(lines[i])
        if m and (wanted is None or m["station"] in wanted) and m["station"] not in out:
            j = i + 1
            while j < len(lines) and lines[j].strip() and not _HEADER.match(lines[j]):
                j += 1
            out[m["station"]] = lines[i:j]
            i = j
        else:
            i += 1
    return out


def _label(line: str) -> str:
    return line[:5].strip()


def _cell(line: str, end: int) -> int | None:
    text = line[max(0, end - 3) : end].strip()
    try:
        return int(text) if text else None
    except ValueError:
        return None


def parse_block(lines: list[str]) -> StationBulletin:
    """One station block of an NBS or NBH bulletin."""
    m = _HEADER.match(lines[0]) if lines else None
    if m is None:
        raise ValueError("not an NBM station block header")
    product = m["product"]
    if product not in ("NBS", "NBH"):
        raise ValueError(f"{product} is not parsed (NBS and NBH only)")
    init = datetime(int(m["y"]), int(m["m"]), int(m["d"]), int(m["hh"]), tzinfo=UTC)
    by_label = {_label(line): line for line in lines[1:]}
    utc = by_label.get("UTC")
    if utc is None:
        raise ValueError(f"{m['station']} {product}: no UTC row")
    ends = [mm.end() + 4 for mm in re.finditer(r"\d+", utc[4:])]
    hours = [_cell(utc, e) for e in ends]
    if product == "NBS":
        fhr = by_label.get("FHR")
        if fhr is None:
            raise ValueError(f"{m['station']} NBS: no FHR row")
        leads = [_cell(fhr, e) for e in ends]
        if any(x is None for x in leads):
            raise ValueError(f"{m['station']} NBS: an unreadable FHR column")
        valid = tuple(init + timedelta(hours=int(h)) for h in leads if h is not None)
    else:
        valid = tuple(init + timedelta(hours=k + 1) for k in range(len(ends)))
    if [v.hour for v in valid] != hours:
        raise ValueError(f"{m['station']} {product}: the UTC row disagrees with the valid hours")
    rows = {
        label: tuple(_cell(line, e) for e in ends)
        for label, line in by_label.items()
        if label and label not in _NOT_DATA
    }
    return StationBulletin(m["station"], product, m["version"], init, valid, rows)


def txn_max_for_day(nbs: StationBulletin, day: date) -> int | None:
    """D's max TXN (12Z(D)-06Z(D+1)), read from the 00Z(D+1) column, or None."""
    want = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=UTC)
    txn = nbs.rows.get("TXN")
    if txn is None or want not in nbs.valid:
        return None
    return txn[nbs.valid.index(want)]


def nbh_tmp_at(nbh: StationBulletin, when: datetime) -> float | None:
    """NBH TMP linearly interpolated between the two valid hours bracketing ``when``, or None
    if no two do (FALSIFIER_PREREG §2 feature A; before the first or after the last hour)."""
    tmp = nbh.rows.get("TMP")
    if tmp is None or not nbh.valid or when < nbh.valid[0] or when > nbh.valid[-1]:
        return None
    for k, start in enumerate(nbh.valid):
        if when == start:
            exact = tmp[k]
            return float(exact) if exact is not None else None
        end = nbh.valid[k + 1] if k + 1 < len(nbh.valid) else None
        if end is not None and start < when < end:
            a, b = tmp[k], tmp[k + 1]
            if a is None or b is None:
                return None
            frac = (when - start) / (end - start)
            return a + (b - a) * frac
    return None


def landed_cycle(t_c: datetime) -> datetime:
    """The latest hourly cycle with init + LANDING_LAG ≤ t_c."""
    latest = t_c - LANDING_LAG
    return latest.replace(minute=0, second=0, microsecond=0)


def txn_walk_back(
    t_c: datetime,
    day: date,
    fetch: Callable[[datetime], StationBulletin | None],
    max_depth: int = 6,
) -> TxnPick | None:
    """The latest landed NBS cycle that carries D's max TXN, walking back hourly from the
    landed cycle (FALSIFIER_PREREG §2, feature N). ``fetch`` returns None for a cycle that
    is not available."""
    start = landed_cycle(t_c)
    for depth in range(max_depth + 1):
        cycle = start - timedelta(hours=depth)
        bulletin = fetch(cycle)
        if bulletin is None:
            continue
        value = txn_max_for_day(bulletin, day)
        if value is not None:
            return TxnPick(cycle=cycle, value=value, depth=depth)
    return None
