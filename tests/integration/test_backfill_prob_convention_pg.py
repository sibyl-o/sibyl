"""Real Postgres for the prob_convention backfill (pconv PR-2), each test in its OWN SCHEMA.

ISOLATION. The tool reads and writes the WHOLE ledger, and CI runs the integration suite on
two xdist workers against ONE shared database. So every test gets a fresh schema holding
empty ``LIKE ... INCLUDING ALL`` copies of ``alpha_event_ledger`` and ``model_registry``
(CHECKs, defaults, indexes and the unique constraint are copied; FKs are not, and none is
needed). ``PGOPTIONS`` points every connection opened afterwards at it: the tool's pool,
``main()``'s own, and the raw psycopg2 connections below. Nothing here, in the tool or in q3
names a schema, so every reference resolves to the copy. The only non-internal trigger on
either table is ``trg_model_registry_updated_at`` (BEFORE UPDATE, ``updated_at`` upkeep);
the tool never touches ``model_registry`` and the tests only INSERT into it, so it is not
replicated. ``test_the_suite_is_isolated_from_the_shared_ledger`` proves the isolation.
The suite RUNS or FAILS: it skips only when no database with 071 is reachable, and in CI
even that fails.

THE ORACLE IS THE MEASUREMENT, NOT THIS TOOL. ``tests/fixtures/prob_convention/
backfill_sample_rows.json`` holds real gmk rows (identity columns only). Each row's
expected ``label|rule`` was produced by the adjudicated ``q3_classify.sql`` CASE, run verbatim
over targeted days (``_meta.oracle``). If the tool's own classifier had produced the
expected labels, a classifier bug would be written into its own test.

WHAT IS CONSTRUCTED (and says so): a row beyond the proof horizon; a row a writer already
labelled; a value-varied control; the revert; the rows on both sides of every period edge
(their expected labels come from q3's CASE run VERBATIM in PG, never from the tool); a
concurrent writer simulated by triggers (the loops); and a REAL concurrent writer on a second
connection (the rechecks).
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import struct
import sys
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "backfill_prob_convention.py"
FIXTURE = ROOT / "tests" / "fixtures" / "prob_convention" / "backfill_sample_rows.json"
PERIOD_ENDS = ROOT / "tests" / "fixtures" / "prob_convention" / "analysed_period_ends.json"
Q3 = ROOT / "docs" / "process" / "2026-09-24-prob-convention" / "q3_classify.sql"
SHA = "abc123def"  # a checkout sha: 7-40 lowercase hex (revertable)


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


_ISOLATED_TABLES = ("alpha_event_ledger", "model_registry")


def _unavailable(reason: str) -> None:
    """No database, or one without 071: skip locally, FAIL in CI. A green CI must have RUN
    this suite, never skipped it."""
    if os.environ.get("CI") == "true":
        pytest.fail(f"{reason}: the real-PG backfill suite must run in CI, not skip")
    pytest.skip(reason)


@contextlib.contextmanager
def _isolated_db(monkeypatch):
    """The whole lifecycle under ONE outer try/finally. Each cleanup step (the pool, the
    schema, the base connection) is attempted in its OWN try, so one failing step never
    skips the next: on CI's shared database a skipped DROP SCHEMA would leak a schema. Every
    cleanup failure is re-raised afterwards, so a leak is loud, never silent."""
    from sibyl.db import SibylDatabase

    base = inst = schema = None
    try:
        try:
            base = SibylDatabase.from_env()
            base.fetch_one("SELECT 1")
        except Exception as exc:  # noqa: BLE001 — the skip path needs a broad catch
            _unavailable(f"devdb unavailable: {exc}")
        has = base.fetch_one(
            "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' "
            "AND table_name = 'alpha_event_ledger' AND column_name = 'prob_convention'"
        )[0]
        if not has:
            _unavailable("migration 071 is not applied on this database")
        name = f"pconv_itest_{uuid.uuid4().hex[:12]}"
        base.execute(f"CREATE SCHEMA {name}")
        schema = name
        for table in _ISOLATED_TABLES:
            base.execute(f"CREATE TABLE {schema}.{table} (LIKE public.{table} INCLUDING ALL)")
        monkeypatch.setenv("PGOPTIONS", f"-c search_path={schema},public")
        inst = SibylDatabase.from_env()
        # a tripwire: the isolation is live on the tool's own pool before any test runs
        assert inst.fetch_one("SELECT current_schema()")[0] == schema
        yield inst
    finally:
        errors: list[BaseException] = []
        if inst is not None:
            try:
                inst.close()
            except Exception as exc:  # noqa: BLE001 — collected, re-raised below
                errors.append(exc)
        if schema is not None:
            try:
                base.execute(f"DROP SCHEMA {schema} CASCADE")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if base is not None:
            try:
                base.close()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        if errors:
            raise RuntimeError(f"isolated-db teardown failed: {errors!r}") from errors[0]


@pytest.fixture
def db(monkeypatch):
    with _isolated_db(monkeypatch) as inst:
        yield inst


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
    done = bpc.apply(db, sha=SHA)
    # The per-rule Counter is the report the operator approves: it must BE the oracle's.
    assert done == Counter(
        r["q3_label"].split("|")[1]
        for _pid, r in seeded
        if not r["q3_label"].startswith("unknown|")
    )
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
    assert sum(bpc.apply(db, sha="fedcba987").values()) == 0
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


@pytest.mark.parametrize(
    ("offset", "held"),
    [(timedelta(hours=1), True), (timedelta(0), True), (timedelta(microseconds=-1), False)],
)
def test_the_proof_horizon_is_exclusive_from_both_sides(db, seeded, offset, held):
    """CONSTRUCTED: a weather_baseline row AT the horizon was written by code the proof
    does not reach (the horizon is the restart onto it), so it is held; one microsecond
    before is labelled. Pins `>=` against `>` and against `<=`."""
    _pid, r = next((p, r) for p, r in seeded if r["q3_label"].startswith("p_yes|weather"))
    pid = str(uuid.uuid4())
    db.execute(
        "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, strategy, "
        "contract_id, predicted_prob, predicted_at, side, record_only) "
        "VALUES (%s, %s, 1, 'weather', %s, %s, 0.5, %s, %s, %s)",
        (pid, r["model_id"], r["strategy"], r["contract_id"] + "X",
         bpc.PROOF_HORIZON + offset, r["side"], r["record_only"]),
    )  # fmt: skip
    counts, _ = bpc.dry_run(db)
    assert counts["unknown|beyond_proof_horizon"] == (1 if held else 0)
    bpc.apply(db, sha=SHA)
    expected = (
        ("unknown", None)
        if held
        else ("p_yes", f"backfill:weather_cell_geometry_207ccb271_running@{SHA}")
    )
    assert _state(db, pid)[:2] == expected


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


# ── a concurrent writer: the batch loops end on an empty PICK, not a short update ───────

#: A concurrent writer, simulated deterministically. The backfill's own UPDATE of a '-RACE'
#: row is skipped (the BEFORE trigger returns NULL), exactly as the 'unknown' (or basis)
#: recheck skips a row another transaction changed after this statement's snapshot. The
#: AFTER STATEMENT trigger then lands that other transaction's write on EXACTLY the rows
#: skipped, so they leave both pick sets. Two raced rows make the old loop fail in ANY pick
#: order: the first skip ends the loop and strands the other raced row (and, depending on
#: the order, the plain one).
_RACE_SQL = (
    "CREATE TABLE itest_pconv_raced (prediction_id uuid PRIMARY KEY)",
    """
