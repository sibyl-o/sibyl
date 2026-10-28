"""A weather charge records the cluster partition its packet was cut with (tau 2026-10-23).

The look reader stamps ``cluster_key`` at look time from the partition the CHARGE row
names (``reason_detail.cluster_partition``: name, map file, map sha256), so freeze copies
it from the card (the packet data card's ``cluster_partition`` block) after re-reading the
committed map: a card whose map changed since its packet refuses before any charge. A
charge is irrevocable, so a weather freeze also refuses a card naming no partition (its
look could only refuse) and any partition but the pre-committed
``hunt_clusters.FREEZE_PARTITIONS["weather"]``. A crypto charge does the same under
``crypto_block`` (crypto plan step 4). Other domains are unchanged.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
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


WX_FREEZE = hk.FREEZE_PARTITIONS["weather"]


def test_the_freeze_partitions_are_the_pre_committed_nws_and_crypto_block() -> None:
    assert hk.FREEZE_PARTITIONS == {"weather": "nws", "crypto": "crypto_block"}
    for domain, name in hk.FREEZE_PARTITIONS.items():
        assert name in hk.DOMAIN_PARTITIONS[domain]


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


@pytest.mark.parametrize("name", [n for n in hk.ALL_PARTITIONS if n != WX_FREEZE])
def test_a_weather_freeze_refuses_a_sensitivity_partition(
    calibrated: None, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """census / event are respec sensitivity reads only, never a charge's unit; crypto's
    partition is another domain's."""
    reads = _ledger_reads(monkeypatch)
    db = _Db()
    with pytest.raises(SpecRefused, match=f"{name}.*{WX_FREEZE}"):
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
    "block",
    [None, "census", "event", "nws", "crypto_block", {"name": "zip3"}],
    ids=lambda b: str(b),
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


# ── crypto (plan step 4): the same refusals under crypto_block ─────────────────────────────
# Crypto has no decision_time shape yet (step 3), so a crypto freeze refuses before it
# reaches the partition; these drive ``_cluster_detail``, the step freeze runs it at.


def _certified_map(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    block_h: int,
    kappa: float = 1.5,
    de_ub: float = 1.1,
) -> hk.Partition:
    """A certified crypto map in ``tmp_path``, the one ``_cluster_detail`` re-reads."""
    doc = json.loads((hk.MAP_DIR / "crypto_blocks.json").read_text(encoding="utf-8"))
    (tmp_path / "crypto_blocks.json").write_text(json.dumps(
        {**doc, "block_h": block_h, "certified": True, "kappa": kappa, "de_ub": de_ub}
    ))  # fmt: skip
    real = hk.from_record
    monkeypatch.setattr(hk, "from_record", lambda rec: real(rec, tmp_path))
    return hk.load("crypto_block", tmp_path)


def test_the_kappa_switch_is_on() -> None:
    """The consumption PR flipped it: a certified crypto map's charge records κ · DE_ub and
    the floor and the live bound consume it (test_hunt_kappa_consumption.py)."""
    assert hunt.CRYPTO_KAPPA_CONSUMED is True


def test_an_unconsumed_switch_still_refuses_a_certified_crypto_charge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal the switch guards stays wired: off, a certified map refuses KAPPA_UNCONSUMED."""
    p = _certified_map(tmp_path, monkeypatch, 4)
    monkeypatch.setattr(hunt, "CRYPTO_KAPPA_CONSUMED", False)
    with pytest.raises(SpecRefused, match=r"KAPPA_UNCONSUMED.*1\.5 \* 1\.1 = 1\.65"):
        hunt._cluster_detail("crypto", {"cluster_partition": p.card()})


def test_a_consumed_crypto_charge_records_the_partition_and_its_inflation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = _certified_map(tmp_path, monkeypatch, 4, kappa=1.6, de_ub=1.15)
    rec = hunt._cluster_detail("crypto", {"cluster_partition": p.card()})["cluster_partition"]
    assert rec == {
        "name": "crypto_block",
        "file": "crypto_blocks.json",
        "sha256": p.sha256,
        "kappa": 1.6,
        "de_ub": 1.15,
        "variance_inflation": pytest.approx(1.84),
    }
    assert hk.from_record(rec) == p and p.block_h == 4


def test_a_crypto_charge_refuses_the_uncertified_placeholder_map() -> None:
    """The committed map's 24 is a placeholder until a CERTIFIED report: no fallback L."""
    p = hk.load("crypto_block")
    assert p.certified is False
    with pytest.raises(SpecRefused, match="not certified"):
        hunt._cluster_detail("crypto", {"cluster_partition": p.card()})


