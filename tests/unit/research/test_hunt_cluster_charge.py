"""A weather charge records the cluster partition its packet was cut with (tau 2026-10-23).

The look reader stamps ``cluster_key`` at look time from the partition the CHARGE row
names (``reason_detail.cluster_partition``: name, map file, map sha256), so freeze copies
it from the card (the packet data card's ``cluster_partition`` block) after re-reading the
committed map: a card whose map changed since its packet refuses before any charge. A
charge is irrevocable, so a weather freeze also refuses a card naming no partition (its
look could only refuse) and any partition but the pre-committed
:data:`hunt_clusters.FREEZE_PARTITION`. Other domains are unchanged.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from sibyl.research import hunt
from sibyl.research import hunt_clusters as hk
from sibyl.research.hunt import SpecRefused
from unit.research.test_hunt import (
    CARD,
    REG,
    _Db,
    _freeze,
    _nfl_db,
    _nfl_spec,
    _set_clock,
    no_sd_guard,
)

NO_PARTITION = {k: v for k, v in CARD.items() if k != "cluster_partition"}


@pytest.fixture(autouse=True)
def _clock_and_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_clock(monkeypatch, REG)
    no_sd_guard(monkeypatch)


@pytest.fixture()
def calibrated(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)


def _ledger_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    reads: list[str] = []
    real = hunt._read_ledger
    monkeypatch.setattr(hunt, "_read_ledger", lambda cur, d: reads.append(d) or real(cur, d))
    return reads


def test_the_freeze_partition_is_the_pre_committed_nws() -> None:
    assert hk.FREEZE_PARTITION == "nws" and hk.FREEZE_PARTITION in hk.PARTITIONS


def test_the_shared_weather_card_carries_the_nws_block() -> None:
    assert CARD["cluster_partition"] == hk.load("nws").card()


def test_a_weather_freeze_records_the_cards_nws_partition(calibrated: None) -> None:
    p = hk.load("nws")
    db = _Db()
    _freeze(db, card={**NO_PARTITION, "cluster_partition": p.card()})
    (charge,) = db.hunt
    rec = json.loads(charge["reason_detail"])["cluster_partition"]
    assert rec == {"name": "nws", "file": p.file, "sha256": p.sha256}
    assert hk.from_record(rec) == p  # what the look reader re-reads


@pytest.mark.parametrize("name", [n for n in hk.PARTITIONS if n != hk.FREEZE_PARTITION])
def test_a_weather_freeze_refuses_a_sensitivity_partition(
    calibrated: None, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """census / event are respec sensitivity reads only, never a charge's unit."""
    reads = _ledger_reads(monkeypatch)
    db = _Db()
    with pytest.raises(SpecRefused, match=f"{name}.*{hk.FREEZE_PARTITION}"):
        _freeze(db, card={**NO_PARTITION, "cluster_partition": hk.load(name).card()})
    assert db.hunt == [] and reads == []


@pytest.mark.parametrize("kind", ["validate", "forward"])
def test_a_weather_freeze_refuses_a_card_naming_no_partition(
    calibrated: None, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    reads = _ledger_reads(monkeypatch)
    db = _Db()
    from unit.research.test_hunt import FWD_CARD

    card = NO_PARTITION if kind == "validate" else {
        k: v for k, v in FWD_CARD.items() if k != "cluster_partition"
    }  # fmt: skip
    with pytest.raises(SpecRefused, match="no cluster_partition"):
        _freeze(db, card=card, kind=kind)
    assert db.hunt == [] and reads == []


@pytest.mark.parametrize(
    "over",
    [{"sha256": "0" * 64}, {"file": "census_divisions.json"}, {"name": "zip3"}, {"name": None}],
)
def test_a_weather_freeze_refuses_a_partition_that_is_not_the_committed_map(
    calibrated: None, monkeypatch: pytest.MonkeyPatch, over: dict[str, Any]
) -> None:
    reads = _ledger_reads(monkeypatch)
    db = _Db()
    card = {**NO_PARTITION, "cluster_partition": {**hk.load("nws").card(), **over}}
    with pytest.raises(SpecRefused, match="cluster_partition"):
        _freeze(db, card=card)
    assert db.hunt == [] and reads == []


@pytest.mark.parametrize(
    "block", [None, "census", "event", "nws", {"name": "zip3"}], ids=lambda b: str(b)
)
def test_a_non_weather_freeze_is_unchanged_by_any_partition_block(
    calibrated: None, block: Any
) -> None:
    """NFL charges as before #2680: no refusal and nothing recorded, whatever the card says."""
    card = dict(NO_PARTITION)
    if isinstance(block, str):
        card["cluster_partition"] = hk.load(block).card()
    elif block is not None:
        card["cluster_partition"] = block
    db = _nfl_db()
    _freeze(db, spec=_nfl_spec(), card=card)
    (charge,) = db.hunt
    assert "cluster_partition" not in json.loads(charge["reason_detail"])
