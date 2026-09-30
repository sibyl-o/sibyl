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


def _fold_branches() -> set[tuple[str, str]]:
    """Every way apply_ledger_event drops or misreads an event, read from ITS SOURCE:
    - an ``except ValueError: return`` inside a type's branch (the fill side);
    - an ``if ev.realized_pnl_cents is not None`` guard (the row moves nothing without it);
    - a ``>=`` on ``ev.price_cents`` (the settlement encoding: >= 100 is YES, else NO);
    - no ``else`` on the event_type chain (an unknown type is ignored)."""
    import ast
    import inspect
    import textwrap

    fn = ast.parse(textwrap.dedent(inspect.getsource(pl.apply_ledger_event))).body[0]
    node = next(n for n in fn.body if isinstance(n, ast.If))
    found: set[tuple[str, str]] = set()
    while True:
        (etype,) = [c.value for c in node.test.comparators]  # ev.event_type == "<type>"
        for sub in ast.walk(ast.Module(body=node.body, type_ignores=[])):
            if isinstance(sub, ast.Try) and any(
                isinstance(h.type, ast.Name) and h.type.id == "ValueError"
                and any(isinstance(x, ast.Return) for x in h.body) for h in sub.handlers
            ):  # fmt: skip
                found.add((etype, "skip"))
            if (isinstance(sub, ast.If) and isinstance(sub.test, ast.Compare)
                    and ast.unparse(sub.test) == "ev.realized_pnl_cents is not None"):  # fmt: skip
                found.add((etype, "moves nothing without realized"))
            if (isinstance(sub, ast.Compare) and ast.unparse(sub.left) == "ev.price_cents"
                    and any(isinstance(o, ast.GtE) for o in sub.ops)):  # fmt: skip
                found.add((etype, "price encoding"))
        if node.orelse and isinstance(node.orelse[0], ast.If) and len(node.orelse) == 1:
            node = node.orelse[0]
            continue
        if not node.orelse:
            found.add(("*", "unknown type"))
        return found


#: One refusal case per branch the fold's source has. A new skip branch there fails
#: test_every_fold_skip_branch_has_a_strict_refusal until a case (and the validator) exist.
FOLD_BRANCH_CASES = {
    ("fill", "skip"): _ev("fill", side="corrupt-side"),
    ("adjustment", "moves nothing without realized"): _ev("adjustment", realized_pnl_cents=None),
    ("mtm", "moves nothing without realized"): _ev("mtm", realized_pnl_cents=None),
    ("settlement", "price encoding"): _ev("settlement", price_cents=50),
    ("*", "unknown type"): _ev("fill", event_type="fil"),
}


def test_every_fold_skip_branch_has_a_strict_refusal():
    assert _fold_branches() == set(FOLD_BRANCH_CASES)
    assert pl.LEDGER_EVENT_TYPES == {t for t, _ in _fold_branches() if t != "*"}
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
    ],
    ids=["qty-0", "qty-negative", "qty-str", "qty-bool", "fill-price-0", "fill-price-100",
         "fill-price-150", "fee-negative", "fee-none", "settle-price-none", "realized-str",
         "naive-time", "no-time", "empty-contract", "no-contract", "empty-key"],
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
    ],
    ids=["fill", "fill-no-at-1", "fill-at-99", "settle-yes", "settle-no", "adjustment",
         "mtm", "bankroll-reseed-row"],
)  # fmt: skip
def test_control_every_row_shape_the_real_ledgers_hold_is_accepted(ev):
    """The shapes gmk's weather ledgers hold (7,124 rows at 2026-09-29 18:58Z: fill sides
    yes/no, quantity 1-50, price 2-93, fee 0-88; settlement price 0 or 100; the only
    realized-less adjustments are the 2 _BANKROLL_ re-seed rows)."""
    assert _strict(ev) == [ev]


def test_the_refusal_names_every_bad_row_by_key():
    with pytest.raises(pl.MalformedLedgerEvent) as info:
        _strict(_ev("fill", idempotency_key="k-a", side="x"), _ev("fill"),
                _ev("settlement", idempotency_key="k-b", price_cents=7))  # fmt: skip
    msg = str(info.value)
    assert "2 ledger row(s) the fold would skip or misread" in msg
    assert "'k-a'" in msg and "'k-b'" in msg and "'k-fill'" not in msg
