"""sibyl.research.hunt_clusters: the weather hunt's cluster key under each partition."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt_clusters as hk
from sibyl.research.weather_v4 import hunt_quotes as hq

ROW = {"event_ticker": "KXHIGHNY-26OCT18", "series": "KXHIGHNY", "target_date": "2026-10-18"}


def test_the_partitions_are_exactly_the_three_dro_ruled() -> None:
    assert hk.PARTITIONS == ("nws", "census", "event")


@pytest.mark.parametrize("name", ["nws", "census"])
def test_each_map_names_every_series_the_venue_snapshot_clocks(name: str) -> None:
    # a series the recorder records and the venue clocks must never be missing a group
    part = hk.load(name)
    assert part.groups is not None
    assert set(part.groups) == set(hq.load_clocks())


def test_the_maps_cut_the_corridors_as_ruled() -> None:
    nws, census = hk.load("nws").groups, hk.load("census").groups
    assert nws is not None and census is not None
    # NWS keeps the Northeast corridor in one region; Census splits it (the stated cost)
    corridor = ("KXHIGHNY", "KXHIGHPHIL", "KXHIGHTBOS", "KXHIGHTDC")
    assert {nws[s] for s in corridor} == {"eastern"}
    assert {census[s] for s in corridor} == {"middle_atlantic", "new_england", "south_atlantic"}
    assert len(set(nws.values())) == 4 and len(set(census.values())) == 9


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("nws", "2026-10-18|eastern"),
        ("census", "2026-10-18|middle_atlantic"),
        ("event", "KXHIGHNY-26OCT18"),
    ],
)
def test_the_key_under_each_partition(name: str, key: str) -> None:
    part = hk.load(name)
    assert part.key(ROW) == key
    assert hk.stamp([ROW], part) == [{**ROW, "cluster_key": key}]


def test_two_cities_in_one_region_on_one_date_are_one_cluster() -> None:
    bos = {"event_ticker": "KXHIGHTBOS-26OCT18", "series": "KXHIGHTBOS",
           "target_date": "2026-10-18"}  # fmt: skip
    nws, census, event = (hk.load(n) for n in hk.PARTITIONS)
    assert nws.key(ROW) == nws.key(bos)
    assert census.key(ROW) != census.key(bos)
    assert event.key(ROW) != event.key(bos)
    assert nws.key(ROW) != nws.key({**ROW, "target_date": "2026-10-19"})


@pytest.mark.parametrize("name", ["nws", "census"])
@pytest.mark.parametrize(
    ("over", "needle"),
    [
        ({"series": "KXHIGHNOWHERE"}, "not in the"),
        ({"series": None}, "not in the"),
        ({"target_date": None}, "no target_date"),
        ({"target_date": ""}, "no target_date"),
    ],
)
def test_a_region_key_never_guesses(name: str, over: dict[str, Any], needle: str) -> None:
    with pytest.raises(hk.ClusterKeyError, match=needle):
        hk.load(name).key({**ROW, **over})


@pytest.mark.parametrize("event", [None, ""])
def test_an_event_key_needs_the_event(event: Any) -> None:
    with pytest.raises(hk.ClusterKeyError, match="no event_ticker"):
        hk.load("event").key({**ROW, "event_ticker": event})


def test_the_card_carries_the_map_sha_and_the_event_card_no_map() -> None:
    nws = hk.load("nws")
    file = hk.MAP_DIR / "nws_regions.json"
    card = nws.card()
    assert card["sha256"] == hashlib.sha256(file.read_bytes()).hexdigest()
    assert card["file"] == "nws_regions.json" and card["column"] == "cluster_key"
    assert card["groups"] == json.loads(file.read_text(encoding="utf-8"))["groups"]
    assert hk.load("event").card() == {"name": "event", "column": "cluster_key",
                                       "rule": hk.EVENT_RULE}  # fmt: skip


def test_an_unknown_partition_or_a_mislabelled_map_refuses(tmp_path: Path) -> None:
    with pytest.raises(hk.ClusterKeyError, match="is not one of"):
        hk.load("state")
    doc = json.loads((hk.MAP_DIR / "nws_regions.json").read_text(encoding="utf-8"))
    (tmp_path / "nws_regions.json").write_text(json.dumps({**doc, "partition": "census"}))
    with pytest.raises(hk.ClusterKeyError, match="not a nws map"):
        hk.load("nws", tmp_path)
    (tmp_path / "nws_regions.json").write_text(json.dumps({**doc, "groups": {"KXHIGHNY": ""}}))
    with pytest.raises(hk.ClusterKeyError, match="non-empty"):
        hk.load("nws", tmp_path)
