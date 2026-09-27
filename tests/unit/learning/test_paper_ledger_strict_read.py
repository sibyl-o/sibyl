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
