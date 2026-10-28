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


# ── weather stays byte-identical (crypto plan step 4 added a partition beside it) ──────────

#: The weather maps' sha256 and the sha256 of each weather card's canonical JSON, as they
#: were on origin/main 2260dbcf1 before crypto_block existed. A weather charge records the
#: map sha256 and a look re-reads it, so any change here would refuse every open weather
#: window; only an explicit weather map change may move these.
WEATHER_PINS = {
    "nws": ("fe0d96cdb0c7b1745a46949d60ba25622370dd5e6e0b18fa44e56b7e5b032146",
            "926e48eafa86b37830e7076833aed4a3881744b658cfae9d93f0876eeceafc42"),
    "census": ("2ccfa970af60e48d316a27e5053b1740e6d8de80049c26e2b5e033663637f66b",
               "5ed197edb46778920bc11f679381fa0146f37207f00f7acd53de3904d261c492"),
    "event": (None, "02a0a99cefb72e01fd59d01e9c26c8a621b3427daaf19bfc3a42a4f715d811d1"),
}  # fmt: skip


@pytest.mark.parametrize("name", sorted(WEATHER_PINS))
def test_the_weather_maps_and_cards_are_pinned(name: str) -> None:
    part = hk.load(name)
    card = json.dumps(part.card(), sort_keys=True).encode()
    assert (part.sha256, hashlib.sha256(card).hexdigest()) == WEATHER_PINS[name]
    assert part.block_h is None and "block_h" not in part.card()


def test_the_domains_partitions() -> None:
    assert hk.DOMAIN_PARTITIONS == {"weather": ("nws", "census", "event"),
                                    "crypto": ("crypto_block",)}  # fmt: skip
    assert hk.ALL_PARTITIONS == ("nws", "census", "event", "crypto_block")


# ── crypto_block ────────────────────────────────────────────────────────────────────────

CROW = {"event_ticker": "KXBTC-26JUN1514", "series": "KXBTC",
        "close_ts": "2026-06-15T18:00:00Z"}  # fmt: skip  # 14:00 EDT


def _block(tmp_path: Path, block_h: Any) -> hk.Partition:
    doc = json.loads((hk.MAP_DIR / "crypto_blocks.json").read_text(encoding="utf-8"))
    (tmp_path / "crypto_blocks.json").write_text(json.dumps({**doc, "block_h": block_h}))
    return hk.load("crypto_block", tmp_path)


def test_the_committed_crypto_map_is_an_uncertified_24h_placeholder() -> None:
    part = hk.load("crypto_block")
    assert part.groups == {"KXBTC": "crypto", "KXETH": "crypto"}
    assert (part.block_h, part.certified) == (24, False)  # until a CERTIFIED rho report
    assert part.key(CROW) == "2026-06-15|crypto|B0"
    card = part.card()
    assert card["block_h"] == 24 and card["certified"] is False
    assert card["kappa"] is None and card["de_ub"] is None and part.variance_inflation is None
    assert card["file"] == "crypto_blocks.json"
    file = hk.MAP_DIR / "crypto_blocks.json"
    assert card["sha256"] == hashlib.sha256(file.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    ("block_h", "close_ts", "key"),
    [
        (4, "2026-06-15T18:00:00Z", "2026-06-15|crypto|B3"),  # 14:00 EDT
        (4, "2026-06-15T16:00:00Z", "2026-06-15|crypto|B3"),  # 12:00 EDT
        (4, "2026-06-15T15:00:00Z", "2026-06-15|crypto|B2"),  # 11:00 EDT
        (4, "2026-06-15T14:00:00-04:00", "2026-06-15|crypto|B3"),  # an offset, not Z
        # the ET date of the close, not the UTC date: 02:00Z on the 16th is 22:00 EDT the 15th
        (4, "2026-06-16T02:00:00Z", "2026-06-15|crypto|B5"),
        # the midnight close is hour 0 of its own ET date
        (4, "2026-06-16T04:00:00Z", "2026-06-16|crypto|B0"),
        # winter (EST, UTC-5): 14:00Z is 09:00 EST
        (2, "2026-01-15T14:00:00Z", "2026-01-15|crypto|B4"),
        (24, "2026-06-16T03:59:00Z", "2026-06-15|crypto|B0"),
    ],
)
def test_the_crypto_key_is_the_et_block_of_the_venue_close(
    tmp_path: Path, block_h: int, close_ts: str, key: str
) -> None:
    part = _block(tmp_path, block_h)
    assert part.key({**CROW, "close_ts": close_ts}) == key
    eth = {**CROW, "series": "KXETH", "event_ticker": "KXETH-26JUN1514", "close_ts": close_ts}
    assert part.key(eth) == key  # BTC and ETH pooled