CREATE FUNCTION itest_pconv_race_skip() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.contract_id LIKE '%-RACE' AND pg_trigger_depth() = 1 THEN
    INSERT INTO itest_pconv_raced VALUES (OLD.prediction_id) ON CONFLICT DO NOTHING;
    RETURN NULL;
  END IF;
  RETURN NEW;
END $$""",
    "CREATE TRIGGER itest_pconv_race_skip BEFORE UPDATE ON alpha_event_ledger "
    "FOR EACH ROW EXECUTE FUNCTION itest_pconv_race_skip()",
    """
CREATE FUNCTION itest_pconv_race_writer() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF pg_trigger_depth() = 1 THEN
    UPDATE alpha_event_ledger
       SET prob_convention = 'p_yes', prob_convention_basis = 'writer:itest/race'
     WHERE prediction_id IN (SELECT prediction_id FROM itest_pconv_raced);
    DELETE FROM itest_pconv_raced;
  END IF;
  RETURN NULL;
END $$""",
    "CREATE TRIGGER itest_pconv_race_writer AFTER UPDATE ON alpha_event_ledger "
    "FOR EACH STATEMENT EXECUTE FUNCTION itest_pconv_race_writer()",
)
_RACE_DROP = (
    "DROP TRIGGER IF EXISTS itest_pconv_race_writer ON alpha_event_ledger",
    "DROP TRIGGER IF EXISTS itest_pconv_race_skip ON alpha_event_ledger",
    "DROP FUNCTION IF EXISTS itest_pconv_race_writer()",
    "DROP FUNCTION IF EXISTS itest_pconv_race_skip()",
    "DROP TABLE IF EXISTS itest_pconv_raced",
)
_WEATHER_BASIS = f"backfill:weather_cell_geometry_207ccb271_running@{SHA}"


@pytest.fixture
def race_rows(db, seeded):
    """Three post-epoch weather_baseline rows in ONE window: two raced, one plain. The
    triggers are installed by the test, after its setup."""
    _pid, r = next((p, r) for p, r in seeded if r["q3_label"].startswith("p_yes|weather"))
    ids = {}
    for key, suffix, minutes in (("race1", "-RACE", 1), ("race2", "-RACE", 2), ("plain", "", 3)):
        ids[key] = str(uuid.uuid4())
        db.execute(
            "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
            "strategy, contract_id, predicted_prob, predicted_at, side, record_only) "
            "VALUES (%s, %s, 1, 'weather', 'weather_baseline', %s, 0.5, %s, 'yes', TRUE)",
            (ids[key], r["model_id"], f"KXHIGHNY-26SEP20-B7{minutes}{suffix}",
             bpc.WEATHER_EPOCH + timedelta(minutes=minutes)),
        )  # fmt: skip
    try:
        yield ids
    finally:
        for stmt in _RACE_DROP:
            db.execute(stmt)


def _arm_race(db) -> None:
    for stmt in _RACE_SQL:
        db.execute(stmt)


def test_apply_does_not_stop_at_a_batch_a_concurrent_writer_emptied(db, race_rows):
    """RED on bbbb69b80, and on the `if not rows: break` fix: with batch=1 a raced pick comes
    back with an EMPTY update, the loop ended there, and provable rows stayed 'unknown'
    while the report looked complete. The loop must end only on an empty PICK."""
    _arm_race(db)
    done = bpc.apply(db, sha=SHA, batch=1)
    for key in ("race1", "race2"):
        assert _state(db, race_rows[key])[:2] == ("p_yes", "writer:itest/race"), key
    assert _state(db, race_rows["plain"])[:2] == ("p_yes", _WEATHER_BASIS)
    # every other provable fixture row was labelled too; the raced rows are not counted
    assert done["weather_cell_geometry_207ccb271_running"] == 1 + sum(
        1 for r in _rows() if r["q3_label"] == "p_yes|weather_cell_geometry_207ccb271_running"
    )


def test_revert_does_not_stop_at_a_batch_a_concurrent_writer_emptied(db, race_rows):
    """The same hazard on the revert loop: a raced row's basis changes under it."""
    db.execute(
        "UPDATE alpha_event_ledger SET prob_convention = 'p_yes', prob_convention_basis = %s "
        "WHERE prediction_id = ANY(%s::uuid[])",
        (_WEATHER_BASIS, list(race_rows.values())),
    )
    _arm_race(db)
    assert bpc.revert(db, basis=_WEATHER_BASIS, batch=1) == 1
    for key in ("race1", "race2"):
        assert _state(db, race_rows[key])[:2] == ("p_yes", "writer:itest/race"), key
    assert _state(db, race_rows["plain"])[:2] == ("unknown", None)


