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
import logging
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


def _span_rows(h0: datetime, h1: datetime) -> list[dict]:
    """Every encoding of a READABLE row whose span is exactly [h0, h1]."""
    return [
        # plain JSONB dict, aware strings
        {
            "payload": {"env": "paper", "halted_at": _iso(h0), "expires_at": _iso(h1)},
            "created_at": h0,
        },
        # naive strings (read as UTC)
        {
            "payload": {
                "env": "paper",
                "halted_at": _iso(h0, naive=True),
                "expires_at": _iso(h1, naive=True),
            },
            "created_at": h0.replace(tzinfo=None),
        },
        # offset strings
        {
            "payload": {
                "env": "paper",
                "halted_at": _iso(h0, offset=5),
                "expires_at": _iso(h1, offset=-3),
            },
            "created_at": h0,
        },
        # a JSON string (the defensive path)
        {
            "payload": json.dumps({"env": "paper", "halted_at": _iso(h0), "expires_at": _iso(h1)}),
            "created_at": h0,
        },
        # start from created_at (halted_at missing)
        {"payload": {"env": "paper", "expires_at": _iso(h1)}, "created_at": h0},
        # start from created_at (halted_at unparseable)
        {
            "payload": {"env": "paper", "halted_at": "garbage", "expires_at": _iso(h1)},
            "created_at": h0,
        },
    ]


def _span_row(rng: random.Random, h0: datetime, h1: datetime) -> dict:
    """A READABLE row whose span is exactly [h0, h1], in one of the encodings."""
    return _span_rows(h0, h1)[rng.randrange(6)]


