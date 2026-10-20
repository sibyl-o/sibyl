from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime

from sibyl.domains.nfl_props.store import (
    LadderSnapshot,
    MarketResult,
    write_results,
    write_snapshots,
)


class _Cur:
    def __init__(self, sink: list) -> None:
        self.sink = sink
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sink.append((sql, params))
        self.rowcount = 1


class _Conn:
    def __init__(self, sink: list) -> None:
        self.sink = sink
        self.committed = False

    def cursor(self):
        return _Cur(self.sink)

    def commit(self):
        self.committed = True


class FakeDb:
    def __init__(self) -> None:
        self.sql: list = []
        self.conn = _Conn(self.sql)

    @contextmanager
    def get_connection(self):
        yield self.conn


def _snap(**kw) -> LadderSnapshot:
    base = dict(
        captured_at=datetime(2026, 9, 8, 15, tzinfo=UTC),
        observed_at=datetime(2026, 9, 8, 15, 7, 30, tzinfo=UTC),
        ticker="KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350",
        event_ticker="KXNFLPASSYDS-26SEP10SFLAR",
        series="KXNFLPASSYDS",
        stat="passing_yards",
        player_key="SFBPURDY13",
        gsis_id="00-0037834",
        game_key="2026-SEP10-SFLAR",
        floor_strike=349.5,
        yes_bid=8,
        yes_ask=9,
        yes_bid_size=37,
        yes_ask_size=538,
        last_price=10,
        volume=128,
        open_interest=120,
        status="active",
        source="live",
    )
    base.update(kw)
    return LadderSnapshot(**base)


def test_write_snapshots_uses_execute_values_and_on_conflict(monkeypatch) -> None:
    calls: list = []

    def fake_execute_values(cur, sql, rows, page_size=500):
        rows = list(rows)
        calls.append((sql, rows))
        cur.rowcount = len(rows)  # the real cursor reports inserted rows for ONE statement

    monkeypatch.setattr("sibyl.domains.nfl_props.store.execute_values", fake_execute_values)
    db = FakeDb()
    n = write_snapshots(
        db, [_snap(), _snap(ticker="KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-300", floor_strike=299.5)]
    )
    assert n == 2


def test_write_snapshots_reports_zero_when_every_row_conflicts(monkeypatch) -> None:
    calls: list = []

    def all_conflict(cur, sql, rows, page_size=500):
        rows = list(rows)
        calls.append((sql, rows))
        cur.rowcount = 0

    monkeypatch.setattr("sibyl.domains.nfl_props.store.execute_values", all_conflict)
    db = FakeDb()
    assert write_snapshots(db, [_snap()]) == 0
    sql, rows = calls[0]
    assert "INSERT INTO nfl_prop_ladder_snapshots" in sql and "ON CONFLICT" in sql
    # index 2: astuple() is POSITIONAL, so the field order is the column order
    assert rows[0][1] == datetime(2026, 9, 8, 15, 7, 30, tzinfo=UTC)
    assert rows[0][2] == "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350"
    assert db.conn.committed


def test_snapshot_upsert_repairs_a_null_gsis_id_and_nothing_else() -> None:
    """Ruling 30: DO NOTHING let a NULL-gsis_id row shadow the resolved one forever.

    The WHERE clause is load-bearing twice over — it repairs ONLY the unresolved rows,
    and it is what keeps cur.rowcount honest (PostgreSQL counts DO UPDATE rows, so an
    unconditional SET would make a same-hour re-run report rows written and the
    capture's exit-2 dead-producer detection could never fire). Pinned exactly:
    mutation (2026-08-30) — dropping the WHERE clause reddens this.
    """
    from sibyl.domains.nfl_props.store import _SNAP_SQL

    assert "ON CONFLICT (captured_at, ticker, source) DO UPDATE SET gsis_id = EXCLUDED.gsis_id" in (
        _SNAP_SQL
    )
    assert (
        "WHERE nfl_prop_ladder_snapshots.gsis_id IS NULL AND EXCLUDED.gsis_id IS NOT NULL"
        in _SNAP_SQL
    )
    assert "DO NOTHING" not in _SNAP_SQL


