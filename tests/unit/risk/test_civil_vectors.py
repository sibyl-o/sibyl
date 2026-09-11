"""Shared civil-day reference vectors — Python side.

Reads ``tests/shared_test_vectors/civil_day_reference.json`` and checks that
:mod:`sibyl.civil` answers "which day does this instant belong to" exactly as
OCaml's ``Sibyl_risk.Civil`` does. The matching OCaml test is
``ocaml/test/test_civil_day.ml``, and it reads the SAME file.

Both halves of the risk ladder derive a daily-loss day, and OCaml's ``gated.ml``
makes the ladder a compile-time contract, so the two are expected to agree. A
parity check written separately in each language would only restate that
language's behaviour. One file with two readers leaves drift nowhere to hide.

The file is generated from this module, which is the reference implementation.
So these assertions are not a second opinion on the arithmetic — the OCaml test
is. What they pin here is that the vectors still describe THIS code: if someone
changes a rule in ``sibyl.civil`` without regenerating, Python goes red first and
names the rule that moved.

If a vector fails, one of the two implementations is wrong. Do not edit a vector
to make a test pass without first establishing which.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from sibyl.civil import Basis, civil_day

VECTORS = (
    Path(__file__).resolve().parents[3]
    / "tests"
    / "shared_test_vectors"
    / "civil_day_reference.json"
)


@pytest.fixture(scope="module")
def doc() -> dict:
    assert VECTORS.is_file(), f"missing shared vectors at {VECTORS}"
    return json.loads(VECTORS.read_text())


def _instant(iso: str) -> dt.datetime:
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))


def test_the_vector_set_is_not_trivially_small(doc):
    """A parity file that silently emptied would report green in both languages."""
    assert len(doc["vectors"]) >= 10


def test_every_declared_basis_appears(doc):
    """Guards the way a vector file actually drifts: a basis is added to both
    implementations and the vectors keep passing by never mentioning it."""
    covered = {b for v in doc["vectors"] for b in v["days"]}
    assert covered == {b.name for b in Basis}


def test_each_vector_matches_this_implementation(doc):
    wrong: list[str] = []
    for v in doc["vectors"]:
        inst = _instant(v["instant"])
        for basis_name, expected in v["days"].items():
            got = civil_day(inst, Basis[basis_name]).isoformat()
            if got != expected:
                wrong.append(
                    f"{v['instant']} @ {basis_name}: vector {expected}, code {got}  ({v['why']})"
                )
    assert not wrong, "vectors disagree with sibyl.civil:\n  " + "\n  ".join(wrong)


def test_the_vectors_actually_discriminate(doc):
    """The check the other three cannot make.

    Every assertion above passes against a set of vectors on which all five bases
    happen to agree — a file of midday timestamps would be green and worthless.
    At least one vector must separate Eastern from UTC, and at least one must
    separate the CME trade date from a plain Chicago civil day, or the file is
    not testing the thing it exists to test.
    """
    et_vs_utc = [v for v in doc["vectors"] if v["days"]["KALSHI_ET"] != v["days"]["VENUE_UTC"]]
    assert et_vs_utc, "no vector separates Eastern from UTC — the defect under test"

    cme_vs_utc = [
        v for v in doc["vectors"] if v["days"]["CME_TRADE_DATE"] != v["days"]["VENUE_UTC"]
    ]
    assert cme_vs_utc, "no vector exercises the CME session offset"


def test_the_eastern_bases_are_distinct_members_even_though_the_rule_is_shared(doc):
    """``KALSHI_ET`` and ``NYSE_SESSION`` carry the same rule and must agree on
    every vector — but they are separate names, and the first version of
    ``civil.py`` collapsed them into one member because ``Enum`` aliases equal
    values. The vectors would not have caught that on their own, so it is
    asserted directly."""
    for v in doc["vectors"]:
        assert v["days"]["KALSHI_ET"] == v["days"]["NYSE_SESSION"], v["instant"]
    assert Basis.KALSHI_ET is not Basis.NYSE_SESSION
    assert Basis.VENUE_UTC is not Basis.INTERNAL_UTC
    assert len(list(Basis)) == 5
