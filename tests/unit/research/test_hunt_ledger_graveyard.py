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
from datetime import UTC, date, datetime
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


@pytest.mark.parametrize(
    "bad",
    [[None], ["not-a-fingerprint"], ["A" * 64], [1], "f" * 64, ["a" * 64 + "\n"],
     ["a" * 63], ["a" * 65], ["\n" + "a" * 64]],
)  # fmt: skip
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


# ── review 1: FREEZE enforces the burial (the authoritative check; V2 is as of the build) ──

JULY = {**th.CARD, "window_id": "wx-2026-07",
        "holdout": {"start": "2026-07-01", "end": "2026-07-31"}}  # fmt: skip
LATER = {**th.CARD, "window_id": "wx-2026-10b",
         "holdout": {"start": "2026-10-21", "end": "2026-10-31"}}  # fmt: skip
S2_CARD = {**th.FWD_CARD, "season_id": "wx-2027"}


def _refusals(db: th._Db) -> list[dict[str, Any]]:
    return [r for r in db.hunt if r["stage"] == hunt.STAGE_FREEZE_REFUSED]


def _assert_buried_refusal(db: th._Db, code: str, charges_before: int) -> dict[str, Any]:
    """The refusal wrote NO charge row, and its one row neither buries (a non-charge stage,
    no ``generator_fingerprint`` key, so hunt_charges.sql never returns it) nor counts as K."""
    assert len(th._charges(db)) == charges_before
    (row,) = _refusals(db)
    assert (row["outcome"], row["reason_code"]) == ("ABANDONED", code)
    assert row["stage"] not in hunt.CHARGE_STAGES
    assert hunt.GENERATOR_FINGERPRINT not in json.loads(row["reason_detail"])
    assert hunt.family_k(db.hunt) == charges_before
    return row


def test_a_validate_in_a_second_window_of_a_charged_spec_is_refused(shape: str) -> None:
    """W1 charged the idea: a W2 card of the same spec charges NOTHING (alpha is never spent
    twice on a buried idea), refused GENERATOR_FINGERPRINT_CHARGED naming the W1 row."""
    db = th._Db()
    th._freeze(db)
    (w1,) = th._charges(db)
    th._window_row(db, "wx-2026-10b", "2026-10-21", "2026-10-31")
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED) as exc:
        th._freeze(db, card=LATER)
    assert exc.type is SpecRefused  # never AlreadyCharged: run_spec must not resume it
    row = _assert_buried_refusal(db, hunt.GENERATOR_FINGERPRINT_CHARGED, 1)
    assert json.loads(row["reason_detail"])["charge_verdict_ids"] == [w1["verdict_id"]]
    # a repeat writes no second refusal row (idempotent) and still no charge
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, card=LATER)
    assert len(_refusals(db)) == 1 and len(th._charges(db)) == 1


def test_a_forward_in_a_second_season_of_a_charged_spec_is_refused(shape: str) -> None:
    db = th._Db(window=None)
    th._freeze(db, kind="forward")
    # the operator's next season (its clock later, so it is the open one)
    db.add(stage="season_open", outcome="ABANDONED", reason_code="season_open",
           idempotency_key=f"hunt-season:{th._dom()}:wx-2027",
           reason_detail=json.dumps({"season": "wx-2027", "clock_end": "2027-12-31"}))  # fmt: skip
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, kind="forward", card=S2_CARD)
    _assert_buried_refusal(db, hunt.GENERATOR_FINGERPRINT_CHARGED, 1)
    assert not _v2_free(db, other=True)  # control: another trade in S2 still charges


def _v2_free(db: th._Db, *, other: bool) -> bool:
    """Freeze another spec forward in S2: True when it was REFUSED."""
    try:
        th._freeze(db, kind="forward", card=S2_CARD, spec=_other() if other else None)
    except SpecRefused:
        return True
    return False


