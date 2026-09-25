"""Real Postgres for the prob_convention backfill (pconv PR-2), on an ISOLATED database at 071.

THE ORACLE IS THE MEASUREMENT, NOT THIS TOOL. ``tests/fixtures/prob_convention/
backfill_sample_rows.json`` holds real gmk rows (identity columns only). Each row's
expected ``label|rule`` was produced by the adjudicated ``q3_classify.sql`` CASE, run verbatim
over targeted days (``_meta.oracle``). If the tool's own classifier had produced the
expected labels, a classifier bug would be written into its own test.

WHAT IS CONSTRUCTED (and says so): a row beyond the proof horizon; a row a writer already
labelled; a value-varied control; and the revert.
"""

from __future__ import annotations

import importlib.util
import json
import struct
import sys
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "backfill_prob_convention.py"
FIXTURE = ROOT / "tests" / "fixtures" / "prob_convention" / "backfill_sample_rows.json"
SHA = "testsha01"


def _load():
    spec = importlib.util.spec_from_file_location("_bpc_integ", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


bpc = _load()


@pytest.fixture(autouse=True)
def _horizon(monkeypatch):
    """--apply refuses an unset horizon (set at deploy time); the tests fix it to the proof."""
    monkeypatch.setattr(bpc, "PROOF_HORIZON", bpc.PROVEN_THROUGH)


@pytest.fixture
def db():
    try:
        from sibyl.db import SibylDatabase

        inst = SibylDatabase.from_env()
        inst.fetch_one("SELECT 1")
    except Exception as exc:  # noqa: BLE001 — the skip path needs a broad catch
        pytest.skip(f"devdb unavailable: {exc}")
    has = inst.fetch_one(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'alpha_event_ledger' AND column_name = 'prob_convention'"
    )[0]
    if not has:
        pytest.skip("migration 071 not applied on this dev DB (use the isolated one)")
    others = inst.fetch_one("SELECT count(*) FROM alpha_event_ledger")[0]
    if others:
        pytest.skip(f"not an isolated DB: {others} ledger row(s) already present")
    return inst


def _rows() -> list[dict[str, Any]]:
    return json.loads(FIXTURE.read_text())["rows"]


@pytest.fixture
def seeded(db):
    """Insert every modelled row (value columns constant: no rule may read them)."""
    rows = _rows()
    models = sorted({r["model_id"] for r in rows})
    created = []
    for m in models:
        if not db.fetch_one("SELECT 1 FROM model_registry WHERE model_id = %s", (m,)):
            db.execute(
                "INSERT INTO model_registry (model_id, domain, version, path, status) "
                "VALUES (%s, 'test', 1, '/tmp/pconv-backfill', 'candidate')",
                (m,),
            )
            created.append(m)
    ids = []
    for r in rows:
        pid = str(uuid.uuid4())
        db.execute(
            "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
            "strategy, contract_id, predicted_prob, predicted_at, side, record_only, strike_type) "
            "VALUES (%s, %s, 1, %s, %s, %s, 0.5, %s, %s, %s, %s)",
            (pid, r["model_id"], r["domain"], r["strategy"], r["contract_id"],
             r["predicted_at"], r["side"], r["record_only"], r["strike_type"]),
        )  # fmt: skip
        ids.append((pid, r))
    try:
        yield ids
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE model_id = ANY(%s)", (models,))
        for m in created:
            db.execute("DELETE FROM model_registry WHERE model_id = %s", (m,))


def _state(db, pid: str) -> tuple[str, str | None, bytes]:
    conv, basis, prob = db.fetch_one(
        "SELECT prob_convention, prob_convention_basis, predicted_prob FROM alpha_event_ledger "
        "WHERE prediction_id = %s",
        (pid,),
    )
    return conv, basis, struct.pack(">d", prob)


def test_the_fixture_models_every_labelling_rule():
    """Precondition: the oracle sample covers each rule the tool can WRITE, so no labelling
    rule goes untested against a real row."""
    oracle_rules = {r["q3_label"].split("|")[1] for r in _rows()}
    for rule in bpc.RULES:
        if rule.label != "unknown":
            assert rule.name in oracle_rules, f"no modelled row for {rule.name}"


def test_dry_run_classifies_every_modelled_row_as_the_oracle_does(db, seeded):
    counts, _ = bpc.dry_run(db)
    expected: dict[str, int] = {}
    for _pid, r in seeded:
        expected[r["q3_label"]] = expected.get(r["q3_label"], 0) + 1
    assert dict(counts) == expected


def test_dry_run_writes_nothing(db, seeded):
    before = [_state(db, pid) for pid, _ in seeded]
    bpc.dry_run(db, samples=2)
    assert [_state(db, pid) for pid, _ in seeded] == before


def test_apply_labels_exactly_the_oracles_proven_rows(db, seeded):
    before = {pid: _state(db, pid)[2] for pid, _ in seeded}
    bpc.apply(db, sha=SHA)
    for pid, r in seeded:
        label, rule = r["q3_label"].split("|")
        conv, basis, prob = _state(db, pid)
        if label == "unknown":
            assert (conv, basis) == ("unknown", None), (rule, r["contract_id"])
        else:
            assert (conv, basis) == (label, f"backfill:{rule}@{SHA}"), (rule, r["contract_id"])
        assert prob == before[pid], "the backfill changed a recorded VALUE"


def test_apply_is_idempotent(db, seeded):
    bpc.apply(db, sha=SHA)
    after_first = [_state(db, pid) for pid, _ in seeded]
    assert sum(bpc.apply(db, sha="othersha1").values()) == 0
    assert [_state(db, pid) for pid, _ in seeded] == after_first


def test_apply_never_touches_a_row_a_writer_labelled(db, seeded):
    """CONSTRUCTED: a row the #2330 writer already labelled keeps its writer label."""
    pid, _r = next((p, r) for p, r in seeded if r["q3_label"].startswith("p_yes|weather"))
    db.execute(
        "UPDATE alpha_event_ledger SET prob_convention = 'p_yes', "
        "prob_convention_basis = 'writer:weather_baseline/cell_memo' WHERE prediction_id = %s",
        (pid,),
    )
    bpc.apply(db, sha=SHA)
    assert _state(db, pid)[:2] == ("p_yes", "writer:weather_baseline/cell_memo")


def test_batch_boundaries_label_everything(db, seeded):
    bpc.apply(db, sha=SHA, batch=1)
    for pid, r in seeded:
        label = r["q3_label"].split("|")[0]
        assert _state(db, pid)[0] == label


def test_revert_restores_exactly_one_rules_rows(db, seeded):
    bpc.apply(db, sha=SHA)
    target = f"backfill:weather_cell_geometry_207ccb271_running@{SHA}"
    snapshot = {pid: _state(db, pid) for pid, _ in seeded}
    n = bpc.revert(db, basis=target)
    assert n == sum(1 for s in snapshot.values() if s[1] == target) > 0
    for pid, _r in seeded:
        if snapshot[pid][1] == target:
            assert _state(db, pid)[:2] == ("unknown", None)
        else:
            assert _state(db, pid) == snapshot[pid]


def test_a_row_beyond_the_proof_horizon_is_held(db, seeded):
    """CONSTRUCTED: a weather_baseline row written after the horizon. Code after the
    horizon is unproven, so the row stays 'unknown' whatever its shape."""
    _pid, r = next((p, r) for p, r in seeded if r["q3_label"].startswith("p_yes|weather"))
    pid = str(uuid.uuid4())
    db.execute(
        "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, strategy, "
        "contract_id, predicted_prob, predicted_at, side, record_only) "
        "VALUES (%s, %s, 1, 'weather', %s, %s, 0.5, %s, %s, %s)",
        (pid, r["model_id"], r["strategy"], r["contract_id"] + "X",
         bpc.PROOF_HORIZON + timedelta(hours=1), r["side"], r["record_only"]),
    )  # fmt: skip
    counts, _ = bpc.dry_run(db)
    assert counts["unknown|beyond_proof_horizon"] == 1
    bpc.apply(db, sha=SHA)
    assert _state(db, pid)[:2] == ("unknown", None)


def test_the_value_never_decides_the_label(db, seeded):
    """CONTROL: the same identity with extreme values gets the same label."""
    bpc.apply(db, sha=SHA)
    labelled = {pid: _state(db, pid)[:2] for pid, _ in seeded}
    db.execute(
        "UPDATE alpha_event_ledger SET prob_convention = 'unknown', prob_convention_basis = NULL, "
        "predicted_prob = CASE WHEN random() < 0.5 THEN 0.0 ELSE 1.0 END "
        "WHERE prediction_id = ANY(%s::uuid[])",
        ([pid for pid, _ in seeded],),
    )
    bpc.apply(db, sha=SHA)
    assert {pid: _state(db, pid)[:2] for pid, _ in seeded} == labelled


@pytest.mark.parametrize(
    ("offset", "expected"),
    [(timedelta(0), "p_yes"), (timedelta(microseconds=-1), "not_p_yes")],
)
def test_the_weather_epoch_is_inclusive_from_both_sides(db, seeded, offset, expected):
    """CONSTRUCTED: a weather_baseline row exactly AT the epoch is written by the cell
    geometry (the restart finished at 16:28:15Z); one microsecond before is not. Pins the
    bound from both sides (`>=` vs `>` and `<` vs `<=`)."""
    _pid, r = next((p, r) for p, r in seeded if r["q3_label"].startswith("p_yes|weather"))
    pid = str(uuid.uuid4())
    db.execute(
        "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, strategy, "
        "contract_id, predicted_prob, predicted_at, side, record_only) "
        "VALUES (%s, %s, 1, 'weather', %s, %s, 0.5, %s, %s, %s)",
        (pid, r["model_id"], r["strategy"], r["contract_id"] + "E",
         bpc.WEATHER_EPOCH + offset, r["side"], r["record_only"]),
    )  # fmt: skip
    bpc.apply(db, sha=SHA)
    assert _state(db, pid)[0] == expected
