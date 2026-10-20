"""TrainSandbox: the only place a generated kill query ever runs (PR3 DESIGN).

The sandbox is a local SQLite file holding TRAIN-only rows. It is opened read-only
with an authorizer that admits only SELECT / READ / FUNCTION, so a query cannot
write, ATTACH another file, or change a PRAGMA, and a progress handler bounds its
run time.
"""

from __future__ import annotations

import os
import sqlite3
import stat
import time
from pathlib import Path

import pytest

from sibyl.research.hunt_sandbox import (
    SandboxRefused,
    SandboxTable,
    TrainSandbox,
    table_digest,
)


def _tables() -> list[SandboxTable]:
    return [
        SandboxTable(
            name="wx_quotes",
            columns=(("ticker", "TEXT"), ("yes_bid", "INTEGER"), ("ttc_h", "REAL")),
            rows=[("KXHIGHNY-26OCT01-B70.5", 3, 5.5), ("KXHIGHCHI-26OCT01-T70", 95, None)],
        ),
        SandboxTable(
            name="wx_verdicts",
            columns=(("ticker", "TEXT"), ("venue_result", "TEXT")),
            rows=[("KXHIGHCHI-26OCT01-T70", "yes"), ("KXHIGHNY-26OCT01-B70.5", "no")],
        ),
    ]


@pytest.fixture
def sandbox(tmp_path: Path) -> TrainSandbox:
    path = tmp_path / "train.sqlite"
    TrainSandbox.build(path, _tables())
    return TrainSandbox.open(path)


def test_select_returns_columns_and_rows(sandbox: TrainSandbox) -> None:
    cols, rows = sandbox.run("SELECT ticker, yes_bid FROM wx_quotes ORDER BY ticker")
    assert cols == ("ticker", "yes_bid")
    assert rows == [("KXHIGHCHI-26OCT01-T70", 95), ("KXHIGHNY-26OCT01-B70.5", 3)]


def test_with_and_join_and_functions_are_allowed(sandbox: TrainSandbox) -> None:
    q = (
        "WITH x AS (SELECT q.ticker, q.yes_bid, v.venue_result FROM wx_quotes q "
        "JOIN wx_verdicts v USING (ticker)) "
        "SELECT venue_result, count(*), round(avg(yes_bid), 1) FROM x GROUP BY 1 ORDER BY 1"
    )
    cols, rows = sandbox.run(q)
    assert rows == [("no", 1, 3.0), ("yes", 1, 95.0)]
    assert len(cols) == 3


def test_rows_were_inserted_in_sorted_order_and_null_survives(sandbox: TrainSandbox) -> None:
    _, rows = sandbox.run("SELECT ticker, ttc_h FROM wx_quotes ORDER BY rowid")
    assert rows == [("KXHIGHCHI-26OCT01-T70", None), ("KXHIGHNY-26OCT01-B70.5", 5.5)]


@pytest.mark.parametrize(
    "query",
    [
        "INSERT INTO wx_quotes VALUES ('x', 1, 1.0)",
        "UPDATE wx_quotes SET yes_bid = 0",
        "DELETE FROM wx_quotes",
        "DROP TABLE wx_quotes",
        "CREATE TABLE t (a)",
        "PRAGMA query_only = 0",
        "PRAGMA table_info(wx_quotes)",
        "ATTACH DATABASE ':memory:' AS other",
        "VACUUM",
    ],
)
def test_non_select_statements_are_refused(sandbox: TrainSandbox, query: str) -> None:
    with pytest.raises(SandboxRefused) as e:
        sandbox.run(query)
    assert e.value.code in {"NOT_SELECT", "DENIED"}


def test_select_that_attaches_through_a_function_is_denied(sandbox: TrainSandbox) -> None:
    # load_extension is the one FUNCTION a SELECT could use to escape the sandbox.
    with pytest.raises(SandboxRefused) as e:
        sandbox.run("SELECT load_extension('x')")
    assert e.value.code == "DENIED"


