"""The NFL realized_value backfill's two statements, PLANNED by real Postgres.

`tests/unit/scripts/test_backfill_realized_value.py` executes `_SETTLED_SQL` and
`_UPDATE_SQL` on sqlite, which proves what their predicates DO but not that Postgres
accepts them. sqlite stores BOOLEAN as 0/1, so `AND NOT is_backtest` rewritten as
`AND is_backtest = 0` passes there and fails on gmk with `operator does not exist:
boolean = integer` — a named survivor of the 2026-09-24 panel round on #2305. The
daily timer would then page every morning (loud, not silent), but nothing in CI saw it.

Postgres type-checks a statement when it plans it, so executing each once is enough
to catch that class: the SELECT for a domain, the UPDATE for a prediction_id that
cannot exist. No rows are seeded, none can match, and the connection rolls back on
exit (`get_db().get_connection()`), so this is safe against any database it reaches.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backfill_realized_value.py"

# A UUID nothing will ever carry (the column is `prediction_id UUID PRIMARY KEY`).
_NO_SUCH_PREDICTION = "00000000-0000-0000-0000-000000000000"


def _load():
    spec = importlib.util.spec_from_file_location("backfill_realized_value_sql", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load()


@pytest.fixture(scope="module")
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
    cursor.execute(mod._SETTLED_SQL, ("nfl",))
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
    cursor.fetchall()


def test_postgres_accepts_the_idempotent_update(cursor) -> None:
    cursor.execute(mod._UPDATE_SQL, (0.0, _NO_SUCH_PREDICTION))
    assert cursor.rowcount == 0, "an id that cannot exist matched a row"