def test_write_snapshots_rejects_bad_source() -> None:
    import pytest

    with pytest.raises(ValueError):
        write_snapshots(FakeDb(), [_snap(source="guess")])


def test_write_snapshots_rejects_a_naive_observed_at() -> None:
    """The anchor cutoff reads observed_at, so a naive value psycopg2 would interpret
    as LOCAL time could silently move a quote across the T-2h boundary."""
    import pytest

    with pytest.raises(ValueError, match="naive observed_at"):
        write_snapshots(FakeDb(), [_snap(observed_at=datetime(2026, 9, 8, 15, 7, 30))])


def test_snapshot_field_order_is_the_sql_column_order() -> None:
    """astuple() ships values POSITIONALLY: a field reordered here (or a column
    reordered there) writes every subsequent value into the wrong column, and PG only
    complains when the types happen to disagree. Ruling 31 inserts observed_at into
    both, so the two orders are pinned equal rather than reviewed by eye."""
    from dataclasses import fields

    from sibyl.domains.nfl_props.store import _SNAP_SQL

    columns = _SNAP_SQL.split("(", 1)[1].split(")", 1)[0]
    assert [c.strip() for c in columns.split(",")] == [f.name for f in fields(LadderSnapshot)]


def test_write_results_upserts(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(
        "sibyl.domains.nfl_props.store.execute_values",
        lambda cur, sql, rows, page_size=500: calls.append((sql, list(rows))),
    )
    n = write_results(
        FakeDb(),
        [
            MarketResult(
                ticker="T",
                event_ticker="E",
                result="scalar",
                expiration_value="",
                settlement_value="0.35",
                settled_at=None,
                close_time=None,
            )
        ],
    )
    assert n == 1 and "ON CONFLICT (ticker) DO UPDATE" in calls[0][0]


def test_result_upsert_never_regresses_a_recorded_settlement() -> None:
    """Two writers (hourly sweep, weekly backfill) land here and either can re-read a
    market whose payload has gone empty. This table is the ONLY durable record once
    Kalshi rotates the market out, so an unconditional SET could overwrite a recorded
    'yes' with '' and a settled_at with NULL. Mutation (2026-08-30): reverting any of
    these to a bare EXCLUDED reddens this."""
    from sibyl.domains.nfl_props.store import _RESULT_SQL

    sql = " ".join(_RESULT_SQL.split())  # newline-insensitive: the wrapping is cosmetic
    assert (
        "result = CASE WHEN EXCLUDED.result = 'rotated_out' "
        "AND nfl_prop_market_results.result IN ('yes', 'no', 'scalar') "
        "THEN nfl_prop_market_results.result "
        "WHEN EXCLUDED.result IN ('yes', 'no', 'scalar', 'rotated_out') "
        "THEN EXCLUDED.result ELSE nfl_prop_market_results.result END" in sql
    )
    assert (
        "event_ticker = CASE WHEN EXCLUDED.event_ticker = '' "
        "THEN nfl_prop_market_results.event_ticker ELSE EXCLUDED.event_ticker END" in sql
    )
    for col in ("expiration_value", "settlement_value", "settled_at", "close_time"):
        assert f"{col} = COALESCE(EXCLUDED.{col}, nfl_prop_market_results.{col})" in sql


def test_write_unresolved_upserts_with_reason_and_commits() -> None:
    from sibyl.domains.nfl_props.store import write_unresolved

    db = FakeDb()
    write_unresolved(db, 2026, "SF", "SFZZUNKNOWN99", "no_match")
    assert len(db.sql) == 1
    sql, params = db.sql[0]
    assert "INSERT INTO nfl_props_unresolved_players" in sql
    assert "ON CONFLICT (season, team, player_key) DO UPDATE" in sql
    assert "last_seen = NOW()" in sql
    assert params == (2026, "SF", "SFZZUNKNOWN99", "no_match")
    assert db.conn.committed


def test_write_snapshots_dedupes_the_batch_on_the_pk_last_wins(monkeypatch) -> None:
    """A DO UPDATE upsert cannot touch one row twice in a statement (pg16:
    'ON CONFLICT DO UPDATE command cannot affect row a second time', verified
    2026-08-30) — so a paginated get_markets overlap that lists one ticker twice
    must be collapsed BEFORE execute_values, last row winning, and rowcount must
    reflect the collapsed batch."""
    calls: list = []

    def fake_execute_values(cur, sql, rows, page_size=500):
        rows = list(rows)
        calls.append((rows, page_size))
        cur.rowcount = len(rows)

    monkeypatch.setattr("sibyl.domains.nfl_props.store.execute_values", fake_execute_values)
    n = write_snapshots(FakeDb(), [_snap(yes_bid=10), _snap(yes_bid=11), _snap(yes_bid=12)])
    assert n == 1
    ((rows, page_size),) = calls
    assert len(rows) == 1 and page_size == 1
    # the surviving tuple carries the LAST proposed values
    idx = [f.name for f in __import__("dataclasses").fields(LadderSnapshot)].index("yes_bid")
    assert rows[0][idx] == 12


def test_result_upsert_never_regresses_a_terminal_settlement_to_rotated_out() -> None:
    """Panel pass 2: 'yes' -> 'rotated_out' must be blocked in the SQL itself — the
    layer that owns the invariant enforces it, not just the callers' reachability."""
    from sibyl.domains.nfl_props.store import _RESULT_SQL

    sql = " ".join(_RESULT_SQL.split())
    assert (
        "WHEN EXCLUDED.result = 'rotated_out' "
        "AND nfl_prop_market_results.result IN ('yes', 'no', 'scalar') "
        "THEN nfl_prop_market_results.result" in sql
    )


def test_write_results_dedupes_the_batch_on_ticker_last_wins(monkeypatch) -> None:
    """Same DO-UPDATE hazard as write_snapshots: one statement must not carry one
    ticker twice. Last row wins; the return counts the collapsed batch."""
    calls: list = []
    monkeypatch.setattr(
        "sibyl.domains.nfl_props.store.execute_values",
        lambda cur, sql, rows, page_size=500: calls.append(list(rows)),
    )

    def _result(result: str) -> MarketResult:
        return MarketResult(
            ticker="T",
            event_ticker="E",
            result=result,
            expiration_value=None,
            settlement_value=None,
            settled_at=None,
            close_time=None,
        )

    n = write_results(FakeDb(), [_result(""), _result("yes")])
    assert n == 1
    (rows,) = calls
    assert len(rows) == 1
    # astuple order == MarketResult field order; `result` is field index 2
    assert rows[0][2] == "yes"


# ── nfl_prop_market_terms (migration 075) ────────────────────────────────────────────────


def _terms(**kw):
    from sibyl.domains.nfl_props.store import MarketTerms

    base = dict(
        ticker="KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350",
        event_ticker="KXNFLPASSYDS-26SEP10SFLAR",
        rules_primary="If Brock Purdy records 350+ passing yards, then the market resolves Yes.",
        rules_secondary="",
        observed_at=datetime(2026, 9, 8, 15, 7, 30, tzinfo=UTC),
    )
    base.update(kw)
    return MarketTerms(**base)


def test_rules_sha256_is_sha256_of_the_json_pair_and_tells_null_from_empty() -> None:
    """The definition migration 075 documents, re-derived here from hashlib."""
    import hashlib
    import json

    from sibyl.domains.nfl_props.store import rules_sha256

    def ref(rp, rs):
        payload = json.dumps([rp, rs], ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    for rp, rs in [("a", "b"), ("a", None), (None, "b"), ("", None), (None, ""), ("é°", "x")]:
        assert rules_sha256(rp, rs) == ref(rp, rs)
    assert rules_sha256("a", None) != rules_sha256("a", "")  # NULL is not ""
    assert rules_sha256("a", "b") != rules_sha256("a", "c")  # the SECOND field counts
    assert rules_sha256("ab", "") != rules_sha256("a", "b")  # no concatenation collision
    assert rules_sha256("a", "b") != rules_sha256("b", "a")
    # ensure_ascii=False: the UTF-8 of the text itself, not its \\u escapes
    assert rules_sha256("°", None) == hashlib.sha256('["°", null]'.encode()).hexdigest()


def test_terms_upsert_only_ever_advances_last_seen_at() -> None:
    """The DO UPDATE assigns exactly one column, last_seen_at, through GREATEST: the
    text and observed_at are the FIRST sighting and are never rewritten."""
    import re

    from sibyl.domains.nfl_props.store import _TERMS_SQL

    sql = " ".join(_TERMS_SQL.split())
    assert "ON CONFLICT (ticker, rules_sha256) DO UPDATE SET" in sql
    set_clause = sql.split("DO UPDATE SET", 1)[1]
    assigned = re.findall(r"(\w+)\s*=(?!=)", set_clause)
    assert assigned == ["last_seen_at"]
    assert (
        "last_seen_at = GREATEST(nfl_prop_market_terms.last_seen_at, EXCLUDED.last_seen_at)"
        in set_clause
    )
    assert "WHERE" not in set_clause


def test_terms_field_order_is_the_sql_column_order() -> None:
    from sibyl.domains.nfl_props.store import _TERMS_SQL

    columns = _TERMS_SQL.split("(", 1)[1].split(")", 1)[0]
    assert [c.strip() for c in columns.split(",")] == [
        "ticker",
        "event_ticker",
        "rules_primary",
        "rules_secondary",
        "rules_sha256",
        "observed_at",
        "last_seen_at",
    ]


def test_write_terms_ships_hash_and_both_stamps_and_commits(monkeypatch) -> None:
    from sibyl.domains.nfl_props.store import rules_sha256, write_terms

    calls: list = []
    monkeypatch.setattr(
        "sibyl.domains.nfl_props.store.execute_values",
        lambda cur, sql, rows, page_size=500: calls.append((sql, list(rows), page_size)),
    )
    db = FakeDb()
    row = _terms()
    assert write_terms(db, [row]) == 1
    sql, rows, page_size = calls[0]
    assert rows == [
        (
            row.ticker,
            row.event_ticker,
            row.rules_primary,
            row.rules_secondary,
            rules_sha256(row.rules_primary, row.rules_secondary),
            row.observed_at,
            row.observed_at,
        )
    ]
    assert page_size == 1 and db.conn.committed


def test_write_terms_merges_a_repeat_inside_one_batch_keeping_both_ends(monkeypatch) -> None:
    """A DO UPDATE cannot touch one row twice in a statement (the paginated-overlap case
    write_snapshots documents): one row per (ticker, hash), first and last sighting kept."""
    from sibyl.domains.nfl_props.store import write_terms

    calls: list = []
    monkeypatch.setattr(
        "sibyl.domains.nfl_props.store.execute_values",
        lambda cur, sql, rows, page_size=500: calls.append(list(rows)),
    )
    early = datetime(2026, 9, 8, 15, 7, 30, tzinfo=UTC)
    late = datetime(2026, 9, 8, 15, 9, 0, tzinfo=UTC)
    n = write_terms(
        FakeDb(),
        [_terms(observed_at=late), _terms(observed_at=early), _terms(rules_secondary="edit")],
    )
    assert n == 2
    first, second = calls[0]
    assert (first[5], first[6]) == (early, late)
    assert second[3] == "edit"


def test_write_terms_empty_opens_no_connection_and_naive_is_refused() -> None:
    import pytest

    from sibyl.domains.nfl_props.store import write_terms

    class NoDb:
        def get_connection(self):
            raise AssertionError("no rows, no connection")

    assert write_terms(NoDb(), []) == 0
    with pytest.raises(ValueError, match="naive observed_at"):
        write_terms(FakeDb(), [_terms(observed_at=datetime(2026, 9, 8, 15, 7, 30))])
