"""tests/integration/research/test_hunt_windows_sql_pg.py — the REAL hunt_windows.sql on PG.

Audit #11: ``build_packets.check_windows`` refuses a ``train_end`` on or after any opened
holdout window's start, but it can only refuse what ``hunt_windows.sql`` returns. A fake
runner cannot see a stage filter or a JSON path, so this drives the committed query on
Postgres, over rows written by the real producers (``hunt.open_season`` /
``hunt.open_window``; the charge row mirrors ``hunt._claim``), all inside ONE transaction
that is rolled back (``research_verdicts`` is append-only).

Requires a reachable Postgres with migrations at head.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt
from sibyl.research.verdicts import insert_verdict_on

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "hunt_build_packets", REPO / "scripts" / "hunt" / "build_packets.py"
)
assert _spec is not None and _spec.loader is not None
bp = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("hunt_build_packets", bp)
_spec.loader.exec_module(bp)

TODAY = date(2090, 1, 1)  # after every real season clock and window, so the writers accept


@pytest.fixture(scope="module")
def sibyl_db():
    from sibyl.db import SibylDatabase, SibylDatabaseConfig

    try:
        database = SibylDatabase(SibylDatabaseConfig.from_env())
        if database.fetch_one_dict("SELECT 1 AS n") is None:
            pytest.skip("database returned no row")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"database not available: {exc}")
    row = database.fetch_one_dict(
        "SELECT to_regclass('public.research_verdicts') IS NOT NULL AS present"
    )
    if not row or not row["present"]:
        database.close()
        pytest.skip("research_verdicts absent — run `alembic upgrade head`")
    yield database
    database.close()


class _OneTx:
    """A ``db`` for the hunt writers whose ``transaction()`` is the test's open connection:
    nothing commits; ``get_connection`` rolls everything back at the end."""

    def __init__(self, conn: Any) -> None:
        self.conn = conn

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        yield self.conn


@pytest.fixture
def tx(sibyl_db) -> Iterator[_OneTx]:
    with sibyl_db.get_connection() as conn:
        yield _OneTx(conn)
        conn.rollback()


def _tag() -> str:
    return uuid.uuid4().hex[:10]


def _open(tx: _OneTx, domain: str, window: str, start: str, end: str) -> None:
    season = f"s-{_tag()}"
    hunt.open_season(tx, domain=domain, season=season, clock_end="2099-12-31",
                     opened_by="pytest", today=TODAY)  # fmt: skip
    hunt.open_window(tx, domain=domain, window=window, start=start, end=end, season=season,
                     units=3, opened_by="pytest", today=TODAY)  # fmt: skip


def _charge(tx: _OneTx, domain: str, window: str, start: str, end: str) -> None:
    """A validate_charge row as ``hunt._claim`` writes it (``bar.window``,
    ``reason_detail.window``), with NO window_open record beside it."""
    with tx.conn.cursor() as cur:
        insert_verdict_on(
            cur, subject_kind=hunt.HUNT_SUBJECT_KIND, source="sibyl.research.hunt",
            write_trigger="freeze", subject_id=f"spec-{_tag()}", domain=domain,
            definition={"t": _tag()}, outcome=hunt.CHARGE_OUTCOME, stage=hunt.STAGE_CHARGE,
            reason_code=hunt.CHARGE_REASON, idempotency_key=f"hunt-charge:{domain}:{window}:1",
            written_by="pytest",
            reason_detail={"alpha": 0.03, "n": 10, "window": window, "i": 1, "season": "x",
                           "calibration": []},
            bar={"alpha": 0.03, "slot": 1, "test": "t", "window": {"start": start, "end": end}},
        )  # fmt: skip


def _session(tx: _OneTx, domain: str, train_end: str, ids: set[str]) -> Any:
    """A build_packets Session whose runner executes the committed SQL on ``tx``'s
    connection. psql's ``:'var'`` becomes a bound parameter. Rows are kept only for this
    test's window ids, so a shared dev DB's own ledger rows cannot decide a verdict."""
    variables = {"domain": domain, "train_end": train_end}

    def runner(*, name: str, sql: str, variables: dict[str, str], timeout_s: int) -> str:
        names = set(re.findall(r":'(\w+)'", sql))
        assert names <= set(variables), names - set(variables)
        assert "%" not in sql
        with tx.conn.cursor() as cur:
            cur.execute(re.sub(r":'(\w+)'", r"%(\1)s", sql), variables)
            lines = [r[0] for r in cur.fetchall()]
        return "\n".join(ln for ln in lines if any(f'"{i}"' in ln for i in ids))

    return bp.Session(runner=runner, variables=variables, timeout_s=60, meta={})


def test_an_opened_uncharged_window_covering_train_end_refuses(tx: _OneTx) -> None:
    w = f"wx-{_tag()}"
    _open(tx, "weather", w, "2090-06-01", "2090-06-30")
    s = _session(tx, "weather", "2090-06-15", {w})
    rows = s.objects(bp.WINDOWS_SQL)
    assert rows == [
        {"window_id": w, "stage": "window_open", "start": "2090-06-01", "end": "2090-06-30"}
    ]
    with pytest.raises(bp.hp.PacketRefused, match="TRAIN_OVERLAPS_HOLDOUT|on/after window"):
        bp.check_windows(s, "2090-06-15")


def test_a_validate_charge_window_still_refuses(tx: _OneTx) -> None:
    w = f"wx-{_tag()}"
    _charge(tx, "weather", w, "2090-06-01", "2090-06-30")
    s = _session(tx, "weather", "2090-06-01", {w})
    assert [r["stage"] for r in s.objects(bp.WINDOWS_SQL)] == ["validate_charge"]
    with pytest.raises(bp.hp.PacketRefused):
        bp.check_windows(s, "2090-06-01")


def test_an_opened_and_charged_window_reads_both_records(tx: _OneTx) -> None:
    w = f"wx-{_tag()}"
    _open(tx, "weather", w, "2090-06-01", "2090-06-30")
    _charge(tx, "weather", w, "2090-06-01", "2090-06-30")
    rows = _session(tx, "weather", "2090-05-31", {w}).objects(bp.WINDOWS_SQL)
    assert sorted(r["stage"] for r in rows) == ["validate_charge", "window_open"]
    assert {(r["start"], r["end"]) for r in rows} == {("2090-06-01", "2090-06-30")}


def test_another_domains_opened_window_does_not_refuse(tx: _OneTx) -> None:
    w = f"nfl-{_tag()}"
    _open(tx, "nfl", w, "2090-06-01", "2090-06-30")
    s = _session(tx, "weather", "2090-06-15", {w})
    assert bp.check_windows(s, "2090-06-15") == []


def test_an_opened_window_starting_after_train_end_does_not_refuse(tx: _OneTx) -> None:
    w = f"wx-{_tag()}"
    _open(tx, "weather", w, "2090-06-01", "2090-06-30")
    s = _session(tx, "weather", "2090-05-31", {w})
    assert [r["window_id"] for r in bp.check_windows(s, "2090-05-31")] == [w]