# ── both sides of every period edge, the oracle being q3's CASE run verbatim ─────────────

#: (domain, strategy, side, record_only, model_id, contract_id, strike_type, edge). Each
#: yields two CONSTRUCTED rows: one microsecond before the edge, and exactly at it.
_EDGES = (
    # crypto ladder: the analysed-period end
    ("crypto", "crypto_full_ladder", "yes", True, "itest_pconv_edge", "KXBTCD-26AUG3016-T100000",
     "less", "2026-08-30T00:00:00Z"),
    # crypto directional: the analysed-period end, for both of its labelling rules
    ("crypto", "directional", "yes", False, "itest_pconv_edge", "KXBTCD-26JUL1617-B100000",
     "between", "2026-07-16T00:00:00Z"),
    ("crypto", "directional", "yes", False, "itest_pconv_edge", "KXBTCD-26JUL1617-T100000",
     "less", "2026-07-16T00:00:00Z"),
    # crypto: q3's own boundaries (the evening expiry fix and its running proof; the
    # lognormal era)
    ("crypto", "crypto_full_ladder", "yes", True, "itest_pconv_edge", "KXBTCD-26JUL1521-T100000",
     "less", "2026-07-15T21:23:49Z"),
    ("crypto", "crypto_full_ladder", "yes", True, "itest_pconv_edge", "KXBTCD-26AUG0221-T100000",
     "less", "2026-08-02T10:48:06.452464Z"),
    ("crypto", "directional", "yes", False, "itest_pconv_edge", "KXBTCD-26JUL1521-B100000",
     "between", "2026-07-14T23:33:16Z"),
    # mlb: the analysed-period end, home and away slot
    ("mlb", "sports_ml", "yes", False, "itest_pconv_edge", "KXMLBGAME-26AUG091410LAAMIN-MIN",
     None, "2026-08-09T00:00:00Z"),
    ("mlb", "sports_ml", "yes", False, "itest_pconv_edge", "KXMLBGAME-26AUG091410LAAMIN-LAA",
     None, "2026-08-09T00:00:00Z"),
    # mlb: the f92 running proof (side 'no', so only the time arm can match)
    ("mlb", "sports_ml", "no", False, "itest_pconv_edge", "KXMLBGAME-26JUL031910LAAMIN-MIN",
     None, "2026-07-03T00:19:40Z"),
    ("mlb", "sports_ml", "no", False, "itest_pconv_edge", "KXMLBGAME-26JUL031910LAAMIN-LAA",
     None, "2026-07-03T00:19:40Z"),
    # nfl_v4: the analysed-period end
    ("nfl", "sports_ml", "yes", False, "nfl_v4", "KXNFLWINS-26-KC", None, "2026-07-09T00:00:00Z"),
)  # fmt: skip