def _unreadable_variants(cat: str, t0: datetime) -> list[dict]:
    """Every concrete variant of one UNREADABLE category, around ``t0``."""
    if cat == U_SPAN:
        return [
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
    if cat == U_NONOBJ:
        return [
            {"payload": ["halted"], "created_at": t0},
            {"payload": '["halted"]', "created_at": t0},
            {"payload": '"halted"', "created_at": t0},
            {"payload": "123", "created_at": t0},
            {"payload": "null", "created_at": t0},
            {"payload": "true", "created_at": t0},
            {"payload": 7, "created_at": t0},
        ]
    if cat == U_GARBAGE:
        return [
            {"payload": "{not json", "created_at": t0},
            {"payload": '{"halted_at": ', "created_at": t0},
            {"payload": "halted", "created_at": t0},
        ]
    assert cat == U_NOSTART
    expires = _iso(t0 + timedelta(hours=2))
    return [
        {"payload": {"env": "paper", "expires_at": expires}, "created_at": None},
        {"payload": {"env": "paper", "halted_at": "x", "expires_at": expires}, "created_at": None},
        {"payload": json.dumps({"env": "paper", "expires_at": expires}), "created_at": None},
    ]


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
    return rng.choice(_unreadable_variants(cat, t0))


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


T0 = START + timedelta(days=3)
#: The five ways a readable row overlaps [START, END], and the two ways it does not.
OVERLAP_SPANS = {
    "inside": (START + timedelta(days=2, hours=3), START + timedelta(days=2, hours=9)),
    "straddles-start": (START - timedelta(hours=6), START + timedelta(hours=6)),
    "straddles-end": (END - timedelta(hours=6), END + timedelta(hours=6)),
    "touches-start": (START - timedelta(hours=6), START),
    "touches-end": (END, END + timedelta(hours=6)),
}
NON_OVERLAP_SPANS = {
    "before": (START - timedelta(hours=30), START - timedelta(hours=24)),
    "after": (END + timedelta(hours=24), END + timedelta(hours=30)),
}


def _all(spans: dict[str, tuple[datetime, datetime]]) -> list[tuple[str, dict]]:
    return [
        (f"{name}/enc{i}", row)
        for name, (h0, h1) in spans.items()
        for i, row in enumerate(_span_rows(h0, h1))
    ]


def test_every_unreadable_variant_enumerated_alone_and_beside_every_readable_row() -> None:
    """ENUMERATED, not sampled (round-1 panel T1): every concrete variant of every
    unreadable category, alone, a raise; before AND after every readable overlapping row
    (5 overlap shapes x 6 encodings), True; before and after every readable
    non-overlapping row (2 shapes x 6 encodings), a raise."""
    overs, nons = _all(OVERLAP_SPANS), _all(NON_OVERLAP_SPANS)
    assert (len(overs), len(nons)) == (30, 12)
    n = 0
    for cat in sorted(UNREADABLE):
        for bad in _unreadable_variants(cat, T0):
            assert _read([bad], strict=True) == "RAISE", (cat, bad)
            for name, over in overs:
                assert _read([bad, over], strict=True) == "True", (cat, bad, name)
                assert _read([over, bad], strict=True) == "True", (cat, bad, name)
            for name, non in nons:
                assert _read([bad, non], strict=True) == "RAISE", (cat, bad, name)
                assert _read([non, bad], strict=True) == "RAISE", (cat, bad, name)
            n += 1
    assert n == 8 + 7 + 3 + 3  # every variant of U_SPAN, U_NONOBJ, U_GARBAGE, U_NOSTART


@pytest.mark.parametrize("strict", [True, False], ids=["strict", "default"])
def test_the_window_is_inclusive_at_both_ends_in_every_encoding(strict: bool) -> None:
    """Round-1 panel T2: the boundary rows, explicitly. A span that TOUCHES the window's
    start or end overlaps it (inclusive); one a second short of either does not."""
    second = timedelta(seconds=1)
    cases = {
        "ends-at-start": ((START - timedelta(hours=6), START), "True"),
        "starts-at-end": ((END, END + timedelta(hours=6)), "True"),
        "ends-a-second-before-start": ((START - timedelta(hours=6), START - second), "False"),
        "starts-a-second-after-end": ((END + second, END + timedelta(hours=6)), "False"),
    }
    for name, ((h0, h1), want) in cases.items():
        for i, row in enumerate(_span_rows(h0, h1)):
            assert _read([row], strict=strict) == want, (name, i, row)


def test_each_unreadable_category_raises_alone_and_is_true_beside_an_overlap() -> None:
    """SUPPLEMENTAL, sampled (the verifier's original): random variants beside random
    readable rows, before and after."""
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
def test_the_default_read_fails_open_and_is_order_free_without_non_objects(
    seed: int, caplog: pytest.LogCaptureFixture
) -> None:
    """Every other domain's read: with no non-object payload, True iff a readable row
    overlaps, in every order. An unreadable span, unparseable JSON or a missing start is
    "no halt" there (fail-open), never a raise.

    The default read WARNs once per unparseable row, i.e. once per permutation here (over
    a million records per run). Captured, that ran past the 60 s pytest-timeout under load
    in the full suite, so the module's logger is raised above WARNING for this test. The
    WARNING itself is not what this test pins."""
    caplog.set_level(logging.ERROR, logger="sibyl.risk.data_quality_halt")
    tally: Counter = Counter()
    for rows in _sets(100 + seed, tuple(c for c in CATS if c != U_NONOBJ)):
        want = str(R_OVER in [c for c, _ in rows])
        for perm in itertools.permutations(rows):
            assert _read([r for _, r in perm], strict=False) == want, [c for c, _ in perm]
        tally[want] += 1
    assert tally["True"] and tally["False"], tally


#: Every stored payload shape the default read cannot read as an object, with what it
#: answers (measured; the docstring and KEY_CLASSES state exactly this table).
DEFAULT_READ_BY_PAYLOAD = {
    # a stored falsy payload reads as an empty object: no span, so no halt (fail-open)
    "stored None": (None, "False"),
    "stored empty string": ("", "False"),
    "stored empty list": ([], "False"),
    "stored empty object": ({}, "False"),
    "stored 0": (0, "False"),
    "stored False": (False, "False"),
    # an unparseable string fails open, with a WARNING
    "unparseable string": ("{not json", "False"),
    # a stored truthy non-object raises
    "stored non-empty list": (["halted"], "OTHER:AttributeError"),
    "stored number": (7, "OTHER:AttributeError"),
    "stored True": (True, "OTHER:AttributeError"),
    # a string that decodes to anything but an object raises, falsy decodes included
    "string null": ("null", "OTHER:AttributeError"),
    "string []": ("[]", "OTHER:AttributeError"),
    "string 0": ("0", "OTHER:AttributeError"),
    "string false": ("false", "OTHER:AttributeError"),
    'string ""': ('""', "OTHER:AttributeError"),
    "string list": ('["halted"]', "OTHER:AttributeError"),
    "string number": ("123", "OTHER:AttributeError"),
    "string true": ("true", "OTHER:AttributeError"),
    'string "halted"': ('"halted"', "OTHER:AttributeError"),
}


@pytest.mark.parametrize("shape", list(DEFAULT_READ_BY_PAYLOAD))
def test_the_default_reads_answer_for_every_payload_shape_is_pinned(shape: str) -> None:
    """Pinned as it is (pre-existing). The raise is never read as "no halt"; making any of
    these fail open instead is a decision, and this table says where. The STRICT read
    raises HaltHistoryUnreadable on every one of them."""
    payload, want = DEFAULT_READ_BY_PAYLOAD[shape]
    row = {"payload": payload, "created_at": T0}
    assert _read([row], strict=False) == want, shape
    assert _read([row], strict=True) == "RAISE", shape
