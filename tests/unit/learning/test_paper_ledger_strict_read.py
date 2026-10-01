"""``load_events_strict``: the checker's read of a book's ledger (R3, tau's ruling 5).

The same query and the same row parser as ``load_events``; only the failure differs. A
fail-soft ``[]`` reads as an empty, and so clean, book.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime

import pytest

import sibyl.learning.paper_ledger as pl

T0 = datetime(2026, 9, 26, 12, tzinfo=UTC)
ROW = (
    "weather",
    "paper",
    "fill",
    "KXHIGHNY-26SEP25-B80.5",
    "yes",
    10,
    30,
    1,
    1,
    None,
    T0,
    None,
    "k1",
)


class _Db:
    def __init__(self, rows=None, *, broken: bool = False):
        self.rows, self.broken, self.sql = rows or [], broken, []

    @contextmanager
    def transaction(self):
        if self.broken:
            raise ConnectionError("PG down")
        yield self

    @contextmanager
    def cursor(self):
        yield self

    def execute(self, sql, params):
        self.sql.append((sql, params))

    def fetchall(self):
        return list(self.rows)


def test_the_strict_read_raises_where_load_events_returns_empty():
    assert pl.load_events("weather", db=_Db(broken=True)) == []
    with pytest.raises(ConnectionError):
        pl.load_events_strict("weather", db=_Db(broken=True))


def test_both_reads_run_one_query_and_decode_rows_identically():
    lax, strict = _Db([ROW]), _Db([ROW])
    assert pl.load_events("weather", db=lax) == pl.load_events_strict("weather", db=strict)
    assert lax.sql == strict.sql and "ORDER BY seq ASC" in lax.sql[0][0]
    (ev,) = pl.load_events_strict("weather", db=_Db([ROW]))
    assert (ev.contract_id, ev.quantity, ev.price_cents, ev.fee_cents, ev.idempotency_key) == (
        "KXHIGHNY-26SEP25-B80.5",
        10,
        30,
        1,
        "k1",
    )


# ── round 2 (tau, 2026-09-30) ─────────────────────────────────────────────────────────────


def test_characterization_a_short_row_raises_from_both_readers_as_on_main():
    """The decode ran OUTSIDE load_events's try on main too (origin/main paper_ledger.py
    945-967): a malformed row raised before the shared decoder and raises now. A failed
    QUERY is where the readers differ: lax [], strict raise."""
    short = [("weather", "paper", "fill")]
    with pytest.raises(IndexError):
        pl.load_events("weather", db=_Db(short))
    with pytest.raises(IndexError):
        pl.load_events_strict("weather", db=_Db(short))
    assert pl.load_events("weather", db=_Db(broken=True)) == []
    with pytest.raises(ConnectionError):
        pl.load_events_strict("weather", db=_Db(broken=True))


def _ev(kind: str = "fill", **over) -> pl.LedgerEvent:
    base = {
        "fill": dict(
            contract_id="KXHIGHNY-26SEP25-B80.5",
            side="yes",
            quantity=2,
            price_cents=40,
            fee_cents=1,
            realized_pnl_cents=None,
        ),
        "settlement": dict(
            contract_id="KXHIGHNY-26SEP25-B80.5",
            side="",
            quantity=0,
            price_cents=100,
            fee_cents=0,
            realized_pnl_cents=120,
        ),
        "adjustment": dict(
            contract_id="KXHIGHNY-26SEP25-B80.5",
            side="",
            quantity=0,
            price_cents=0,
            fee_cents=0,
            realized_pnl_cents=-100,
        ),
        "mtm": dict(
            contract_id="ESZ6",
            side="",
            quantity=0,
            price_cents=0,
            fee_cents=0,
            realized_pnl_cents=5,
        ),
    }[kind]
    fields = dict(domain="weather", account="paper", event_type=kind, multiplier=1,
                  occurred_at=T0, trace_id=None, idempotency_key=f"k-{kind}", **base)  # fmt: skip
    fields.update(over)
    return pl.LedgerEvent(**fields)


def _as_row(ev: pl.LedgerEvent) -> tuple:
    return (ev.domain, ev.account, ev.event_type, ev.contract_id, ev.side, ev.quantity,
            ev.price_cents, ev.fee_cents, ev.multiplier, ev.realized_pnl_cents,
            ev.occurred_at, ev.trace_id, ev.idempotency_key)  # fmt: skip


def _strict(*evs: pl.LedgerEvent) -> list[pl.LedgerEvent]:
    return pl.load_events_strict("weather", db=_Db([_as_row(e) for e in evs]))


def _fold_branches() -> tuple[list[tuple[str, str]], list[str]]:
    """Every way apply_ledger_event drops or misreads an event, read from ITS SOURCE, one
    entry per branch (a list, so a duplicate shows), and the dispatch chain's types:
    - an ``except ValueError`` handler ending in a bare ``return`` (the fill side), with
      no other control statement in the handler;
    - an ``if ev.realized_pnl_cents is not None`` guard (the row moves nothing without it);
    - a ``>=`` on ``ev.price_cents`` (the settlement encoding: >= 100 is YES, else NO);
    - no ``else`` on the event_type chain (an unknown type is ignored).
    It FAILS, never loops: on any ``return``, ``continue`` or ``raise`` in the function
    that is not a catalogued exit; on a dispatch test that is not ``ev.event_type ==
    <str>``; on an ``else`` or a multi-statement orelse; on a chain past 16 links.
    Named limit: a no-op inside a tracker method the fold calls (record_fill,
    settle_contract, ...) is outside this function's AST."""
    import ast
    import inspect
    import textwrap

    fn = ast.parse(textwrap.dedent(inspect.getsource(pl.apply_ledger_event))).body[0]
    stmts = [n for n in fn.body
             if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]  # fmt: skip
    assert len(stmts) == 1 and isinstance(stmts[0], ast.If), (
        "apply_ledger_event is no longer one event_type dispatch chain"
    )
    found: list[tuple[str, str]] = []
    types: list[str] = []
    catalogued: set[int] = set()
    node = stmts[0]
    for _ in range(16):
        test = node.test
        assert (isinstance(test, ast.Compare) and ast.unparse(test.left) == "ev.event_type"
                and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)
                and isinstance(test.comparators[0], ast.Constant)
                and isinstance(test.comparators[0].value, str)), (
            f"a dispatch test that is not ev.event_type == <str>: {ast.unparse(test)}"
        )  # fmt: skip
        etype = test.comparators[0].value
        types.append(etype)
        for sub in ast.walk(ast.Module(body=node.body, type_ignores=[])):
            if (isinstance(sub, ast.ExceptHandler) and isinstance(sub.type, ast.Name)
                    and sub.type.id == "ValueError" and sub.body
                    and isinstance(sub.body[-1], ast.Return) and sub.body[-1].value is None
                    and all(isinstance(x, ast.Expr) for x in sub.body[:-1])):  # fmt: skip
                catalogued.add(id(sub.body[-1]))
                found.append((etype, "skip"))
            if (isinstance(sub, ast.If) and isinstance(sub.test, ast.Compare)
                    and ast.unparse(sub.test) == "ev.realized_pnl_cents is not None"):  # fmt: skip
                found.append((etype, "moves nothing without realized"))
            if (isinstance(sub, ast.Compare) and ast.unparse(sub.left) == "ev.price_cents"
                    and any(isinstance(o, ast.GtE) for o in sub.ops)):  # fmt: skip
                found.append((etype, "price encoding"))
        if not node.orelse:
            found.append(("*", "unknown type"))
            break
        assert len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If), (
            f"the dispatch chain ends in an else or a multi-statement orelse after {etype!r}"
        )
        node = node.orelse[0]
    else:
        raise AssertionError("the dispatch chain runs past 16 links")
    stray = [f"{ast.unparse(n)} (line {n.lineno})" for n in ast.walk(fn)
             if isinstance(n, (ast.Return, ast.Continue, ast.Raise)) and id(n) not in catalogued]  # fmt: skip
    assert not stray, f"early exits of apply_ledger_event no refusal case accounts for: {stray}"
    return found, types