def _ts(literal: str) -> datetime:
    return datetime.fromisoformat(literal.replace("Z", "+00:00")).astimezone(UTC)


def _q3_oracle_sql(keys: list[tuple[str, datetime]]) -> str:
    """q3's CTEs VERBATIM, with one edit: lab also selects contract_id and predicted_at, so
    each label maps back to its row. Run with no parameters (q3's LIKE '%' stay literal)."""
    q3 = Q3.read_text()
    head, tail, anchor = (
        "WITH base AS (",
        "\nSELECT split_part(label",
        ("SELECT domain, strategy, side, record_only,\n  CASE"),
    )
    assert q3.count(head) == q3.count(tail) == q3.count(anchor) == 1
    ctes = q3[q3.index(head) : q3.index(tail)].replace(
        anchor, "SELECT domain, strategy, side, record_only, contract_id, predicted_at,\n  CASE"
    )
    for cid, _at in keys:
        assert re.fullmatch(r"[A-Z0-9-]+", cid), cid  # inlined below
    wanted = ", ".join(sorted({f"'{cid}'" for cid, _at in keys}))
    return (
        ctes + f"\nSELECT contract_id, predicted_at, label FROM lab WHERE contract_id IN ({wanted})"
    )


@pytest.fixture
def edge_rows(db):
    models = sorted({e[4] for e in _EDGES})
    created = []
    for m in models:
        if not db.fetch_one("SELECT 1 FROM model_registry WHERE model_id = %s", (m,)):
            db.execute(
                "INSERT INTO model_registry (model_id, domain, version, path, status) "
                "VALUES (%s, 'test', 1, '/tmp/pconv-backfill', 'candidate')",
                (m,),
            )
            created.append(m)
    rows = []
    for domain, strategy, side, record_only, model, cid, strike, edge in _EDGES:
        for at in (_ts(edge) - timedelta(microseconds=1), _ts(edge)):
            pid = str(uuid.uuid4())
            db.execute(
                "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
                "strategy, contract_id, predicted_prob, predicted_at, side, record_only, "
                "strike_type) VALUES (%s, %s, 1, %s, %s, %s, 0.5, %s, %s, %s, %s)",
                (pid, model, domain, strategy, cid, at, side, record_only, strike),
            )  # fmt: skip
            rows.append((pid, cid, at))
    try:
        yield rows
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE model_id = ANY(%s)", (models,))
        for m in created:
            db.execute("DELETE FROM model_registry WHERE model_id = %s", (m,))


