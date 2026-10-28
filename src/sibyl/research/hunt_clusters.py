"""The weather hunt's cluster key (tau 2026-10-23, dro's ruling "try all three").

A weather quote row's ``cluster_key`` is the statistical unit every downstream count uses:
:func:`hunt_weather.build_view` makes it each decision's ``cluster``, so the population
gate, R_train's cluster bootstrap, the power floor's TRAIN cluster sizes and the calendar
all count it. A spec's kill query counts it too (``n_units = COUNT(DISTINCT cluster_key)``).

Three partitions, one stamp:

* ``event``: ``cluster_key = event_ticker`` (one series on one climate date; no map).
* ``nws`` / ``census``: ``cluster_key = '<target_date>|<group>'``, the series' group read
  from a COMMITTED map (``hunt_cluster_maps/*.json``: series -> group, plus the rule and
  its source). Cities in one group on one date are one cluster.

The map's sha256 goes on the data card, so a packet names the exact partition it was cut
with. A series the map does not name, or a row without a ``target_date``, refuses: a
missing group is never its own cluster. A weather charge records that partition
(:func:`record`), and a look re-reads it with :func:`from_record`, which refuses unless the
committed map is still the recorded file with the recorded sha256.

Crypto (KXBTC / KXETH hourly brackets, crypto hunt plan §2 / §8 A2) has ONE partition,
``crypto_block``: ``cluster_key = '<ET date of close_ts>|<group>|B<floor(ET hour of close_ts /
block_h)>'``, blocks aligned to ET midnight, the ET hour read off the venue ``close_ts`` (an
aware timestamp; a naive one refuses), never off the ticker. Its committed map
(``crypto_blocks.json``) holds the series -> group map (BTC and ETH pooled) AND ``block_h``,
so the map's sha256 pins the block length L. L is the pre-registered rho script's L*
(``scripts/hunt/crypto_block_rho.py``) once TRAIN certifies one. The map also says whether
it is: ``certified`` (a required bool). Until a CERTIFIED report is committed it is
``certified: false`` with ``block_h`` 24 as a PLACEHOLDER, not a fallback (tau's #2739 review:
no L certifies under cross-day dependence, 24 included), and a crypto charge under it refuses
(``hunt._cluster_detail``). A certified map also pins ``kappa``, the cross-day variance
multiplier κ the rho script measured (in [:data:`KAPPA_FLOOR`, :data:`KAPPA_CAP`]; null while
uncertified) and ``de_ub``, the design effect's upper bound at L* (in [:data:`DE_UB_FLOOR`,
:data:`DE_UB_CAP`]): a crypto charge counts ``n_eff = n_clusters / (κ · DE_ub)`` against the
cluster floor (:func:`effective_clusters`) and inflates its SE by ``√(κ · DE_ub)``
(:func:`inflated_se`); :func:`variance_inflation` is that product. ``block_h`` must divide
24 and lie in :data:`ELIGIBLE_BLOCK_H` (L=1 is not eligible).

Each domain has its own partitions (:data:`DOMAIN_PARTITIONS`) and its own pre-committed
freeze partition (:data:`FREEZE_PARTITIONS`); :data:`PARTITIONS` stays weather's three.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sibyl.civil import Basis, civil_day

MAP_DIR = Path(__file__).resolve().parent / "hunt_cluster_maps"
#: partition name -> its map file (None: ``event`` needs no map)
MAP_FILES: dict[str, str | None] = {
    "nws": "nws_regions.json",
    "census": "census_divisions.json",
    "event": None,
    "crypto_block": "crypto_blocks.json",
}
ALL_PARTITIONS = tuple(MAP_FILES)
#: Each domain's partitions: weather's three (dro's ruling "try all three") and crypto's one.
DOMAIN_PARTITIONS: dict[str, tuple[str, ...]] = {
    "weather": ("nws", "census", "event"),
    "crypto": ("crypto_block",),
}
PARTITIONS = DOMAIN_PARTITIONS["weather"]
#: The ONE partition each domain's charge may be cut under: the pre-committed freeze key.
#: Weather: ``nws`` (tau 2026-10-23, dro's ruling "try all three": one generator run on the
#: NWS packet, every spec re-read under the others; census and event are respec sensitivity
#: reads only). Crypto: ``crypto_block`` (plan §2), its only partition.
FREEZE_PARTITIONS: dict[str, str] = {"weather": "nws", "crypto": "crypto_block"}
COLUMN = "cluster_key"
#: The cross-day multiplier κ a certified crypto map may pin (the rho script's floor and cap).
KAPPA_FLOOR = 1.0
KAPPA_CAP = 2.0
#: The design-effect upper bound at L* a certified crypto map may pin (the rho script's DE bound).
DE_UB_FLOOR = 1.0
DE_UB_CAP = 1.2
EVENT_RULE = "cluster_key = event_ticker: one cluster per series per climate date"
#: The block lengths (hours) a ``crypto_block`` map may pin (plan §8 A2; L=1 is not eligible).
ELIGIBLE_BLOCK_H = (2, 3, 4, 6, 8, 12, 24)
ET = ZoneInfo("America/New_York")


class ClusterKeyError(ValueError):
    """A row cannot be given a cluster key honestly (unknown series, no date or event)."""


class ClusterMapChanged(ClusterKeyError):
    """The committed map is not the file / sha256 a charge or card recorded."""


@dataclass(frozen=True)
class Partition:
    name: str
    rule: str
    source: str | None = None
    groups: Mapping[str, str] | None = None  # None: the event partition
    file: str | None = None
    sha256: str | None = None
    block_h: int | None = None  # crypto_block only: the block length L, pinned by the map
    certified: bool | None = None  # crypto_block only: block_h is the rho script's certified L*
    kappa: float | None = None  # crypto_block only: the certified cross-day multiplier κ
    de_ub: float | None = None  # crypto_block only: the design-effect upper bound at L*

    @property
    def variance_inflation(self) -> float | None:
        """``κ · DE_ub`` of a certified crypto map; None otherwise."""
        if self.kappa is None or self.de_ub is None:
            return None
        return variance_inflation(self.kappa, self.de_ub)

    def key(self, row: Mapping[str, Any]) -> str:
        """``row``'s cluster key under this partition."""
        if self.groups is None:
            event = row.get("event_ticker")
            if not isinstance(event, str) or not event:
                raise ClusterKeyError(f"row has no event_ticker: {event!r}")
            return event
        series, day = row.get("series"), row.get("target_date")
        group = self.groups.get(series) if isinstance(series, str) else None
        if group is None:
            raise ClusterKeyError(f"series {series!r} is not in the {self.name} map ({self.file})")
        if self.block_h is not None:
            close = close_et(row.get("close_ts"))
            if close is None:
                raise ClusterKeyError(
                    f"row of {series} has no aware close_ts: {row.get('close_ts')!r}"
                )
            day = civil_day(close, Basis.KALSHI_ET).isoformat()
            return f"{day}|{group}|B{close.hour // self.block_h}"
        if not isinstance(day, str) or not day:
            raise ClusterKeyError(f"row of {series} has no target_date: {day!r}")
        return f"{day}|{group}"

    def card(self) -> dict[str, Any]:
        """The data card's ``cluster_partition`` block."""
        out: dict[str, Any] = {"name": self.name, "column": COLUMN, "rule": self.rule}
        if self.groups is not None:
            out.update(
                file=self.file,
                sha256=self.sha256,
                source=self.source,
                groups=dict(sorted(self.groups.items())),
            )
        if self.block_h is not None:
            out["block_h"] = self.block_h
        if self.certified is not None:
            out["certified"] = self.certified
            out["kappa"] = self.kappa
            out["de_ub"] = self.de_ub
        return out


