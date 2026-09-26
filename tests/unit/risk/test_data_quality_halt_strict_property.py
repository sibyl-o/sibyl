"""The strict halt read as a PROPERTY: order-free, and equal to an oracle.

Adopted from the S2' round-4 verify (tau). The PR's example tests could not tell the
order-free read from one that raises at the first unreadable row of some kinds (an
unparseable string, a non-object payload): those mutants survived them. Every
permutation of every row set can.

Rows are built by CATEGORY, and the oracle is computed from the category and from the
datetimes the builder chose, never by calling the module's own helpers:

  strict answer = True if any readable row overlaps [start, end] (inclusive), else
                  HaltHistoryUnreadable if any row is unreadable, else False,

and it must be the same for EVERY permutation of the rows. The default (strict=False)
read has its own properties below.
"""

from __future__ import annotations

import itertools
import json
import random
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from sibyl.risk import data_quality_halt as H

START = datetime(2026, 6, 10, tzinfo=UTC)
END = datetime(2026, 6, 20, tzinfo=UTC)

R_OVER, R_NON = "readable-overlap", "readable-non-overlap"
U_SPAN, U_NONOBJ, U_GARBAGE, U_NOSTART = (
    "unreadable-span",
    "non-object",
    "json-garbage",
    "missing-start",
)
CATS = (R_OVER, R_NON, U_SPAN, U_NONOBJ, U_GARBAGE, U_NOSTART)
UNREADABLE = {U_SPAN, U_NONOBJ, U_GARBAGE, U_NOSTART}


def _iso(dt: datetime, *, naive: bool = False, offset: int | None = None) -> str:
    if offset is not None:
        return dt.astimezone(timezone(timedelta(hours=offset))).isoformat()
    return dt.replace(tzinfo=None).isoformat() if naive else dt.isoformat()


def _span_row(rng: random.Random, h0: datetime, h1: datetime) -> dict:
    """A READABLE row whose span is exactly [h0, h1], in one of several encodings."""
    enc = rng.randrange(6)
    if enc == 0:  # plain JSONB dict, aware strings
        payload: Any = {"env": "paper", "halted_at": _iso(h0), "expires_at": _iso(h1)}
        return {"payload": payload, "created_at": h0}
    if enc == 1:  # naive strings (read as UTC)
        payload = {
            "env": "paper",
            "halted_at": _iso(h0, naive=True),
            "expires_at": _iso(h1, naive=True),
        }
        return {"payload": payload, "created_at": h0.replace(tzinfo=None)}
    if enc == 2:  # offset strings
        payload = {
            "env": "paper",
            "halted_at": _iso(h0, offset=5),
            "expires_at": _iso(h1, offset=-3),
        }
        return {"payload": payload, "created_at": h0}
    if enc == 3:  # a JSON string (the defensive path)
        payload = json.dumps({"env": "paper", "halted_at": _iso(h0), "expires_at": _iso(h1)})
        return {"payload": payload, "created_at": h0}
    if enc == 4:  # start from created_at (halted_at missing)
        return {"payload": {"env": "paper", "expires_at": _iso(h1)}, "created_at": h0}
    # start from created_at (halted_at unparseable)
    payload = {"env": "paper", "halted_at": "garbage", "expires_at": _iso(h1)}
    return {"payload": payload, "created_at": h0}


def _make(cat: str, rng: random.Random) -> dict:
    if cat == R_OVER:
        kind = rng.randrange(5)
        if kind == 0:  # inside
            h0 = START + timedelta(days=rng.randint(0, 8), hours=rng.randint(1, 20))
            h1 = h0 + timedelta(hours=rng.randint(1, 30))
        elif kind == 1:  # straddles start
            h0 = START - timedelta(hours=rng.randint(1, 40))
            h1 = START + timedelta(hours=rng.randint(1, 40))
        elif kind == 2:  # straddles end
            h0 = END - timedelta(hours=rng.randint(1, 40))
            h1 = END + timedelta(hours=rng.randint(1, 40))
        elif kind == 3:  # touches start exactly (inclusive)
            h0 = START - timedelta(hours=rng.randint(1, 40))
            h1 = START
        else:  # touches end exactly (inclusive)
            h0 = END
            h1 = END + timedelta(hours=rng.randint(1, 40))
        return _span_row(rng, h0, h1)
    if cat == R_NON:
        if rng.random() < 0.5:  # entirely before
            h1 = START - timedelta(hours=rng.randint(1, 200))
            h0 = h1 - timedelta(hours=rng.randint(1, 30))
        else:  # entirely after
            h0 = END + timedelta(hours=rng.randint(1, 200))
            h1 = h0 + timedelta(hours=rng.randint(1, 30))
        return _span_row(rng, h0, h1)
    t0 = START + timedelta(days=rng.randint(1, 8))
    if cat == U_SPAN:
        return rng.choice(
            [
                {"payload": {"env": "paper", "halted_at": _iso(t0)}, "created_at": t0},
                {
                    "payload": {"env": "paper", "halted_at": _iso(t0), "expires_at": "soon"},
                    "created_at": t0,
                },
                {
                    "payload": {"env": "paper", "halted_at": _iso(t0), "expires_at": None},
                    "created_at": t0,
                },
                {
                    "payload": {"env": "paper", "halted_at": _iso(t0), "expires_at": 12345},
                    "created_at": t0,
                },
                {"payload": json.dumps({"env": "paper", "halted_at": _iso(t0)}), "created_at": t0},
                {"payload": None, "created_at": t0},
                {"payload": {}, "created_at": t0},
                {"payload": "", "created_at": t0},
            ]
        )
    if cat == U_NONOBJ:
        return rng.choice(
            [
                {"payload": ["halted"], "created_at": t0},
                {"payload": '["halted"]', "created_at": t0},
                {"payload": '"halted"', "created_at": t0},
                {"payload": "123", "created_at": t0},
                {"payload": "null", "created_at": t0},
                {"payload": "true", "created_at": t0},
                {"payload": 7, "created_at": t0},
            ]
        )
    if cat == U_GARBAGE:
        return rng.choice(
            [
                {"payload": "{not json", "created_at": t0},
                {"payload": '{"halted_at": ', "created_at": t0},
                {"payload": "halted", "created_at": t0},
            ]
        )
    assert cat == U_NOSTART
    expires = _iso(t0 + timedelta(hours=2))
    return rng.choice(
        [
            {"payload": {"env": "paper", "expires_at": expires}, "created_at": None},
            {
                "payload": {"env": "paper", "halted_at": "x", "expires_at": expires},
                "created_at": None,
            },
            {"payload": json.dumps({"env": "paper", "expires_at": expires}), "created_at": None},
        ]
    )