def test_both_sides_of_every_period_edge_get_q3s_label_or_are_held(db, edge_rows):
    """Expected = q3's label for the row, run verbatim in PG, EXCEPT at or past the
    analysed-period end declared for q3's rule, where the proof does not reach and the row
    is held 'unknown'. ACCEPT dies only on an inward move of a bound, REJECT only on an
    outward one, so every edge has a row on each side."""
    ends = {k: _ts(v["lt"]) for k, v in json.loads(PERIOD_ENDS.read_text())["ends"].items()}
    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute(_q3_oracle_sql([(cid, at) for _pid, cid, at in edge_rows]))
        oracle = {(cid, at): label for cid, at, label in cur.fetchall()}
    assert len(oracle) == len(edge_rows)

    bpc.apply(db, sha=SHA)
    seen_held_past_end = 0
    for pid, cid, at in edge_rows:
        label, rule = oracle[(cid, at)].split("|")
        if rule in ends and at >= ends[rule]:
            expected, seen_held_past_end = ("unknown", None), seen_held_past_end + 1
        elif label == "unknown":
            expected = ("unknown", None)
        else:
            expected = (label, f"backfill:{rule}@{SHA}")
        assert _state(db, pid)[:2] == expected, (cid, at.isoformat(), oracle[(cid, at)])
    # the ladder, both directional rules, the two mlb slots, nfl_v4: one row AT each end
    assert seen_held_past_end == 6


# ── main(), driven ────────────────────────────────────────────────────────────────────


def test_main_dry_run_reports_the_oracle_and_writes_nothing(db, seeded, capsys):
    before = [_state(db, pid) for pid, _ in seeded]
    assert bpc.main([]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith(f"PROOF_HORIZON {bpc.PROOF_HORIZON.isoformat()};")
    reported = {
        f"{label}|{rule}": int(n.replace(",", ""))
        for label, rule, n in re.findall(r"^(\S+)\s+(\w+)\s+([\d,]+)$", out, re.MULTILINE)
    }
    expected = Counter(r["q3_label"] for _pid, r in seeded)
    assert reported == dict(expected)
    by_label = Counter()
    for key, n in expected.items():
        by_label[key.split("|")[0]] += n
    assert out.splitlines()[-1] == "totals: " + ", ".join(
        f"{k} {v:,}" for k, v in sorted(by_label.items())
    )
    assert [_state(db, pid) for pid, _ in seeded] == before


def test_main_revert_dry_run_counts_and_writes_nothing(db, seeded, capsys):
    bpc.apply(db, sha=SHA)
    target = f"backfill:weather_cell_geometry_207ccb271_running@{SHA}"
    snapshot = [_state(db, pid) for pid, _ in seeded]
    n = sum(1 for s in snapshot if s[1] == target)
    assert n > 0
    assert bpc.main(["--revert-basis", target]) == 0
    assert capsys.readouterr().out == f"dry-run: would reset {n:,} row(s) stamped {target!r}\n"
    assert [_state(db, pid) for pid, _ in seeded] == snapshot


# ── never clobber, with a REAL concurrent writer: the recheck decides under EPQ ─────────
#
# The trigger race above skips the raced rows whatever the UPDATE's WHERE says, so it tests
# the LOOP, not the recheck. Here connection W holds a writer's relabel of a picked row
# UNCOMMITTED. The backfill statement (in a thread) picks the row from its snapshot, then
# blocks on W's row lock. W commits, and PostgreSQL re-evaluates the UPDATE's WHERE against
# the NEW row version (READ COMMITTED's EvalPlanQual). Only the recheck stops the overwrite.

_WRITER = ("p_yes", "writer:weather_baseline/cell_memo")


def _raw_connection():
    import psycopg2

    from sibyl.db import SibylDatabaseConfig

    return psycopg2.connect(SibylDatabaseConfig.from_env().to_url())


def _race_one_statement(db, pid: str, run_statement) -> Any:
    """W relabels ``pid`` and holds the lock; ``run_statement`` runs in a thread until it
    BLOCKS on W (pg_blocking_pids, polled); then W commits. Returns the statement's
    result. The backfill's own lock_timeout is 3s: a missed handover fails LOUDLY."""
    import threading
    import time

    w = _raw_connection()
    try:
        with w.cursor() as cur:
            cur.execute(
                "UPDATE alpha_event_ledger SET prob_convention = %s, prob_convention_basis = %s "
                "WHERE prediction_id = %s",
                (*_WRITER, pid),
            )
            cur.execute("SELECT pg_backend_pid()")
            w_pid = cur.fetchone()[0]
        out: dict[str, Any] = {}

        def target() -> None:
            try:
                out["result"] = run_statement()
            except BaseException as exc:  # noqa: BLE001 — re-raised in the test thread
                out["error"] = exc

        t = threading.Thread(target=target)
        t.start()
        deadline = time.monotonic() + 2.5
        blocked = False
        while time.monotonic() < deadline and not blocked:
            with w.cursor() as cur:
                cur.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE %s = ANY(pg_blocking_pids(pid)))",
                    (w_pid,),
                )
                blocked = cur.fetchone()[0]
            if not blocked:
                time.sleep(0.005)
        w.commit()
        t.join(timeout=10)
        assert blocked, "the backfill statement never blocked on W: the race did not happen"
        assert not t.is_alive()
        if "error" in out:
            raise out["error"]
        return out["result"]
    finally:
        w.close()


