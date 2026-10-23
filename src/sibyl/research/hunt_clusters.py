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
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAP_DIR = Path(__file__).resolve().parent / "hunt_cluster_maps"
#: partition name -> its map file (None: ``event`` needs no map)
MAP_FILES: dict[str, str | None] = {
    "nws": "nws_regions.json",
    "census": "census_divisions.json",
    "event": None,
}
PARTITIONS = tuple(MAP_FILES)
#: The ONE partition a weather charge may be cut under: the pre-committed freeze key (tau
#: 2026-10-23, dro's ruling "try all three": one generator run on the NWS packet, every
#: spec re-read under the others). census and event are respec sensitivity reads only.
FREEZE_PARTITION = "nws"
COLUMN = "cluster_key"
EVENT_RULE = "cluster_key = event_ticker: one cluster per series per climate date"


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
        return out


def load(name: str, map_dir: Path = MAP_DIR) -> Partition:
    """The named partition; a region partition is read from its committed map file."""
    if name not in MAP_FILES:
        raise ClusterKeyError(f"partition {name!r} is not one of {PARTITIONS}")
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
    return Partition(
        name,
        str(doc["rule"]),
        str(doc["source"]),
        groups,
        file,
        hashlib.sha256(data).hexdigest(),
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