def _oracle(cats: list[str]) -> str:
    if R_OVER in cats:
        return "True"
    if any(c in UNREADABLE for c in cats):
        return "RAISE"
    return "False"


class _Db:
    def __init__(self, rows: Any = None) -> None:
        self.rows = rows

    def fetch_all_dicts(self, q: str, p: Any) -> Any:
        return self.rows


def _read(rows: list[dict], *, strict: bool) -> str:
    try:
        got = H.was_halted_during(
            _Db([dict(r) for r in rows]), domain="weather", start=START, end=END, strict=strict
        )
    except H.HaltHistoryUnreadable:
        return "RAISE"
    except Exception as exc:  # noqa: BLE001 — any other exception is a distinct answer
        return f"OTHER:{type(exc).__name__}"
    return str(got)


def _sets(seed: int, cats: tuple[str, ...] = CATS) -> list[list[tuple[str, dict]]]:
    rng = random.Random(seed)
    out = []
    # exhaustive over category multisets of size 0..3
    for k in range(4):
        for combo in itertools.combinations_with_replacement(cats, k):
            for _ in range(3):
                out.append([(c, _make(c, rng)) for c in combo])
    # random larger sets
    for _ in range(120):
        k = rng.randint(4, 6)
        out.append([(c, _make(c, rng)) for c in (rng.choice(cats) for _ in range(k))])
    return out


@pytest.mark.parametrize("seed", range(4))
def test_the_strict_read_is_order_free_and_matches_the_oracle(seed: int) -> None:
    tally: Counter = Counter()
    for rows in _sets(seed):
        cats = [c for c, _ in rows]
        want = _oracle(cats)
        for perm in itertools.permutations(rows):
            got = _read([r for _, r in perm], strict=True)
            assert got == want, (want, got, [c for c, _ in perm], [r for _, r in perm])
        tally[want] += 1
    assert tally["True"] and tally["False"] and tally["RAISE"], tally


def test_each_unreadable_category_raises_alone_and_is_true_beside_an_overlap() -> None:
    """Every variant of every unreadable category: alone, a raise; before AND after a
    readable overlapping row, True; before and after a readable non-overlapping row, a
    raise."""
    rng = random.Random(99)
    for cat in sorted(UNREADABLE):
        for _ in range(40):
            bad = _make(cat, rng)
            over, non = _make(R_OVER, rng), _make(R_NON, rng)
            assert _read([bad], strict=True) == "RAISE", (cat, bad)
            assert _read([bad, over], strict=True) == "True", (cat, bad, over)
            assert _read([over, bad], strict=True) == "True", (cat, bad, over)
            assert _read([bad, non], strict=True) == "RAISE", (cat, bad, non)
            assert _read([non, bad], strict=True) == "RAISE", (cat, bad, non)


# ── the default (strict=False) read ─────────────────────────────────────────────────────


@pytest.mark.parametrize("seed", range(2))
def test_the_default_read_fails_open_and_is_order_free_without_non_objects(seed: int) -> None:
    """Every other domain's read: with no non-object payload, True iff a readable row
    overlaps, in every order. An unreadable span, unparseable JSON or a missing start is
    "no halt" there (fail-open), never a raise."""
    tally: Counter = Counter()
    for rows in _sets(100 + seed, tuple(c for c in CATS if c != U_NONOBJ)):
        want = str(R_OVER in [c for c, _ in rows])
        for perm in itertools.permutations(rows):
            assert _read([r for _, r in perm], strict=False) == want, [c for c, _ in perm]
        tally[want] += 1
    assert tally["True"] and tally["False"], tally


def test_the_default_read_never_reads_a_non_object_payload_as_no_halt() -> None:
    """Pinned as it is (pre-existing, KEY_CLASSES says so): on the default read a payload
    that is, or decodes to, a non-empty non-object raises AttributeError. It is never read
    as "no halt". Making it fail open instead is a decision, and this test says where."""
    rng = random.Random(7)
    for _ in range(40):
        bad = _make(U_NONOBJ, rng)
        assert _read([bad], strict=False) == "OTHER:AttributeError", bad