def _weather_row(db, seeded, *, minutes: int) -> str:
    _pid, r = next((p, r) for p, r in seeded if r["q3_label"].startswith("p_yes|weather"))
    pid = str(uuid.uuid4())
    db.execute(
        "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
        "strategy, contract_id, predicted_prob, predicted_at, side, record_only) "
        "VALUES (%s, %s, 1, 'weather', 'weather_baseline', %s, 0.5, %s, 'yes', TRUE)",
        (pid, r["model_id"], f"KXHIGHNY-26SEP20-B8{minutes}",
         bpc.WEATHER_EPOCH + timedelta(minutes=minutes)),
    )  # fmt: skip
    return pid


_EPOCH_DAY = (
    bpc.WEATHER_EPOCH.replace(hour=0, minute=0, second=0, microsecond=0),
    bpc.WEATHER_EPOCH.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1),
)


def test_apply_never_overwrites_a_label_a_writer_committed_mid_statement(db, seeded):
    """RED with APPLY's `AND a.prob_convention = 'unknown'` recheck deleted: the backfill
    overwrote the writer's committed label with its own."""
    pid = _weather_row(db, seeded, minutes=1)
    picked, rules = _race_one_statement(
        db, pid,
        lambda: bpc._apply_batch(
            db, "weather", *_EPOCH_DAY, horizon=bpc.PROOF_HORIZON, batch=1, sha=SHA
        ),
    )  # fmt: skip
    assert (picked, rules) == (1, [])  # picked from the snapshot, then skipped
    assert _state(db, pid)[:2] == _WRITER


def test_revert_never_resets_a_label_a_writer_committed_mid_statement(db, seeded):
    """RED with REVERT's `AND a.prob_convention_basis = %(basis)s` recheck deleted: the
    revert wiped the writer's committed label back to ('unknown', NULL)."""
    pid = _weather_row(db, seeded, minutes=1)
    basis = f"backfill:weather_cell_geometry_207ccb271_running@{SHA}"
    db.execute(
        "UPDATE alpha_event_ledger SET prob_convention = 'p_yes', prob_convention_basis = %s "
        "WHERE prediction_id = %s",
        (basis, pid),
    )
    picked, reset = _race_one_statement(
        db, pid, lambda: bpc._revert_batch(db, "weather", *_EPOCH_DAY, basis=basis, batch=1)
    )
    assert (picked, reset) == (1, 0)
    assert _state(db, pid)[:2] == _WRITER


# ── one statement takes exactly `batch` rows ──────────────────────────────────────────


def test_one_statement_takes_exactly_batch_rows(db, seeded):
    """batch=1 over three eligible rows: each statement picks and writes ONE, for apply and
    for revert. The loop's end state cannot see the batch size (`LIMIT %(batch)s + 1`
    survived round 2's substring pin)."""
    pids = [_weather_row(db, seeded, minutes=m) for m in (1, 2, 3)]
    basis = f"backfill:weather_cell_geometry_207ccb271_running@{SHA}"
    applied = [
        bpc._apply_batch(db, "weather", *_EPOCH_DAY, horizon=bpc.PROOF_HORIZON, batch=1, sha=SHA)
        for _ in range(4)
    ]
    rule = "weather_cell_geometry_207ccb271_running"
    assert applied == [(1, [rule]), (1, [rule]), (1, [rule]), (0, [])]
    assert all(_state(db, pid)[:2] == ("p_yes", basis) for pid in pids)
    reverted = [
        bpc._revert_batch(db, "weather", *_EPOCH_DAY, basis=basis, batch=1) for _ in range(4)
    ]
    assert reverted == [(1, 1), (1, 1), (1, 1), (0, 0)]


# ── a live writer's lock is never waited on indefinitely ──────────────────────────────