def test_select_against_pragma_table_valued_function_is_denied(sandbox: TrainSandbox) -> None:
    with pytest.raises(SandboxRefused) as e:
        sandbox.run("SELECT * FROM pragma_table_info('wx_quotes')")
    assert e.value.code == "DENIED"


def test_multiple_statements_are_refused(sandbox: TrainSandbox) -> None:
    with pytest.raises(SandboxRefused) as e:
        sandbox.run("SELECT 1; SELECT 2")
    assert e.value.code == "MULTI_STATEMENT"


def test_trailing_semicolon_and_comments_are_fine(sandbox: TrainSandbox) -> None:
    cols, rows = sandbox.run("-- kill query\nSELECT count(*) AS n FROM wx_quotes; ")
    assert cols == ("n",) and rows == [(2,)]


def test_unknown_table_is_a_sql_error_refusal(sandbox: TrainSandbox) -> None:
    with pytest.raises(SandboxRefused) as e:
        sandbox.run("SELECT * FROM alpha_event_ledger")
    assert e.value.code == "SQL_ERROR"


def test_runaway_query_times_out(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite"
    TrainSandbox.build(path, _tables())
    sb = TrainSandbox.open(path, timeout_s=0.2)
    slow = (
        "SELECT count(*) FROM wx_quotes a, wx_quotes b, wx_quotes c, wx_quotes d, "
        "(SELECT 1 FROM wx_quotes) e, wx_quotes f, wx_quotes g, wx_quotes h, wx_quotes i, "
        "wx_quotes j, wx_quotes k, wx_quotes l, wx_quotes m, wx_quotes n, wx_quotes o, "
        "wx_quotes p, wx_quotes q, wx_quotes r, wx_quotes s, wx_quotes t, wx_quotes u, "
        "wx_quotes v, wx_quotes w, wx_quotes x, wx_quotes y, wx_quotes z, wx_quotes aa, "
        "wx_quotes bb, wx_quotes cc, wx_quotes dd, wx_quotes ee, wx_quotes ff"
    )
    t0 = time.monotonic()
    with pytest.raises(SandboxRefused) as e:
        sb.run(slow)
    assert e.value.code == "TIMEOUT"
    # Bounded by the sandbox's own handler, not by an outer (pytest) timeout.
    assert time.monotonic() - t0 < 10


def test_row_cap_refuses_instead_of_truncating(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite"
    TrainSandbox.build(path, _tables())
    sb = TrainSandbox.open(path, max_rows=1)
    with pytest.raises(SandboxRefused) as e:
        sb.run("SELECT ticker FROM wx_quotes")
    assert e.value.code == "ROW_CAP"
    assert sb.run("SELECT ticker FROM wx_quotes LIMIT 1")[1] == [("KXHIGHCHI-26OCT01-T70",)]


def test_file_is_not_modified_by_any_run(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite"
    TrainSandbox.build(path, _tables())
    before = path.read_bytes()
    sb = TrainSandbox.open(path)
    for q in ("SELECT 1", "DELETE FROM wx_quotes", "PRAGMA user_version = 7"):
        try:
            sb.run(q)
        except SandboxRefused:
            pass
    sb.close()
    assert path.read_bytes() == before


def test_built_file_is_read_only_on_disk(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite"
    TrainSandbox.build(path, _tables())
    assert not os.stat(path).st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)


def test_build_refuses_an_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite"
    path.write_bytes(b"")
    with pytest.raises(FileExistsError):
        TrainSandbox.build(path, _tables())


def test_build_is_byte_deterministic_whatever_the_input_row_order(tmp_path: Path) -> None:
    a, b = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    t1 = _tables()
    t2 = [SandboxTable(t.name, t.columns, list(reversed(t.rows))) for t in reversed(t1)]
    TrainSandbox.build(a, t1)
    TrainSandbox.build(b, t2)
    assert a.read_bytes() == b.read_bytes()


def test_tables_lists_exactly_the_exported_tables(sandbox: TrainSandbox) -> None:
    assert sandbox.tables == frozenset({"wx_quotes", "wx_verdicts"})


def test_table_digest_is_order_free_and_value_sensitive() -> None:
    t = _tables()[0]
    same = SandboxTable(t.name, t.columns, list(reversed(t.rows)))
    changed = SandboxTable(t.name, t.columns, [("KXHIGHNY-26OCT01-B70.5", 4, 5.5), t.rows[1]])
    assert table_digest(t) == table_digest(same)
    assert table_digest(t) != table_digest(changed)


@pytest.mark.parametrize(
    "bad",
    [
        SandboxTable("x; DROP", (("a", "TEXT"),), []),
        SandboxTable("ok", (("a b", "TEXT"),), []),
        SandboxTable("ok", (("a", "BLOB"),), []),
        SandboxTable("ok", (("a", "TEXT"),), [("x", "y")]),
    ],
)
def test_build_refuses_bad_identifiers_types_and_ragged_rows(
    tmp_path: Path, bad: SandboxTable
) -> None:
    with pytest.raises(ValueError):
        TrainSandbox.build(tmp_path / "t.sqlite", [bad])


def test_open_is_read_only_at_the_sqlite_layer(tmp_path: Path) -> None:
    path = tmp_path / "t.sqlite"
    TrainSandbox.build(path, _tables())
    sb = TrainSandbox.open(path)
    # Even bypassing run()'s lexical check, the connection itself refuses writes.
    with pytest.raises(sqlite3.DatabaseError):
        sb._conn.execute("DELETE FROM wx_quotes")


# ---- size bounds (PR3 review: randomblob / zeroblob / printf DoS) ---------------------
def _maxrss_mb() -> float:
    import resource
    import sys

    r = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return r / (1 << 20) if sys.platform == "darwin" else r / 1024


def _hundred(tmp_path: Path, **kw: float | int) -> TrainSandbox:
    path = tmp_path / "h.sqlite"
    TrainSandbox.build(path, [SandboxTable("wx", (("a", "INTEGER"),), [(i,) for i in range(100)])])
    return TrainSandbox.open(path, **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "query",
    [
        "SELECT length(randomblob(400000000))",
        "SELECT randomblob(400000000) AS b FROM wx LIMIT 5",
        "SELECT length(zeroblob(900000000))",
        "SELECT length(hex(zeroblob(600000)))",  # a derived 1.2 MB string
    ],
)
def test_an_oversized_value_is_refused_fast_with_bounded_memory(tmp_path: Path, query: str) -> None:
    sb = _hundred(tmp_path, timeout_s=1.0)
    rss0 = _maxrss_mb()
    t0 = time.monotonic()
    with pytest.raises(SandboxRefused) as e:
        sb.run(query)
    assert e.value.code == "TOO_BIG"
    assert time.monotonic() - t0 < 2.0
    assert _maxrss_mb() - rss0 < 64


def test_an_oversized_printf_is_null_fast_with_bounded_memory(tmp_path: Path) -> None:
    # SQLite's printf() returns NULL (not an error) when its output would pass
    # SQLITE_LIMIT_LENGTH: bounded, never a 900 MB string (before the fix: 900000000).
    sb = _hundred(tmp_path, timeout_s=1.0)
    rss0 = _maxrss_mb()
    t0 = time.monotonic()
    assert sb.run("SELECT length(printf('%.*c', 900000000, 'x'))")[1] == [(None,)]
    assert time.monotonic() - t0 < 2.0
    assert _maxrss_mb() - rss0 < 64


def test_a_result_above_the_byte_cap_is_refused_not_truncated(tmp_path: Path) -> None:
    # 100 rows x 800 kB (each under the per-value limit) = 80 MB > the 8 MB default cap.
    sb = _hundred(tmp_path)
    with pytest.raises(SandboxRefused) as e:
        sb.run("SELECT hex(zeroblob(400000)) FROM wx")
    assert e.value.code == "RESULT_CAP"
    (tmp_path / "s").mkdir()
    small = _hundred(tmp_path / "s", max_bytes=1000)
    with pytest.raises(SandboxRefused) as e:
        small.run("SELECT printf('%0100d', a) FROM wx")
    assert e.value.code == "RESULT_CAP"
    assert small.run("SELECT a FROM wx LIMIT 3")[1] == [(0,), (1,), (2,)]


def test_an_over_long_query_text_is_refused(tmp_path: Path) -> None:
    sb = _hundred(tmp_path)
    with pytest.raises(SandboxRefused) as e:
        sb.run("SELECT 1 " + "/*" + "x" * 200_000 + "*/")
    assert e.value.code == "SQL_TOO_LONG"


def test_the_connection_carries_the_sqlite_length_limits(tmp_path: Path) -> None:
    import sibyl.research.hunt_sandbox as hs_mod

    sb = _hundred(tmp_path)
    conn = sb._conn
    assert conn.getlimit(sqlite3.SQLITE_LIMIT_LENGTH) == hs_mod.MAX_VALUE_BYTES == 1_000_000
    assert conn.getlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH) == hs_mod.MAX_SQL_BYTES == 100_000


# ---- determinism independent of the SQLite library (PR3 review: header bytes 96-99) -----
def test_dump_sha256_ignores_the_writer_library_version_in_the_header(tmp_path: Path) -> None:
    a, b = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    TrainSandbox.build(a, _tables())
    TrainSandbox.build(b, list(reversed(_tables())))
    b.chmod(0o644)
    raw = bytearray(b.read_bytes())
    raw[96:100] = (3045001).to_bytes(4, "big")  # as if written by SQLite 3.45.1
    b.write_bytes(bytes(raw))
    assert a.read_bytes() != b.read_bytes()
    assert TrainSandbox.dump_sha256(a) == TrainSandbox.dump_sha256(b)
    c = tmp_path / "c.sqlite"
    t = _tables()
    TrainSandbox.build(c, [SandboxTable(t[0].name, t[0].columns, [("X", 3, 5.5)]), t[1]])
    assert TrainSandbox.dump_sha256(c) != TrainSandbox.dump_sha256(a)


# ---- panel round 1 fold (A2): one wide row is refused before it is built --------------
def test_r1_a2_a_wide_row_is_refused_before_it_is_allocated(tmp_path: Path) -> None:
    import tracemalloc

    import sibyl.research.hunt_sandbox as hs_mod

    p = tmp_path / "sb.sqlite"
    TrainSandbox.build(p, [SandboxTable("t", (("x", "INTEGER"),), [(1,)])])
    cols = ", ".join(f"randomblob(900000) AS c{i}" for i in range(100))
    with TrainSandbox.open(p) as sb:
        tracemalloc.start()
        try:
            with pytest.raises(SandboxRefused) as e:
                sb.run(f"SELECT {cols} FROM t")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert e.value.code == "TOO_BIG" and "too many columns" in e.value.detail
    bound = hs_mod.MAX_RESULT_COLUMNS * hs_mod.MAX_VALUE_BYTES
    assert peak < bound, (peak, bound)


def test_r1_a2_the_connection_caps_result_columns_and_fetches_one_row_at_a_time(
    tmp_path: Path,
) -> None:
    import sibyl.research.hunt_sandbox as hs_mod

    sb = _hundred(tmp_path)
    assert sb._conn.getlimit(sqlite3.SQLITE_LIMIT_COLUMN) == hs_mod.MAX_RESULT_COLUMNS == 64
    assert hs_mod._FETCH_CHUNK == 1
    cols64 = ", ".join(f"a AS c{i}" for i in range(64))
    assert len(sb.run(f"SELECT {cols64} FROM wx LIMIT 1")[0]) == 64
