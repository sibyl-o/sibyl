"""Audit gap 11 (tau 2026-10-23 19:26): the ledger feeds the generator's graveyard.

A spec that SPENT alpha (any ``validate_charge`` or ``forward_charge`` row) is never
re-tested, whatever its look did (ruling a: bury on charge). The charge rows carry the
GENERATOR fingerprint (``reason_detail.generator_fingerprint``: window_id and season_id
None, ruling c), ``scripts/hunt/build_packets.py`` reads them with one committed read-only
SELECT (``hunt_charges.sql``) into the packet's graveyard card, and the cycle's V2 refuses
the same spec proposed again. Refusals that spend no alpha (``UNDECIDABLE_AT_FREEZE``,
``freeze_refused``, ``forward_charge_refused``) bury nothing (ruling b).

Only the psql boundary is stubbed: the fake answers ``hunt_charges.sql`` from the rows the
REAL hunt writers committed to the in-memory ledger, applying the committed SQL's own stage
list and JSON key (parsed from the file), so a widened or narrowed stage list in the SQL
changes what these tests see. The SQL text itself is pinned in
``tests/unit/scripts/test_hunt_build_packets.py``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_cycle, hunt_packets, hunt_spec
from sibyl.research.hunt import SpecRefused
from sibyl.research.verdicts import HUNT_SUBJECT_KIND

from ..scripts import test_hunt_build_packets as tbp
from . import test_hunt as th

bp = tbp.bp
CHARGES_SQL = "hunt_charges.sql"


@pytest.fixture(autouse=True)
def _harness(monkeypatch: pytest.MonkeyPatch) -> None:
    """test_hunt's module-level conditions: its clock, no sd guard, calibration stubbed."""
    th._set_clock(monkeypatch, th.REG)
    th.no_sd_guard(monkeypatch)
    ok = [hunt.SimCheck("power", 0.03, 1, 1, 1.0, 0.8, 1, True)]
    monkeypatch.setattr(hunt, "calibrate", lambda *a, **k: ok)


@pytest.fixture(params=th.SHAPES)
def shape(request: pytest.FixtureRequest) -> Iterator[str]:
    th._SHAPE["domain"] = request.param
    yield request.param
    th._SHAPE["domain"] = "weather"


# ── the psql boundary: what PG returns for the committed SELECT ─────────────────────


def _committed_select() -> tuple[set[str], str]:
    """The committed SQL's stage list and the reason_detail key it returns."""
    body = bp.load_sql(CHARGES_SQL)
    stages = re.search(r"stage\s+IN\s*\(([^)]*)\)", body, re.I)
    key = re.search(r"reason_detail\s*->>\s*'([a-z_]+)'", body)
    assert stages is not None and key is not None, body
    return set(re.findall(r"'([a-z_]+)'", stages.group(1))), key.group(1)


def _pg_select(db: th._Db, domain: str) -> list[dict[str, Any]]:
    """``hunt_charges.sql`` on PG over the rows the writers committed."""
    stages, key = _committed_select()
    out = []
    for r in db.rows:
        if r["subject_kind"] != HUNT_SUBJECT_KIND or r["domain"] != domain:
            continue
        if r["stage"] not in stages:
            continue
        detail = r["reason_detail"]
        d = json.loads(detail) if isinstance(detail, str) else (detail or {})
        v = d.get(key)
        out.append({"verdict_id": r["verdict_id"], "stage": r["stage"],
                    "generator_fingerprint": None if v is None else str(v)})  # fmt: skip
    return out


def _build(tmp: Path, db: th._Db, domain: str) -> tuple[int, Path]:
    data = tbp._canned(domain)
    data[CHARGES_SQL] = _pg_select(db, domain)
    rc = bp.main(tbp._argv(tmp, domain), runner=tbp.FakeRunner(data))
    return rc, tmp / "2026-W43" / domain


def _v2(pdir: Path, spec: dict[str, Any]) -> bool:
    """True when the cycle's graveyard (the packet's, as run_cycle loads it) refuses
    ``spec`` at V2, exactly."""
    graveyard = hunt_cycle.cycle_graveyard(pdir, [])
    problems = hunt_spec.spec_problems(spec, hunt_packets.PacketIndex.load(pdir), graveyard)
    fp = hunt_spec.spec_fingerprint(spec)
    return f"GRAVEYARD_FINGERPRINT:{fp}" in problems


def _other() -> dict[str, Any]:
    """A spec with a different trade field: a different fingerprint (must SURVIVE)."""
    return th._spec(trade_rule=th._tr(**{"variant": 99}))


# ── the producer: the charge rows carry the generator key ─────────────────────────


@pytest.mark.parametrize("kind", ["validate", "forward"])
def test_a_charge_row_carries_the_generator_fingerprint(shape: str, kind: str) -> None:
    db = th._Db(window=None) if kind == "forward" else th._Db()
    receipt = th._freeze(db, kind=kind)
    (charge,) = th._charges(db)
    detail = json.loads(charge["reason_detail"])
    spec = th._spec()
    assert detail[hunt.GENERATOR_FINGERPRINT] == hunt.generator_fingerprint(spec)
    assert detail[hunt.GENERATOR_FINGERPRINT] == hunt_spec.spec_fingerprint(spec)
    # the generator key, never the harness one (which keys the row itself)
    assert detail[hunt.GENERATOR_FINGERPRINT] != charge["subject_fingerprint"]
    assert charge["subject_fingerprint"] == receipt.fingerprint


