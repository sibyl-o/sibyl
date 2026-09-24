"""The NFL realized_value backfill's two statements, PLANNED by real Postgres.

`tests/unit/scripts/test_backfill_realized_value.py` executes `_SETTLED_SQL` and
`_UPDATE_SQL` on sqlite, which proves what their predicates DO but not that Postgres
accepts them. sqlite stores BOOLEAN as 0/1, so `AND NOT is_backtest` rewritten as
`AND is_backtest = 0` passes there and fails on gmk with `operator does not exist:
boolean = integer` — a named survivor of the 2026-09-24 panel round on #2305. The
daily timer would then page every morning (loud, not silent), but nothing in CI saw it.

Postgres type-checks a statement while it analyses it, before a row is touched, so
neither statement has to do anything to fail that way. The SELECT runs wrapped as
`SELECT * FROM (...) LIMIT 0` — the inner WHERE is still analysed and the column
names still come back, and no row is read. The UPDATE runs under `EXPLAIN` without
`ANALYZE`, which plans it and does not execute it. Nothing is seeded and no ledger
row is read or written (the fixture's only other statement reads the catalog, via
`to_regclass`), and `SibylDatabase.get_connection` rolls back on exit regardless (its
`finally`), so pointing this at a live database costs a plan, not a row.

Each test takes its own connection: they used to share one module-scoped
transaction, so a SELECT that failed to plan aborted it and the UPDATE test then
"failed" on `InFailedSqlTransaction` — a second kill for a mutation its statement
does not contain (round 1 on #2324, five legs).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backfill_realized_value.py"

# Only ever EXPLAINed, never executed; any well-formed UUID would do.
_NO_SUCH_PREDICTION = "00000000-0000-0000-0000-000000000000"


def _load():
    spec = importlib.util.spec_from_file_location("backfill_realized_value_sql", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load()


@pytest.fixture
def cursor():
    try:
        from sibyl.db import get_db

        db = get_db()
        with db.get_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.alpha_event_ledger')")
            (found,) = cur.fetchone()
            if not found:
                pytest.skip("alpha_event_ledger not migrated in this database")
            yield cur
    except pytest.skip.Exception:
        raise
    except Exception as exc:  # noqa: BLE001 - no DB substrate here
        pytest.skip(f"postgres not available: {exc}")


def test_postgres_accepts_the_settled_select(cursor) -> None:
    cursor.execute(f"SELECT * FROM ({mod._SETTLED_SQL}) AS settled LIMIT 0", ("nfl",))
    # Seven columns, in the order `_process_domain` unpacks them. A reordered or
    # widened SELECT would still plan, so the shape is asserted too.
    assert [d.name for d in cursor.description] == [
        "prediction_id",
        "model_id",
        "model_version",
        "contract_id",
        "outcome",
        "realized_value",
        "quarantined",
    ]
    assert cursor.fetchall() == []


def test_postgres_accepts_the_idempotent_update(cursor) -> None:
    cursor.execute("EXPLAIN " + mod._UPDATE_SQL, (0.0, _NO_SUCH_PREDICTION))
    plan = [row[0] for row in cursor.fetchall()]
    assert plan and plan[0].startswith("Update on alpha_event_ledger"), plan