#: One refusal case per branch the fold's source has. A new skip branch there fails
#: test_every_fold_skip_branch_has_a_strict_refusal until a case (and the validator) exist.
FOLD_BRANCH_CASES = {
    ("fill", "skip"): _ev("fill", side="corrupt-side"),
    ("adjustment", "moves nothing without realized"): _ev("adjustment", realized_pnl_cents=None),
    ("mtm", "moves nothing without realized"): _ev("mtm", realized_pnl_cents=None),
    # A settlement price is what the venue paid a YES contract, an int in [0, 100]: 0/100
    # for yes/no, 1..99 for a last fair price (#2393). 150 is still a misread.
    ("settlement", "price encoding"): _ev("settlement", price_cents=150),
    # With an int realized, so only the unknown-type rule can refuse it (tau's verify: a
    # realized-less case was refused by the realized rule first, masking the type rule).
    ("*", "unknown type"): _ev("adjustment", event_type="refund", realized_pnl_cents=5),
}


def test_every_fold_skip_branch_has_a_strict_refusal():
    branches, types = _fold_branches()
    assert sorted(branches) == sorted(FOLD_BRANCH_CASES)  # a list: a duplicate branch shows
    assert pl.LEDGER_EVENT_TYPES == set(types) and len(types) == len(set(types))
    for branch, ev in FOLD_BRANCH_CASES.items():
        with pytest.raises(pl.MalformedLedgerEvent, match=ev.idempotency_key):
            _strict(_ev("fill", idempotency_key="k-ok"), ev)
        assert len(pl.load_events("weather", db=_Db([_as_row(ev)]))) == 1, branch  # lax: unchanged


