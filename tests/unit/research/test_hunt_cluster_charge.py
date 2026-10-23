"""A weather charge records the cluster partition its packet was cut with (tau 2026-10-23).

The look reader stamps ``cluster_key`` at look time from the partition the CHARGE row
names (``reason_detail.cluster_partition``: name, map file, map sha256), so freeze copies
it from the card (the packet data card's ``cluster_partition`` block) after re-reading the
committed map: a card whose map changed since its packet refuses before any charge.
"""

from __future__ import annotations

import json

import pytest

from sibyl.research import hunt
from sibyl.research import hunt_clusters as hk
from sibyl.research.hunt import SpecRefused
from unit.research.test_hunt import CARD, REG, _Db, _freeze, _set_clock, no_sd_guard


@pytest.fixture(autouse=True)
def _clock_and_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_clock(monkeypatch, REG)
    no_sd_guard(monkeypatch)


@pytest.fixture()
def calibrated(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)


@pytest.mark.parametrize("name", hk.PARTITIONS)
def test_a_freeze_records_the_cards_cluster_partition(calibrated: None, name: str) -> None:
    p = hk.load(name)
    db = _Db()
    _freeze(db, card={**CARD, "cluster_partition": p.card()})
    (charge,) = db.hunt
    rec = json.loads(charge["reason_detail"])["cluster_partition"]
    assert rec == {"name": name, "file": p.file, "sha256": p.sha256}
    assert hk.from_record(rec) == p  # what the look reader re-reads


@pytest.mark.parametrize(
    "over",
    [{"sha256": "0" * 64}, {"file": "census_divisions.json"}, {"name": "zip3"}, {"name": None}],
)
def test_a_freeze_refuses_a_card_whose_partition_is_not_the_committed_map(
    calibrated: None, over: dict[str, object]
) -> None:
    db = _Db()
    card = {**CARD, "cluster_partition": {**hk.load("nws").card(), **over}}
    with pytest.raises(SpecRefused, match="cluster_partition"):
        _freeze(db, card=card)
    assert db.hunt == []


def test_a_card_naming_no_partition_charges_none(calibrated: None) -> None:
    """No partition is recorded, never a default: the weather look then refuses."""
    db = _Db()
    _freeze(db)
    (charge,) = db.hunt
    assert "cluster_partition" not in json.loads(charge["reason_detail"])