def test_a_validate_charged_after_v2_read_is_refused_at_freeze(shape: str) -> None:
    """The stale packet: V2 passed the spec (the packet was built before the charge), the
    charge then lands, and freeze, which re-reads the ledger, is the check that holds."""
    db = th._Db(window=None)
    th._window_row(db, "wx-2026-07", "2026-07-01", "2026-07-31")
    th._freeze(db, card=JULY)
    th._window_row(db, "wx-2026-10b", "2026-10-21", "2026-10-31")  # opened after the charge
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, card=LATER)
    assert len(th._charges(db)) == 1


@pytest.mark.parametrize("kind", ["validate", "forward"])
def test_the_slots_own_charge_resumes(shape: str, kind: str) -> None:
    """Exception (a): this slot's OWN committed charge (the row receipt_for rebuilds) is the
    resume path, never a burial: the validate re-run raises AlreadyCharged (run_spec
    resumes its look), the forward re-run the season's "already has a forward charge"."""
    db = th._Db() if kind == "validate" else th._Db(window=None)
    th._freeze(db, kind=kind)
    want = hunt.AlreadyCharged if kind == "validate" else SpecRefused
    with pytest.raises(want) as exc:
        th._freeze(db, kind=kind)
    assert hunt.GENERATOR_FINGERPRINT_CHARGED not in exc.value.reason
    assert _refusals(db) == [] and len(th._charges(db)) == 1
    receipt = hunt.receipt_for(db, th._spec(), th.CARD if kind == "validate" else th.FWD_CARD,
                               th._buy_yes, kind)  # fmt: skip
    assert receipt.slot == 1


def test_a_legacy_unkeyed_own_charge_still_resumes(shape: str) -> None:
    """Exception (a) covers the slot's own row even written before the field (A12: an
    unread charge is never stranded)."""
    db = th._Db()
    th._freeze(db)
    (charge,) = th._charges(db)
    legacy = json.loads(charge["reason_detail"])
    del legacy[hunt.GENERATOR_FINGERPRINT]
    charge["reason_detail"] = json.dumps(legacy)
    with pytest.raises(hunt.AlreadyCharged):
        th._freeze(db)


def _promotion_db(rule: Any, monkeypatch: pytest.MonkeyPatch) -> th._Db:
    """A validate in the October window, its look run (``rule``), then the clock moved past
    the holdout (2026-10-21) so a forward span may open."""
    db = th._Db()
    book, truth = th._book(50, seed=3)
    receipt = th._freeze(db, rule=rule)
    th._validate(db, receipt, rule=rule, holdout=(book, truth))
    th._set_clock(monkeypatch, datetime(2026, 10, 21, 16, 0, tzinfo=UTC))
    return db


def test_a_validate_pass_is_promoted_to_its_forward_charge(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exception (b), ADR-032 §5 (``docs/adr/032-hunt-error-budget.md:114``, ``:117``, and
    ``:72``): a spec that PASSED validate gets one forward look, charged at beta_j. Its
    validate charge, bound to that PASS (§8, ``:167``), does not refuse it."""
    book, truth = th._book(50, seed=3)
    rule = th._oracle(truth)
    db = _promotion_db(rule, monkeypatch)
    assert db.hunt[-1]["outcome"] == "PASS"
    r = th._freeze(db, kind="forward", card=th.CARD, rule=rule, today=date(2026, 10, 21))
    assert r.kind == "forward" and len(th._charges(db)) == 2 and _refusals(db) == []
    # ... and that one forward look is the last: a later season's charge is refused
    db.add(stage="season_open", outcome="ABANDONED", reason_code="season_open",
           idempotency_key=f"hunt-season:{th._dom()}:wx-2027",
           reason_detail=json.dumps({"season": "wx-2027", "clock_end": "2027-12-31"}))  # fmt: skip
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, kind="forward", card={**th.CARD, "season_id": "wx-2027"}, rule=rule,
                   today=date(2026, 10, 21))  # fmt: skip


def test_a_validate_non_pass_is_not_promoted(shape: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Bury on charge: a FAILed validate's spec gets no forward charge."""
    db = _promotion_db(th._buy_yes, monkeypatch)
    assert db.hunt[-1]["outcome"] == "FAIL"
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, kind="forward", card=th.CARD, today=date(2026, 10, 21))
    _assert_buried_refusal(db, hunt.GENERATOR_FINGERPRINT_CHARGED, 1)