@pytest.mark.parametrize(
    "ev",
    [
        _ev("fill", quantity=0), _ev("fill", quantity=-1), _ev("fill", quantity="2"),
        _ev("fill", quantity=True), _ev("fill", price_cents=0), _ev("fill", price_cents=100),
        _ev("fill", price_cents=150), _ev("fill", fee_cents=-1), _ev("fill", fee_cents=None),
        _ev("settlement", price_cents=None), _ev("adjustment", realized_pnl_cents="-100"),
        _ev("fill", occurred_at=T0.replace(tzinfo=None)), _ev("fill", occurred_at=None),
        _ev("fill", contract_id=""), _ev("fill", contract_id=None),
        _ev("fill", idempotency_key=""),
        _ev("settlement", realized_pnl_cents=None), _ev("settlement", realized_pnl_cents="-100"),
        _ev("adjustment", contract_id=pl.BANKROLL_CONTRACT_ID, price_cents=None,
            realized_pnl_cents=None),
        _ev("adjustment", contract_id=pl.BANKROLL_CONTRACT_ID, price_cents="141397",
            realized_pnl_cents=None),
        _ev("adjustment", contract_id=pl.BANKROLL_CONTRACT_ID + "-x", realized_pnl_cents=None),
        _ev("settlement", price_cents=101), _ev("settlement", price_cents=-1),
    ],
    ids=["qty-0", "qty-negative", "qty-str", "qty-bool", "fill-price-0", "fill-price-100",
         "fill-price-150", "fee-negative", "fee-none", "settle-price-none", "realized-str",
         "naive-time", "no-time", "empty-contract", "no-contract", "empty-key",
         "settle-realized-none", "settle-realized-str", "bankroll-price-none",
         "bankroll-price-str", "bankroll-prefix-is-not-bankroll", "settle-price-101",
         "settle-price-minus-1"],
)  # fmt: skip
def test_the_strict_reader_refuses_a_row_the_fold_would_misread(ev):
    with pytest.raises(pl.MalformedLedgerEvent):
        _strict(ev)


@pytest.mark.parametrize(
    "ev",
    [
        _ev("fill"), _ev("fill", side="no", price_cents=1), _ev("fill", price_cents=99),
        _ev("settlement"), _ev("settlement", price_cents=0, realized_pnl_cents=-40),
        _ev("adjustment"), _ev("mtm"),
        _ev("adjustment", contract_id=pl.BANKROLL_CONTRACT_ID, price_cents=141397,
            realized_pnl_cents=None, idempotency_key="paper-weather:bankroll_reseed:a1"),
        # A last fair price settle (#2393): the venue paid 99c / 1c a YES contract.
        _ev("settlement", price_cents=99, realized_pnl_cents=590),
        _ev("settlement", price_cents=1, realized_pnl_cents=-390),
    ],
    ids=["fill", "fill-no-at-1", "fill-at-99", "settle-yes", "settle-no", "adjustment",
         "mtm", "bankroll-reseed-row", "settle-last-fair-price-99",
         "settle-last-fair-price-1"],
)  # fmt: skip
def test_control_every_row_shape_the_real_ledgers_hold_is_accepted(ev):
    """The shapes gmk's weather ledgers hold (7,124 rows at 2026-09-29 18:58Z: fill sides
    yes/no, quantity 1-50, price 2-93, fee 0-88; settlement price 0 or 100; the only
    realized-less adjustments are the 2 _BANKROLL_ re-seed rows)."""
    assert _strict(ev) == [ev]


def test_the_refusal_names_the_first_five_bad_rows_by_key_and_counts_the_rest():
    bad = [_ev("fill", idempotency_key=f"k-bad-{i}", side="x") for i in range(7)]
    with pytest.raises(pl.MalformedLedgerEvent) as info:
        _strict(bad[0], _ev("fill"), *bad[1:])
    msg = str(info.value)
    assert msg.startswith("7 ledger row(s) the fold would skip or misread: ")
    assert [f"'k-bad-{i}'" in msg for i in range(7)] == [True] * 5 + [False] * 2
    assert msg.endswith("; and 2 more") and "'k-fill'" not in msg
    with pytest.raises(pl.MalformedLedgerEvent) as exactly_five:
        _strict(*bad[:5])
    assert "more" not in str(exactly_five.value)  # five named, none left over