def test_the_key_is_window_agnostic_across_cards(shape: str) -> None:
    """Ruling (c): one spec charged under two windows (and as a forward look) carries ONE
    generator key, the one V2 checks with no window."""
    july = {**th.CARD, "window_id": "wx-2026-07",
            "holdout": {"start": "2026-07-01", "end": "2026-07-31"}}  # fmt: skip
    keys = set()
    for card, kind in ((th.CARD, "validate"), (july, "validate"), (th.FWD_CARD, "forward")):
        db = th._Db(window=None)
        if kind == "validate":  # the operator's record of the card's own window
            hold = card["holdout"]
            th._window_row(db, card["window_id"], hold["start"], hold["end"])
        th._freeze(db, card=card, kind=kind)
        (charge,) = th._charges(db)
        keys.add(json.loads(charge["reason_detail"])[hunt.GENERATOR_FINGERPRINT])
    assert keys == {hunt_spec.spec_fingerprint(th._spec())}


def test_the_look_rows_carry_the_generator_fingerprint(shape: str) -> None:
    """For audit: the PASS row and the one non-PASS row both name the spec's generator key
    (a property of the spec, the same whatever happened: ADR-032 A13 is untouched)."""
    spec = th._spec()
    book, truth = th._book(50, seed=3)
    for rule in (th._oracle(truth), th._buy_yes):  # a PASS, then a FAIL
        db = th._Db()
        receipt = th._freeze(db, rule=rule)
        v = th._validate(db, receipt, rule=rule, holdout=(book, truth))
        assert v.passed is (rule is not th._buy_yes)
        look = db.hunt[-1]
        assert look["stage"] == "validate"
        assert json.loads(look["reason_detail"])[hunt.GENERATOR_FINGERPRINT] == (
            hunt.generator_fingerprint(spec)
        )


# ── end to end: charge -> SELECT -> packet graveyard -> V2 refuses ────────────────


@pytest.mark.parametrize("kind", ["validate", "forward"])
def test_a_charged_spec_is_refused_at_v2_when_proposed_again(
    tmp_path: Path, shape: str, kind: str
) -> None:
    db = th._Db() if kind == "validate" else th._Db(window=None)
    th._freeze(db, kind=kind)
    rc, pdir = _build(tmp_path, db, shape)
    assert rc == 0
    card = json.loads((pdir / "graveyard.json").read_text())
    assert card["charged_fingerprints"] == [hunt_spec.spec_fingerprint(th._spec())]
    assert _v2(pdir, th._spec())  # buried: the same idea, re-proposed
    assert _v2(pdir, th._spec(name="renamed", mechanism="new prose"))  # prose is not identity
    assert not _v2(pdir, _other())  # must SURVIVE: another trade


def test_a_charge_whose_look_passed_or_failed_is_buried_either_way(
    tmp_path: Path, shape: str
) -> None:
    """Ruling (a): bury on CHARGE, never on verdict."""
    book, truth = th._book(50, seed=3)
    for i, rule in enumerate((th._oracle(truth), th._buy_yes)):
        db = th._Db()
        receipt = th._freeze(db, rule=rule)
        th._validate(db, receipt, rule=rule, holdout=(book, truth))
        rc, pdir = _build(tmp_path / str(i), db, shape)
        assert rc == 0 and _v2(pdir, th._spec())


def test_an_undecidable_spec_is_not_buried(tmp_path: Path, shape: str) -> None:
    """Ruling (b): UNDECIDABLE_AT_FREEZE spends no alpha, so its idea stays proposable."""
    db = th._Db(units=49)  # n 50 exceeds the window's 49 unseen units
    with pytest.raises(SpecRefused, match="UNDECIDABLE_AT_FREEZE"):
        th._freeze(db)
    (row,) = db.hunt
    assert (row["stage"], row["reason_code"]) == ("freeze", hunt.UNDECIDABLE_AT_FREEZE)
    assert hunt.GENERATOR_FINGERPRINT not in json.loads(row["reason_detail"])
    doc = hunt._record_undecidable.__doc__ or ""
    assert "does NOT bury" in doc and "goes to the graveyard" not in doc
    rc, pdir = _build(tmp_path, db, shape)
    assert rc == 0
    assert json.loads((pdir / "graveyard.json").read_text())["charged_fingerprints"] == []
    assert not _v2(pdir, th._spec())


@pytest.mark.parametrize("code", [hunt.SD_RATIO_UNMODELLED, hunt_cycle.N_FOR_TARGET_UNDERPOWERED])
def test_an_unburied_freeze_refusal_is_not_buried(tmp_path: Path, shape: str, code: str) -> None:
    db = th._Db()
    hunt._record_unburied(db, th._spec(), th.CARD, th._buy_yes, "validate", "test",
                          code=code, why="nothing against the trade", detail={})  # fmt: skip
    assert [r["stage"] for r in db.hunt] == [hunt.STAGE_FREEZE_REFUSED]
    rc, pdir = _build(tmp_path, db, shape)
    assert rc == 0 and not _v2(pdir, th._spec())