@pytest.mark.parametrize("name", [n for n in hk.ALL_PARTITIONS if n != "crypto_block"])
def test_a_crypto_charge_refuses_any_other_partition(name: str) -> None:
    with pytest.raises(SpecRefused, match=f"{name}.*crypto_block"):
        hunt._cluster_detail("crypto", {"cluster_partition": hk.load(name).card()})


def test_a_crypto_charge_refuses_a_card_naming_no_partition() -> None:
    with pytest.raises(SpecRefused, match="the crypto card names no cluster_partition"):
        hunt._cluster_detail("crypto", {})


@pytest.mark.parametrize("over", [{"sha256": "0" * 64}, {"file": "nws_regions.json"}])
def test_a_crypto_charge_refuses_a_block_map_that_is_not_the_committed_one(
    over: dict[str, Any],
) -> None:
    """A changed block length changes the map's sha256, so an old card refuses."""
    card = {"cluster_partition": {**hk.load("crypto_block").card(), **over}}
    with pytest.raises(SpecRefused, match="cluster_partition"):
        hunt._cluster_detail("crypto", card)


# ── the κ consumption switch (tau's #2739 review, MINOR) ──────────────────────────────────


HUNT_PY = Path(hunt.__file__)


def _consumption_problems(source: str) -> list[str]:
    """Why ``source`` (hunt.py) may not set CRYPTO_KAPPA_CONSUMED: with the flag True, its
    cluster floor and its SE must call ``hunt_clusters.effective_clusters`` and
    ``hunt_clusters.inflated_se``; flipping the flag alone is a charge that counts days as
    independent while claiming otherwise."""
    tree = ast.parse(source)
    flag = [
        n.value.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "CRYPTO_KAPPA_CONSUMED" for t in n.targets)
        and isinstance(n.value, ast.Constant)
    ]
    if flag != [True] and flag != [False]:
        return [f"CRYPTO_KAPPA_CONSUMED is not ONE literal bool: {flag}"]
    if flag == [False]:
        return []
    called = {
        n.func.attr
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "hunt_clusters"
    }
    return [f"the flag is True but hunt.py never calls hunt_clusters.{fn}"
            for fn in ("effective_clusters", "inflated_se") if fn not in called]  # fmt: skip


def test_the_kappa_switch_is_off_or_wired() -> None:
    assert _consumption_problems(HUNT_PY.read_text(encoding="utf-8")) == []


def test_the_switch_without_its_calls_goes_red() -> None:
    """The control: hunt.py with the switch ON and either call removed is refused, naming
    it; with the switch OFF, nothing is required."""
    src = HUNT_PY.read_text(encoding="utf-8")
    assert "CRYPTO_KAPPA_CONSUMED = True" in src
    for fn in ("effective_clusters", "inflated_se"):
        stripped = src.replace(f"hunt_clusters.{fn}(", "hunt_clusters._removed(")
        assert stripped != src
        assert _consumption_problems(stripped) == [
            f"the flag is True but hunt.py never calls hunt_clusters.{fn}"
        ]
    both = src.replace("hunt_clusters.effective_clusters(", "hunt_clusters._removed(")
    both = both.replace("hunt_clusters.inflated_se(", "hunt_clusters._removed(")
    assert len(_consumption_problems(both)) == 2
    off = both.replace("CRYPTO_KAPPA_CONSUMED = True", "CRYPTO_KAPPA_CONSUMED = False", 1)
    assert _consumption_problems(off) == []