def test_an_unread_validate_charge_is_not_promoted(shape: str) -> None:
    """A validate charge with no verdict yet is not a PASS: the forward charge is refused."""
    db = th._Db(window=None)
    th._window_row(db, "wx-2026-08", "2026-08-01", "2026-08-31")
    th._freeze(db, card=th.FWD_CARD)
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, kind="forward")


def test_a_pass_of_another_charge_does_not_promote(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The PASS must bind to THIS charge (§8): a PASS row naming another charge id does not
    exempt a charge of the same idea."""
    db = _promotion_db(th._buy_yes, monkeypatch)
    (charge,) = th._charges(db)
    db.add(stage="validate", outcome="PASS", reason_code="lb_above_bar",
           subject_fingerprint=charge["subject_fingerprint"],
           reason_detail=json.dumps({"charge_verdict_id": 999}))  # fmt: skip
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, kind="forward", card=th.CARD, today=date(2026, 10, 21))


def test_a_different_spec_still_charges(shape: str) -> None:
    db = th._Db()
    th._freeze(db)
    r = th._freeze(db, spec=_other())
    assert r.slot == 2 and len(th._charges(db)) == 2 and _refusals(db) == []


@pytest.mark.parametrize("kind", ["validate", "forward"])
def test_a_legacy_unkeyed_charge_row_refuses_freeze(shape: str, kind: str) -> None:
    """Consistent with V2 (build_packets' LEDGER_CHARGE_UNKEYED): a charge row of the
    domain's hunt ledger that carries no valid generator fingerprint cannot say which idea it
    spent alpha on, so freeze fails CLOSED, naming the row, and charges nothing."""
    db = th._Db() if kind == "validate" else th._Db(window=None)
    th._charge_row(db, fp="legacy", gen_fp=None)
    legacy_id = db.rows[-1]["verdict_id"] = 77
    with pytest.raises(SpecRefused, match=hunt.LEDGER_CHARGE_UNKEYED) as exc:
        th._freeze(db, kind=kind, spec=_other())
    assert f"[{legacy_id}]" in exc.value.reason
    _assert_buried_refusal(db, hunt.LEDGER_CHARGE_UNKEYED, 1)


@pytest.mark.parametrize("bad", ["A" * 64, "a" * 63, "a" * 65, "a" * 64 + "\n", 7])
def test_a_malformed_generator_key_on_a_charge_row_is_unkeyed(shape: str, bad: Any) -> None:
    db = th._Db()
    th._charge_row(db, gen_fp=bad)
    with pytest.raises(SpecRefused, match=hunt.LEDGER_CHARGE_UNKEYED):
        th._freeze(db)


def test_refusals_and_looks_with_the_same_key_do_not_block(shape: str) -> None:
    """Ruling (b): only a CHARGE stage buries. Rows of every other stage carrying the same
    generator key (a freeze refusal, an UNDECIDABLE row, a forward-family refusal, a look)
    leave the spec chargeable; so does a real UNDECIDABLE refusal of it."""
    gen = hunt.generator_fingerprint(th._spec())
    for i, stage in enumerate(("freeze_refused", "freeze", "forward_charge_refused",
                               "validate", "forward")):  # fmt: skip
        db = th._Db()
        db.add(stage=stage, outcome="ABANDONED" if "freeze" in stage else "FAIL",
               reason_code="X", subject_fingerprint=f"s{i}", verdict_id=50 + i,
               reason_detail=json.dumps({hunt.GENERATOR_FINGERPRINT: gen,
                                         "window": "wx-2026-10", "season": "wx-2026"}))  # fmt: skip
        assert th._freeze(db).slot == 1, stage
    small = th._Db(units=49)
    with pytest.raises(SpecRefused, match="UNDECIDABLE_AT_FREEZE"):
        th._freeze(small)
    big = th._Db()
    big.rows += [r for r in small.hunt]  # the undecidable row of the same spec
    assert th._freeze(big).slot == 1


def test_the_buried_check_runs_on_the_locked_read(shape: str) -> None:
    """No TOCTOU: the first (unlocked) read missed the other window's charge (a racing
    freeze); the LOCKED re-read that _next_slot uses sees it and refuses."""
    db = th._Db()
    th._freeze(db)
    th._window_row(db, "wx-2026-10b", "2026-10-21", "2026-10-31")
    db.stale_reads = 2  # the window check's read and the first slot read miss the charge
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, card=LATER)
    assert len(th._charges(db)) == 1


def test_cycle_graveyard_docstring_says_freeze_is_authoritative() -> None:
    doc = " ".join((hunt_cycle.cycle_graveyard.__doc__ or "").split())
    assert "as of the packet build" in doc and "freeze" in doc and "authoritative" in doc


def test_a_validate_pass_promotes_only_to_a_forward_look(shape: str) -> None:
    """Exception (b) is the forward look's alone (ADR-032 §5): a spec that PASSed in W1 is
    not validated again in W2 (that would spend alpha_i twice on one idea)."""
    book, truth = th._book(50, seed=3)
    rule = th._oracle(truth)
    db = th._Db()
    receipt = th._freeze(db, rule=rule)
    assert th._validate(db, receipt, rule=rule, holdout=(book, truth)).passed
    th._window_row(db, "wx-2026-10b", "2026-10-21", "2026-10-31")
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, card=LATER, rule=rule)
    _assert_buried_refusal(db, hunt.GENERATOR_FINGERPRINT_CHARGED, 1)


# ── review 2: exception (b) promotes the VALIDATED spec, never another one of its idea ──
# The generator key is the IDEA (no rule AST, canonicalised values): a forward freeze of a
# different rule, or of a canonical-equal but harness-different spec, or on another season's
# card, shares the key yet is NOT the spec that passed. Its definition, with only
# hunt.PROMOTION_CLEARED_FIELDS cleared, must hash to the validate charge's fingerprint.


def _passed(monkeypatch: pytest.MonkeyPatch) -> tuple[th._Db, Any]:
    book, truth = th._book(50, seed=3)
    rule = th._oracle(truth)
    db = _promotion_db(rule, monkeypatch)
    assert db.hunt[-1]["outcome"] == "PASS"
    return db, rule


def test_a_validate_pass_does_not_promote_a_different_rule(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review probe: same idea key, another rule (``rule_ast``) -> buried, no charge."""
    db, rule = _passed(monkeypatch)
    (vc,) = th._charges(db)
    assert hunt.spec_fingerprint(th._spec(), th.CARD, th._buy_yes) != vc["subject_fingerprint"]
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, kind="forward", card=th.CARD, rule=th._buy_yes, today=date(2026, 10, 21))
    row = _assert_buried_refusal(db, hunt.GENERATOR_FINGERPRINT_CHARGED, 1)
    assert json.loads(row["reason_detail"])["charge_verdict_ids"] == [vc["verdict_id"]]


