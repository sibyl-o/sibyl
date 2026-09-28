"""Real Postgres for migration 071: the fail-closed label is a property of the SCHEMA.

The unit tests prove the writer. These prove what the writer cannot:

- a row inserted by ANY path that omits the column (a stale daemon still running pre-071
  code, an operator's hand-written INSERT, a future writer) reads ``'unknown'``;
- the CHECKs refuse a label outside the vocabulary and a non-default label without
  provenance;
- both constraints ended VALIDATED, not merely added ``NOT VALID``.
"""

from __future__ import annotations

import itertools
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

pytestmark = pytest.mark.integration

_INSERT = (
    "INSERT INTO alpha_event_ledger ("
    "  prediction_id, model_id, model_version, domain, strategy, contract_id, "
    "  predicted_prob, predicted_at{extra_cols}"
    ") VALUES (%s, %s, %s, 'weather', 'directional', %s, 0.4, %s{extra_vals})"
)


@pytest.fixture
def db():
    try:
        from sibyl.db import SibylDatabase
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"sibyl.db import failed: {exc}")
    try:
        inst = SibylDatabase.from_env()
        inst.fetch_one("SELECT 1")
    except Exception as exc:  # noqa: BLE001 — the skip path needs a broad catch
        pytest.skip(f"devdb unavailable: {exc}")
    have = inst.fetch_one(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'alpha_event_ledger' AND column_name = 'prob_convention'"
    )[0]
    if have == 0:
        pytest.skip("migration 071 not applied on the dev DB")
    return inst


@pytest.fixture
def model_id(db):
    mid = f"pconv_integ_{uuid.uuid4().hex[:8]}"
    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'weather', 1, '/tmp/pconv-integ', 'candidate')",
        (mid,),
    )
    try:
        yield mid
    finally:
        db.execute("DELETE FROM alpha_event_ledger WHERE model_id = %s", (mid,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (mid,))


#: Each insert's own strike. The natural key is UNIQUE (model_id, model_version,
#: contract_id, predicted_at) (migration 039) and every insert shares one predicted_at, so
#: the contract must differ per insert: a strike drawn from 90 values collided 1 time in 90
#: per pair (#2386's CI run 36335456443). A counter cannot repeat within a process, and
#: each test has its own model_id. Still a well-formed B-strike weather ticker.
_STRIKES = itertools.count(1)


def _insert(db, model_id: str, **cols: Any) -> str:
    pid = str(uuid.uuid4())
    extra_cols = "".join(f", {c}" for c in cols)
    extra_vals = "".join(", %s" for _ in cols)
    db.execute(
        _INSERT.format(extra_cols=extra_cols, extra_vals=extra_vals),
        (pid, model_id, 1, f"KXHIGHNY-26AUG27-B{next(_STRIKES)}.5",
         datetime(2026, 8, 26, 12, 0, tzinfo=UTC), *cols.values()),
    )  # fmt: skip
    return pid


def _label(db, pid: str) -> tuple[str, str | None]:
    row = db.fetch_one(
        "SELECT prob_convention, prob_convention_basis FROM alpha_event_ledger "
        "WHERE prediction_id = %s",
        (pid,),
    )
    return row[0], row[1]


def test_a_row_that_omits_the_columns_reads_unknown(db, model_id):
    """The stale-daemon case: pre-071 code writes the pre-071 column list."""
    pid = _insert(db, model_id)
    assert _label(db, pid) == ("unknown", None)


@pytest.mark.parametrize("value", ["p_side", "P_YES", "", "yes"])
def test_the_check_refuses_a_label_outside_the_vocabulary(db, model_id, value):
    with pytest.raises(Exception, match="ael_prob_convention_valid"):
        _insert(db, model_id, prob_convention=value, prob_convention_basis="writer:test")


@pytest.mark.parametrize("value", ["p_yes", "not_p_yes", "not_probability"])
def test_the_check_refuses_a_non_default_label_without_provenance(db, model_id, value):
    with pytest.raises(Exception, match="ael_prob_convention_basis_required"):
        _insert(db, model_id, prob_convention=value)


@pytest.mark.parametrize("value", ["p_yes", "not_probability"])
@pytest.mark.parametrize("basis", ["", "   ", "\t", " \n\r\t "])
def test_the_check_refuses_a_blank_basis(db, model_id, value, basis):
    """#2330 round 1: `basis IS NOT NULL` alone admitted '' and whitespace, a non-default
    label with an empty reason."""
    with pytest.raises(Exception, match="ael_prob_convention_basis_required"):
        _insert(db, model_id, prob_convention=value, prob_convention_basis=basis)


def test_unknown_with_or_without_a_basis_is_accepted(db, model_id):
    assert _label(db, _insert(db, model_id, prob_convention="unknown")) == ("unknown", None)
    pid = _insert(db, model_id, prob_convention="unknown", prob_convention_basis="writer:x")
    assert _label(db, pid) == ("unknown", "writer:x")


def test_a_declared_p_yes_lands_through_the_real_writer(db, model_id):
    from sibyl.learning.alpha_event_ledger import AlphaEventLedger, mint_signal_provenance
    from sibyl.markets.base import Side
    from sibyl.trading.signal import Signal

    sig = Signal(
        contract_id="KXHIGHNY-26AUG27-B80.5",
        side=Side.NO,
        quantity=1,
        price_cents=40,
        edge_cents=5,
        model_prob=0.7,
        confidence=0.7,
        strategy="directional",
        domain="weather",
        metadata={
            "forecast_prob": 0.3,
            "prob_convention": "p_yes",
            "prob_convention_basis": "writer:directional/weather.partition_cell_mass",
        },
    )
    mint_signal_provenance(sig, model_id=model_id, model_version=1, model_dir=None, regime_id="1")
    pid = AlphaEventLedger(db=db).record_prediction(sig)
    assert pid is not None
    assert _label(db, pid) == ("p_yes", "writer:directional/weather.partition_cell_mass")


def test_both_constraints_are_validated(db):
    rows = db.fetch_all_dicts(
        "SELECT conname, convalidated FROM pg_constraint "
        "WHERE conrelid = 'alpha_event_ledger'::regclass "
        "AND conname IN ('ael_prob_convention_valid', 'ael_prob_convention_basis_required')"
    )
    assert {r["conname"]: r["convalidated"] for r in rows} == {
        "ael_prob_convention_valid": True,
        "ael_prob_convention_basis_required": True,
    }


def test_the_column_default_is_unknown_and_never_p_yes(db):
    (default,) = db.fetch_one(
        "SELECT column_default FROM information_schema.columns "
        "WHERE table_name = 'alpha_event_ledger' AND column_name = 'prob_convention'"
    )
    assert default == "'unknown'::text"


def test_any_number_of_inserts_under_one_model_never_collide(db, model_id):
    """The flake, made deterministic: every `_insert` shares one predicted_at, so the
    natural key (model_id, model_version, contract_id, predicted_at) differs only by the
    contract. 91 inserts into 90 strikes collide by pigeonhole (UniqueViolation on
    alpha_event_ledger_natural_key); with a strike per insert all 91 land."""
    pids = [_insert(db, model_id) for _ in range(91)]
    assert len(set(pids)) == 91
    n = db.fetch_one("SELECT count(*) FROM alpha_event_ledger WHERE model_id = %s", (model_id,))
    assert n[0] == 91