def close_et(value: Any) -> datetime | None:
    """``value`` (an aware datetime, or an ISO-8601 string with ``Z`` or an offset) in ET;
    None for anything else, a naive timestamp included (its zone would be a guess)."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    return value.astimezone(ET)


def _certified(doc: Mapping[str, Any], file: str) -> bool:
    c = doc.get("certified")
    if type(c) is not bool:
        raise ClusterKeyError(f"{file}: certified {c!r} is not a bool")
    return c


def _pinned(doc: Mapping[str, Any], file: str, key: str, certified: bool,
            lo: float, hi: float) -> float | None:  # fmt: skip
    v = doc.get(key)
    if not certified:
        if v is not None:
            raise ClusterKeyError(f"{file}: an uncertified map pins no {key}, got {v!r}")
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise ClusterKeyError(f"{file}: {key} {v!r} is not in [{lo}, {hi}]")
    return float(v)


def variance_inflation(kappa: float, de_ub: float) -> float:
    """``κ · DE_ub``: the measured cross-day multiplier times the within-day design effect's
    upper bound at L*, both floored at 1 (what a crypto charge is inflated by)."""
    if not (kappa >= KAPPA_FLOOR and de_ub >= DE_UB_FLOOR):
        raise ValueError(f"kappa {kappa!r} / de_ub {de_ub!r} below their floors")
    return kappa * de_ub


def effective_clusters(n_clusters: int, inflation: float) -> float:
    """``n_clusters / (κ · DE_ub)``: what a crypto charge counts against the cluster floor."""
    if not inflation >= 1.0:
        raise ValueError(f"variance inflation {inflation!r} < 1")
    return n_clusters / inflation


def inflated_se(se: float, inflation: float) -> float:
    """A crypto charge's standard error, inflated by ``√(κ · DE_ub)``."""
    if not inflation >= 1.0:
        raise ValueError(f"variance inflation {inflation!r} < 1")
    return se * math.sqrt(inflation)