def test_a_validate_pass_does_not_promote_a_canonical_twin_spec(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A spec field that differs only in what the generator key canonicalises away
    (whitespace) is the same idea but a different harness definition -> buried."""
    db, rule = _passed(monkeypatch)
    twin = th._spec(population={"view": " test_view "})
    assert hunt.generator_fingerprint(twin) == hunt.generator_fingerprint(th._spec())
    assert hunt.spec_fingerprint(twin, th.CARD, rule) != hunt.spec_fingerprint(
        th._spec(), th.CARD, rule
    )
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, kind="forward", spec=twin, card=th.CARD, rule=rule,
                   today=date(2026, 10, 21))  # fmt: skip
    _assert_buried_refusal(db, hunt.GENERATOR_FINGERPRINT_CHARGED, 1)


def test_a_validate_pass_does_not_promote_into_another_season(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The card's ``season_id`` stays COMPARED (no ADR-032 line licenses a cross-season
    promotion; §5's one forward look is per (domain, season), ``:119``): a spec that PASSed
    in wx-2026 gets no forward charge in wx-2027, while another spec there still charges."""
    db, rule = _passed(monkeypatch)
    db.add(stage="season_open", outcome="ABANDONED", reason_code="season_open",
           idempotency_key=f"hunt-season:{th._dom()}:wx-2027",
           reason_detail=json.dumps({"season": "wx-2027", "clock_end": "2027-12-31"}))  # fmt: skip
    s2 = {**th.CARD, "season_id": "wx-2027"}
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, kind="forward", card=s2, rule=rule, today=date(2026, 10, 21))
    _assert_buried_refusal(db, hunt.GENERATOR_FINGERPRINT_CHARGED, 1)
    # control: the season IS open to a forward charge (another idea charges there)
    r = th._freeze(db, kind="forward", card=s2, spec=_other(), rule=rule,
                   today=date(2026, 10, 21))  # fmt: skip
    assert r.kind == "forward" and len(th._charges(db)) == 2