def test_the_crypto_key_reads_an_aware_datetime(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    part = _block(tmp_path, 6)
    assert part.key({**CROW, "close_ts": datetime(2026, 6, 15, 18, tzinfo=UTC)}) == (
        "2026-06-15|crypto|B2"
    )


def test_the_fall_back_hour_keys_both_closes_into_one_block(tmp_path: Path) -> None:
    """2026-11-01: 01:00 EDT (05:00Z) and 01:00 EST (06:00Z) are both ET hour 1."""
    part = _block(tmp_path, 2)
    a = part.key({**CROW, "close_ts": "2026-11-01T05:00:00Z"})
    b = part.key({**CROW, "close_ts": "2026-11-01T06:00:00Z"})
    assert a == b == "2026-11-01|crypto|B0"


@pytest.mark.parametrize(
    ("over", "needle"),
    [
        ({"close_ts": None}, "no aware close_ts"),
        ({"close_ts": ""}, "no aware close_ts"),
        ({"close_ts": "2026-06-15T18:00:00"}, "no aware close_ts"),  # naive: a guessed zone
        ({"close_ts": "yesterday"}, "no aware close_ts"),
        ({"close_ts": 1781546400}, "no aware close_ts"),
        ({"series": "KXSOL"}, "not in the"),
        ({"series": "KXHIGHNY"}, "not in the"),
    ],
)
def test_a_crypto_key_never_guesses(over: dict[str, Any], needle: str) -> None:
    with pytest.raises(hk.ClusterKeyError, match=needle):
        hk.load("crypto_block").key({**CROW, **over})


def test_a_crypto_key_ignores_the_ticker_and_any_target_date() -> None:
    part = hk.load("crypto_block")
    row = {**CROW, "event_ticker": "KXBTC-99DEC3101", "target_date": "1999-12-31"}
    assert part.key(row) == part.key(CROW)


@pytest.mark.parametrize("block_h", [1, 5, 7, 0, 48, -4, "4", 4.0, True, None])
def test_the_block_map_refuses_an_ineligible_block_length(tmp_path: Path, block_h: Any) -> None:
    with pytest.raises(hk.ClusterKeyError, match="block_h"):
        _block(tmp_path, block_h)


@pytest.mark.parametrize("block_h", list(hk.ELIGIBLE_BLOCK_H))
def test_every_eligible_block_length_loads_and_divides_the_day(
    tmp_path: Path, block_h: int
) -> None:
    assert _block(tmp_path, block_h).block_h == block_h and 24 % block_h == 0


def test_a_changed_block_length_is_a_changed_map(tmp_path: Path) -> None:
    rec = hk.record(hk.load("crypto_block"))
    _block(tmp_path, 4)
    with pytest.raises(hk.ClusterMapChanged):
        hk.from_record(rec, tmp_path)


@pytest.mark.parametrize("certified", [None, "false", 0, 1, "true"])
def test_the_block_map_refuses_a_certified_flag_that_is_not_a_bool(
    tmp_path: Path, certified: Any
) -> None:
    doc = json.loads((hk.MAP_DIR / "crypto_blocks.json").read_text(encoding="utf-8"))
    body = {k: v for k, v in doc.items() if k != "certified"}
    if certified is not None:
        body["certified"] = certified
    (tmp_path / "crypto_blocks.json").write_text(json.dumps(body))
    with pytest.raises(hk.ClusterKeyError, match="certified"):
        hk.load("crypto_block", tmp_path)


def test_a_weather_partition_carries_no_certified_flag() -> None:
    for name in hk.PARTITIONS:
        assert hk.load(name).certified is None and "certified" not in hk.load(name).card()


def _map(tmp_path: Path, **over: Any) -> hk.Partition:
    doc = json.loads((hk.MAP_DIR / "crypto_blocks.json").read_text(encoding="utf-8"))
    (tmp_path / "crypto_blocks.json").write_text(json.dumps({**doc, **over}))
    return hk.load("crypto_block", tmp_path)


@pytest.mark.parametrize(("kappa", "de_ub"), [(1.0, 1.0), (2.0, 1.2), (1, 1), (1.37, 1.18)])
def test_a_certified_map_pins_kappa_and_de_ub_in_range(
    tmp_path: Path, kappa: float, de_ub: float
) -> None:
    p = _map(tmp_path, certified=True, kappa=kappa, de_ub=de_ub)
    assert (p.kappa, p.de_ub) == (kappa, de_ub)
    assert p.variance_inflation == pytest.approx(kappa * de_ub)
    assert p.card()["kappa"] == kappa and p.card()["de_ub"] == de_ub


@pytest.mark.parametrize(
    "over",
    [
        {"certified": True, "kappa": None, "de_ub": 1.1},
        {"certified": True, "kappa": 1.5, "de_ub": None},
        {"certified": True, "kappa": 0.99, "de_ub": 1.1},  # below the floor
        {"certified": True, "kappa": 2.01, "de_ub": 1.1},  # above the cap
        {"certified": True, "kappa": 1.5, "de_ub": 0.99},
        {"certified": True, "kappa": 1.5, "de_ub": 1.21},
        {"certified": True, "kappa": "1.5", "de_ub": 1.1},
        {"certified": True, "kappa": True, "de_ub": 1.1},
        {"certified": False, "kappa": 1.5, "de_ub": None},  # uncertified pins nothing
        {"certified": False, "kappa": None, "de_ub": 1.1},
    ],
)
def test_the_map_refuses_kappa_or_de_ub_out_of_place(tmp_path: Path, over: dict[str, Any]) -> None:
    with pytest.raises(hk.ClusterKeyError, match="kappa|de_ub"):
        _map(tmp_path, **over)


def test_the_inflation_wiring() -> None:
    """n_eff = n / (κ · DE_ub); SE x √(κ · DE_ub): the stubs the next PR consumes."""
    inflation = hk.variance_inflation(1.5, 1.2)
    assert inflation == pytest.approx(1.8)
    assert hk.effective_clusters(90, inflation) == pytest.approx(50.0)
    assert hk.inflated_se(2.0, inflation) == pytest.approx(2.0 * 1.8**0.5)
    assert hk.variance_inflation(1.0, 1.0) == 1.0 and hk.effective_clusters(50, 1.0) == 50
    for bad in ((0.9, 1.0), (1.0, 0.9)):
        with pytest.raises(ValueError):
            hk.variance_inflation(*bad)
    with pytest.raises(ValueError):
        hk.effective_clusters(50, 0.9)
    with pytest.raises(ValueError):
        hk.inflated_se(1.0, 0.9)