@pytest.mark.parametrize("statement", ["apply", "revert"])
def test_a_held_lock_fails_the_statement_fast_and_writes_nothing(db, seeded, statement):
    """W takes a picked row's lock and does NOT commit. One backfill statement (the locked
    row plus a free one, batch=2) must give up with PostgreSQL's lock-timeout error
    (SQLSTATE 55P03) inside its `SET LOCAL lock_timeout`, and roll back WHOLE: neither row
    stays changed. Without the lock_timeout the statement would block until W releases the row
    (at most statement_timeout, 120s). Nothing kills it: the test's 15s ``join`` only DETECTS
    that it is still waiting (``waited_forever``), and W's rollback in ``finally`` is what
    releases it, after which the test fails."""
    import threading
    import time

    import psycopg2.errors

    locked = _weather_row(db, seeded, minutes=1)
    free = _weather_row(db, seeded, minutes=2)
    basis = f"backfill:weather_cell_geometry_207ccb271_running@{SHA}"
    if statement == "revert":
        db.execute(
            "UPDATE alpha_event_ledger SET prob_convention = 'p_yes', prob_convention_basis = %s "
            "WHERE prediction_id = ANY(%s::uuid[])",
            (basis, [locked, free]),
        )
    before = {pid: _state(db, pid) for pid in (locked, free)}

    def run():
        if statement == "apply":
            return bpc._apply_batch(
                db, "weather", *_EPOCH_DAY, horizon=bpc.PROOF_HORIZON, batch=2, sha=SHA
            )
        return bpc._revert_batch(db, "weather", *_EPOCH_DAY, basis=basis, batch=2)

    w = _raw_connection()
    out: dict[str, Any] = {}
    t: threading.Thread | None = None
    waited_forever = False
    try:
        with w.cursor() as cur:  # the live writer: holds the row, never commits
            cur.execute(
                "UPDATE alpha_event_ledger SET predicted_prob = predicted_prob "
                "WHERE prediction_id = %s",
                (locked,),
            )

        def target() -> None:
            t0 = time.monotonic()
            try:
                out["result"] = run()
            except BaseException as exc:  # noqa: BLE001 — asserted below
                out["error"] = exc
            out["elapsed"] = time.monotonic() - t0

        t = threading.Thread(target=target)
        t.start()
        t.join(timeout=15)
        waited_forever = t.is_alive()
    finally:
        w.rollback()
        w.close()
    if t is not None:
        t.join(timeout=30)
    assert not waited_forever, "the backfill waited >15s on a live writer's lock"
    assert isinstance(out.get("error"), psycopg2.errors.LockNotAvailable), out
    assert out["elapsed"] < 10, out["elapsed"]
    assert {pid: _state(db, pid) for pid in (locked, free)} == before  # nothing written


@pytest.mark.parametrize(("ci", "outcome"), [("true", "fail"), (None, "skip")])
def test_an_unreachable_database_fails_in_ci_and_skips_only_locally(monkeypatch, ci, outcome):
    """No database (or none at 071) is the ONLY skip left, and in CI it is a failure: a
    green CI must have RUN this suite."""
    if ci is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci)
    expected = pytest.fail.Exception if outcome == "fail" else pytest.skip.Exception
    # Catch ANY outcome and check its exact type: a Skipped escaping `pytest.raises(Failed)`
    # would mark THIS test skipped, the very silent skip it guards against (sweep I4).
    with pytest.raises(BaseException) as raised:
        _unavailable("no database")
    assert type(raised.value) is expected, type(raised.value)
    assert "no database" in str(raised.value)


@pytest.mark.parametrize("read_only", [False, True])
def test_every_tool_transaction_is_time_bounded_and_only_locally(db, read_only):
    """Inside the tool's transaction (`_begin`, used by every dry-run, apply and revert
    statement) neither statement_timeout nor lock_timeout is '0' (unlimited). The session
    default measured on the dev and CI databases IS '0', with no role or database override,
    so deleting a `SET LOCAL` line reads '0' here. The values are a tolerance, not the
    contract. And they are LOCAL: after the transaction the pooled connection is back to
    its default, so nothing leaks to later statements."""

    def show() -> tuple[str, str]:
        with db.transaction() as conn, conn.cursor() as cur:
            cur.execute("SHOW statement_timeout")
            st = cur.fetchone()[0]
            cur.execute("SHOW lock_timeout")
            return st, cur.fetchone()[0]

    before = show()
    # precondition: with a non-zero default a deleted SET LOCAL would still read non-zero here
    assert before == ("0", "0"), f"this database sets its own default timeouts: {before}"
    with db.transaction() as conn, conn.cursor() as cur:
        bpc._begin(cur, read_only=read_only)
        cur.execute("SHOW statement_timeout")
        inside_st = cur.fetchone()[0]
        cur.execute("SHOW lock_timeout")
        inside_lt = cur.fetchone()[0]
    assert "0" not in (inside_st, inside_lt), (inside_st, inside_lt)
    assert show() == before