def test_a_validate_pass_promotes_the_same_spec_as_a_forward_charge(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The legit path: the same spec and rule, the forward card naming NO window (the
    forward definition's window_id is None whatever the card says), is charged forward."""
    db, rule = _passed(monkeypatch)
    no_window = {k: v for k, v in th.CARD.items() if k not in ("window_id", "holdout")}
    r = th._freeze(db, kind="forward", card=no_window, rule=rule, today=date(2026, 10, 21))
    stages = [c["stage"] for c in th._charges(db)]
    assert r.kind == "forward" and stages == [hunt.STAGE_CHARGE, hunt.STAGE_FWD_CHARGE]
    assert _refusals(db) == []


def test_a_pass_row_of_another_fingerprint_does_not_promote(
    shape: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-032 §8 (``:167``): the PASS must be "of the same fingerprint" as the charge it
    names. A PASS naming this charge's id under another subject fingerprint is a protocol
    violation, never a promotion."""
    db = _promotion_db(th._buy_yes, monkeypatch)
    assert db.hunt[-1]["outcome"] == "FAIL"
    (charge,) = th._charges(db)
    db.add(stage="validate", outcome="PASS", reason_code="lb_above_bar",
           subject_fingerprint="f" * 64,
           reason_detail=json.dumps({"charge_verdict_id": charge["verdict_id"]}))  # fmt: skip
    with pytest.raises(SpecRefused, match=hunt.GENERATOR_FINGERPRINT_CHARGED):
        th._freeze(db, kind="forward", card=th.CARD, today=date(2026, 10, 21))


# ── review 3: a repeat refusal is idempotent whatever order the ledger returns its rows ──
# _LEDGER_ROWS has no ORDER BY and _canonical sorts dict keys, not lists: the blocking ids
# are sorted where the exception is built, so the key (and the message) are deterministic.


def _two_blocking(db: th._Db, gen_fp: Any) -> None:
    """Two charge rows of one key (ids 12 then 9: insertion order is not id order)."""
    for subject, vid in (("blockA", 12), ("blockB", 9)):
        th._charge_row(db, fp=subject, gen_fp=gen_fp)
        db.rows[-1]["verdict_id"] = vid


@pytest.mark.parametrize("code", ["charged", "unkeyed"])
def test_a_repeat_refusal_over_reordered_rows_writes_nothing(shape: str, code: str) -> None:
    """The same refusal with its blocking rows presented in REVERSED order mints the same
    idempotency key, so the repeat writes no second freeze_refused row; the ids it names
    (row and message) are sorted."""
    want = hunt.GENERATOR_FINGERPRINT_CHARGED if code == "charged" else hunt.LEDGER_CHARGE_UNKEYED
    db = th._Db()
    _two_blocking(db, hunt.generator_fingerprint(th._spec()) if code == "charged" else None)
    with pytest.raises(SpecRefused, match=want) as first:
        th._freeze(db)
    assert "[9, 12]" in first.value.reason
    (row,) = _refusals(db)
    assert json.loads(row["reason_detail"])["charge_verdict_ids"] == [9, 12]
    blocking = [r for r in db.rows if r["stage"] == hunt.STAGE_CHARGE]
    others = [r for r in db.rows if r["stage"] != hunt.STAGE_CHARGE]
    db.rows[:] = others[:2] + blocking[::-1] + others[2:]  # the same rows, reversed
    with pytest.raises(SpecRefused, match=want) as again:
        th._freeze(db)
    assert again.value.reason == first.value.reason
    assert _refusals(db) == [row] and th._charges(db) == blocking[::-1]


# ── review 3: the card ids the definition hashes RAW must be the text the ledger records ──
# fingerprint_definition hashes card.window_id / card.season_id as given; _claim records
# str(...). An int 7 would validate, then its forward promotion would restore "7" and hash
# differently: a PASSed idea buried. freeze_problems refuses a non-text id; no row written.


def _int_card_db(field: str) -> tuple[th._Db, dict[str, Any]]:
    """A ledger whose records name the str form of an int card id, so only the TYPE of the
    card's id is wrong (pre-fix, the freeze charged)."""
    if field == "window_id":
        db = th._Db(window=None)
        th._window_row(db, "7", "2026-10-10", "2026-10-20")
        return db, {**th.CARD, "window_id": 7}
    db = th._Db(season=None, window=None)
    db.add(stage="season_open", outcome="ABANDONED", reason_code="season_open",
           idempotency_key=f"hunt-season:{th._dom()}:2026",
           reason_detail=json.dumps({"season": "2026", "clock_end": "2026-12-31"}))  # fmt: skip
    th._window_row(db, "wx-2026-10", "2026-10-10", "2026-10-20", season="2026")
    return db, {**th.CARD, "season_id": 2026}


@pytest.mark.parametrize("field", ["window_id", "season_id"])
def test_a_non_text_card_id_is_refused_at_freeze_with_no_row(shape: str, field: str) -> None:
    db, card = _int_card_db(field)
    with pytest.raises(SpecRefused, match=f"card.{field} .* is not a non-empty string"):
        th._freeze(db, card=card)
    assert db.hunt == []  # a freeze_problems refusal writes nothing (not UNDECIDABLE)
    for kind in ("validate", "forward"):
        problems = hunt.freeze_problems(th._spec(), card, th._buy_yes, th.RULE_REF, kind=kind)
        assert any(f"card.{field}" in p for p in problems), (kind, problems)
    for bad in ("", 7.0, ["7"]):
        problems = hunt.freeze_problems(th._spec(), {**th.CARD, field: bad}, th._buy_yes,
                                        th.RULE_REF)  # fmt: skip
        assert any(f"card.{field}" in p for p in problems), (bad, problems)


@pytest.mark.parametrize("field", ["window_id", "season_id"])
def test_a_text_card_id_still_freezes(shape: str, field: str) -> None:
    """Control: the same ledger with the id as the text it records charges (the legit
    validate -> forward promotion over str ids is
    test_a_validate_pass_is_promoted_to_its_forward_charge)."""
    db, card = _int_card_db(field)
    card = {**card, field: str(card[field])}
    assert hunt.freeze_problems(th._spec(), card, th._buy_yes, th.RULE_REF) == []
    assert th._freeze(db, card=card).slot == 1
    assert len(th._charges(db)) == 1