def _block_h(doc: Mapping[str, Any], file: str) -> int:
    h = doc.get("block_h")
    if type(h) is not int or h not in ELIGIBLE_BLOCK_H:
        raise ClusterKeyError(f"{file}: block_h {h!r} is not one of {ELIGIBLE_BLOCK_H}")
    return h


def load(name: str, map_dir: Path = MAP_DIR) -> Partition:
    """The named partition; a region partition is read from its committed map file."""
    if name not in MAP_FILES:
        raise ClusterKeyError(f"partition {name!r} is not one of {ALL_PARTITIONS}")
    file = MAP_FILES[name]
    if file is None:
        return Partition(name, EVENT_RULE)
    data = (Path(map_dir) / file).read_bytes()
    doc = json.loads(data)
    groups = doc.get("groups")
    if doc.get("partition") != name or not isinstance(groups, dict) or not groups:
        raise ClusterKeyError(f"{file}: not a {name} map")
    if not all(isinstance(k, str) and isinstance(v, str) and v for k, v in groups.items()):
        raise ClusterKeyError(f"{file}: every group must be a non-empty string")
    crypto = name in DOMAIN_PARTITIONS["crypto"]
    certified = _certified(doc, file) if crypto else None
    return Partition(
        name,
        str(doc["rule"]),
        str(doc["source"]),
        groups,
        file,
        hashlib.sha256(data).hexdigest(),
        _block_h(doc, file) if crypto else None,
        certified,
        _pinned(doc, file, "kappa", bool(certified), KAPPA_FLOOR, KAPPA_CAP) if crypto else None,
        _pinned(doc, file, "de_ub", bool(certified), DE_UB_FLOOR, DE_UB_CAP) if crypto else None,
    )


def stamp(rows: Iterable[Mapping[str, Any]], partition: Partition) -> list[dict[str, Any]]:
    """Copies of ``rows``, each with its :data:`COLUMN` under ``partition``."""
    return [{**r, COLUMN: partition.key(r)} for r in rows]


def record(partition: Partition) -> dict[str, Any]:
    """What a charge row records: the partition's name, map file and map sha256."""
    return {"name": partition.name, "file": partition.file, "sha256": partition.sha256}


def from_record(rec: Any, map_dir: Path = MAP_DIR) -> Partition:
    """The partition ``rec`` names (a :func:`record`, or a data card's ``cluster_partition``
    block), loaded from the committed map: :class:`ClusterMapChanged` unless that map is
    the recorded file with the recorded sha256 (``event``: no file, no sha)."""
    if not isinstance(rec, Mapping) or not isinstance(rec.get("name"), str):
        raise ClusterKeyError(f"not a recorded partition: {rec!r}")
    partition = load(rec["name"], map_dir)
    got, want = (partition.file, partition.sha256), (rec.get("file"), rec.get("sha256"))
    if got != want:
        raise ClusterMapChanged(
            f"{rec['name']}: the committed map is {got}, the record names {want}"
        )
    return partition