def _schema_exists(name: str) -> bool:
    import psycopg2

    from sibyl.db import SibylDatabaseConfig

    conn = psycopg2.connect(
        SibylDatabaseConfig.from_env().to_url(), options="-c search_path=public"
    )
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = %s)", (name,))
            return cur.fetchone()[0]
    finally:
        conn.close()


def test_the_schema_is_dropped_even_when_closing_the_pool_fails(monkeypatch):
    """TEARDOWN is exception-safe: when the isolated pool's close() raises, the schema is
    still dropped and the base connection still closed, and the failure is RE-RAISED, not
    swallowed. On CI's shared database a skipped DROP would leak a schema per test."""
    from sibyl.db import SibylDatabase

    real_close = SibylDatabase.close
    closed: list[object] = []

    def close_failing_first(self) -> None:
        closed.append(self)
        if len(closed) == 1:  # the isolated pool is closed first
            raise RuntimeError("pool close failed")
        real_close(self)

    monkeypatch.setattr(SibylDatabase, "close", close_failing_first)
    schema = None
    with pytest.raises(RuntimeError, match="pool close failed"):
        with _isolated_db(monkeypatch) as inst:
            schema = inst.fetch_one("SELECT current_schema()")[0]
            assert _schema_exists(schema)
    assert schema is not None and not _schema_exists(schema)
    assert len(closed) == 2  # the base connection was closed too


def test_a_failing_availability_probe_still_closes_the_base_connection(monkeypatch):
    """The probe path: `SELECT 1` raises, the fixture skips (locally), and the base
    connection it opened is still closed. No schema was created, so none is dropped."""
    from sibyl.db import SibylDatabase

    monkeypatch.delenv("CI", raising=False)
    closed: list[object] = []
    monkeypatch.setattr(SibylDatabase, "close", lambda self: closed.append(self))

    def probe_fails(self, query, params=None):
        raise RuntimeError("probe failed")

    monkeypatch.setattr(SibylDatabase, "fetch_one", probe_fails)
    with pytest.raises(BaseException) as raised:
        with _isolated_db(monkeypatch):
            pytest.fail("the body must not run")
    assert type(raised.value) is pytest.skip.Exception, type(raised.value)
    assert len(closed) == 1


# ── the isolation itself ──────────────────────────────────────────────────────────────


def test_the_suite_is_isolated_from_the_shared_ledger(db, seeded):
    """A row that a CONCURRENT test writes to the shared ledger (another xdist worker, on a
    connection with the default search_path) is neither counted by the dry run nor labelled
    by apply, and is untouched afterwards. It is a provable weather_baseline row, so on the
    shared table the tool WOULD label it. RED with the search_path setup removed."""
    import psycopg2

    from sibyl.db import SibylDatabaseConfig

    # `options` overrides the PGOPTIONS this test process now carries: the default path
    pub = psycopg2.connect(SibylDatabaseConfig.from_env().to_url(), options="-c search_path=public")
    model = f"itest_pconv_foreign_{uuid.uuid4().hex[:8]}"
    pid = str(uuid.uuid4())
    try:
        with pub, pub.cursor() as cur:
            cur.execute("SELECT current_schema()")
            assert cur.fetchone()[0] == "public"
            cur.execute(
                "INSERT INTO model_registry (model_id, domain, version, path, status) "
                "VALUES (%s, 'test', 1, '/tmp/pconv-foreign', 'candidate')",
                (model,),
            )
            cur.execute(
                "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
                "strategy, contract_id, predicted_prob, predicted_at, side, record_only) "
                "VALUES (%s, %s, 1, 'weather', 'weather_baseline', 'KXHIGHNY-26SEP21-B75F', 0.5, "
                "%s, 'yes', TRUE)",
                (pid, model, bpc.WEATHER_EPOCH + timedelta(hours=2)),
            )
        counts, _ = bpc.dry_run(db)
        assert dict(counts) == dict(Counter(r["q3_label"] for _p, r in seeded))
        done = bpc.apply(db, sha=SHA)
        assert done == Counter(
            r["q3_label"].split("|")[1]
            for _p, r in seeded
            if not r["q3_label"].startswith("unknown|")
        )
        with pub, pub.cursor() as cur:
            cur.execute(
                "SELECT prob_convention, prob_convention_basis FROM alpha_event_ledger "
                "WHERE prediction_id = %s",
                (pid,),
            )
            assert cur.fetchone() == ("unknown", None)
    finally:
        with pub, pub.cursor() as cur:
            cur.execute("DELETE FROM alpha_event_ledger WHERE prediction_id = %s", (pid,))
            cur.execute("DELETE FROM model_registry WHERE model_id = %s", (model,))
        pub.close()