def test_a_forward_family_refusal_is_not_buried_but_the_ten_charges_are(
    tmp_path: Path, shape: str
) -> None:
    db = th._Db(window=None)
    specs = [th._spec(trade_rule=th._tr(**{"variant": j})) for j in range(1, 12)]
    for s in specs[:10]:
        th._freeze(db, kind="forward", spec=s)
    with pytest.raises(SpecRefused, match="FORWARD_FAMILY_RETIRED"):
        th._freeze(db, kind="forward", spec=specs[10])
    assert db.hunt[-1]["stage"] == "forward_charge_refused"
    rc, pdir = _build(tmp_path, db, shape)
    assert rc == 0
    assert [_v2(pdir, s) for s in specs] == [True] * 10 + [False]


# ── fail closed: a charge row with no generator key refuses the build ──────────────


@pytest.mark.parametrize("kind", ["validate", "forward"])
def test_a_legacy_charge_row_refuses_the_packet_build(
    tmp_path: Path, shape: str, kind: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A pre-PR charge row (no reason_detail.generator_fingerprint) cannot say which idea
    it spent alpha on: the build refuses (exit 2), names the row, and writes nothing."""
    db = th._Db() if kind == "validate" else th._Db(window=None)
    th._freeze(db, kind=kind)
    (charge,) = th._charges(db)
    legacy = json.loads(charge["reason_detail"])
    del legacy[hunt.GENERATOR_FINGERPRINT]
    charge["reason_detail"] = json.dumps(legacy)
    capsys.readouterr()
    rc, pdir = _build(tmp_path, db, shape)
    err = capsys.readouterr().err
    assert rc == 2
    assert "LEDGER_CHARGE_UNKEYED" in err and f"[{charge['verdict_id']}]" in err
    assert not pdir.exists() and not (tmp_path / "2026-W43").exists()


def test_the_cycle_refuses_a_packet_whose_graveyard_never_read_the_ledger(
    tmp_path: Path,
) -> None:
    """A packet built before this read (no ``charged_fingerprints``) cannot certify that
    nothing was charged: the cycle refuses it, never treats it as "none charged"."""
    db = th._Db()
    rc, pdir = _build(tmp_path, db, "weather")
    assert rc == 0
    card = json.loads((pdir / "graveyard.json").read_text())
    del card["charged_fingerprints"]
    (pdir / "graveyard.json").chmod(0o644)  # the builder writes the packet read-only
    (pdir / "graveyard.json").write_text(json.dumps(card))
    with pytest.raises(hunt_cycle.CycleError, match="charged_fingerprints"):
        hunt_cycle.cycle_graveyard(pdir, [])


@pytest.mark.parametrize("bad", [[None], ["not-a-fingerprint"], ["A" * 64], [1], "f" * 64])
def test_the_cycle_refuses_a_malformed_charged_list(tmp_path: Path, bad: object) -> None:
    """A list that is present but not 64-hex strings (or not a list) refuses too: a
    malformed entry could never match V2, so it would silently bury nothing."""
    db = th._Db()
    rc, pdir = _build(tmp_path, db, "weather")
    assert rc == 0
    card = json.loads((pdir / "graveyard.json").read_text())
    card["charged_fingerprints"] = bad
    (pdir / "graveyard.json").chmod(0o644)
    (pdir / "graveyard.json").write_text(json.dumps(card))
    with pytest.raises(hunt_cycle.CycleError, match="charged_fingerprints"):
        hunt_cycle.cycle_graveyard(pdir, [])


def test_freeze_docstrings_never_send_undecidable_to_the_graveyard() -> None:
    """Ruling (b): UNDECIDABLE_AT_FREEZE spends no alpha and buries nothing; no hunt.py
    prose may say it goes to the graveyard."""
    import re

    from sibyl.research import hunt

    src = Path(hunt.__file__).read_text(encoding="utf-8")
    assert not re.search(r"(UNDECIDABLE_AT_FREEZE|§6)[^\n]{0,40}(to )?the graveyard", src)


def test_a_pass_on_a_legacy_charge_still_names_the_spec(shape: str) -> None:
    """The PASS row writes the spec's own generator key, not only what ``**charge`` copies:
    a look on a charge written before the field still records the idea it judged."""
    book, truth = th._book(50, seed=3)
    rule = th._oracle(truth)
    db = th._Db()
    receipt = th._freeze(db, rule=rule)
    (charge,) = th._charges(db)
    legacy = json.loads(charge["reason_detail"])
    del legacy[hunt.GENERATOR_FINGERPRINT]
    charge["reason_detail"] = json.dumps(legacy)
    assert th._validate(db, receipt, rule=rule, holdout=(book, truth)).passed
    assert json.loads(db.hunt[-1]["reason_detail"])[hunt.GENERATOR_FINGERPRINT] == (
        hunt.generator_fingerprint(th._spec())
    )
