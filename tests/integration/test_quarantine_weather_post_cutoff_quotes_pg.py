"""``scripts/quarantine_weather_post_cutoff_quotes.py`` on real Postgres: the cohort
filters, the write, idempotence, the restore, and the scorer reading the result.

ISOLATION. Every test runs in ONE transaction on one borrowed connection, ALWAYS rolled
back, so no row survives (``venue_determination`` is append-only: a leaked capture would
be permanent). The guard admits exactly the two test databases, by the configured name
AND the connected one. The seeded event is synthetic (Denver, 2027-01-15, so standard
time: the 10:00 MST cutoff is 17:00Z), and a test first requires that none of its
tickers exist. Rollback does not reset a sequence; these tables key by uuid, so none
moves.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import weather_fitness as wf

pytestmark = pytest.mark.integration

TEST_DATABASES = frozenset({"sibyl_gmk_test", "sibyl_test"})
_SPEC_PATH = (
    Path(__file__).resolve().parents[2] / "scripts" / "quarantine_weather_post_cutoff_quotes.py"
)


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("_q_wx_post_cutoff_pg", _SPEC_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


Q = _load()

EVENT = "WX:DAILY_HIGH:2027-01-15:DEN"
PREFIX = "KXHIGHDEN-27JAN15"
CUTOFF = datetime(2027, 1, 15, 17, 0, tzinfo=UTC)  # 10:00 MST
PASS_AT = CUTOFF - timedelta(hours=2)
SETTLED = datetime(2027, 1, 16, 12, 0, tzinfo=UTC)
WINDOW = {"window_start": datetime(2027, 1, 16, tzinfo=UTC),
          "window_end": datetime(2027, 1, 17, tzinfo=UTC)}  # fmt: skip
US = timedelta(microseconds=1)
OTHER_REASON = "weather_settle:iem_delta_gt_3f"


def _not_a_test_database(name: Any) -> str | None:
    if name in TEST_DATABASES:
        return None
    return f"run only against {' or '.join(sorted(TEST_DATABASES))}, not {name!r}"


@pytest.fixture(scope="module")
def sibyl_db():
    from sibyl.db import SibylDatabase, SibylDatabaseConfig

    try:
        database = SibylDatabase(SibylDatabaseConfig.from_env())
        if database.fetch_one_dict("SELECT 1 AS n") is None:
            pytest.skip("database returned no row")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"database not available: {exc}")
    yield database
    database.close()


class _Tx:
    """``run``'s and the scorer's handles (``execute``, ``fetch_all_dicts``), on one
    cursor inside the test's transaction."""

    def __init__(self, cur: Any) -> None:
        self.cur = cur

    def execute(self, sql: str, params: Any = None) -> None:
        self.cur.execute(sql, params)

    def fetch_all_dicts(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.cur.execute(sql, params)
        cols = [c[0] for c in self.cur.description]
        return [dict(zip(cols, row, strict=True)) for row in self.cur.fetchall()]


@contextmanager
def _transaction(sibyl_db: Any) -> Iterator[_Tx]:
    """One guarded transaction, ALWAYS rolled back."""
    why = _not_a_test_database(os.environ.get("DB_NAME"))
    assert why is None, why
    with sibyl_db.get_connection() as conn:
        try:
            cur = conn.cursor()
            cur.execute("SELECT current_database()")
            connected = _not_a_test_database(cur.fetchone()[0])
            assert connected is None, f"connected database: {connected}"
            yield _Tx(cur)
        finally:
            conn.rollback()


def _ledger(tx: _Tx, model_id: str, leg: str, *, quoted: datetime, predicted: datetime = PASS_AT,
            event: str = EVENT, strategy: str = "weather_baseline", domain: str = "weather",
            record_only: bool = True, is_backtest: bool = False, quarantined: bool = False,
            reason: str | None = None, p: float = 0.3) -> str:  # fmt: skip
    pid = str(uuid.uuid4())
    tx.execute(
        "INSERT INTO alpha_event_ledger (prediction_id, model_id, model_version, domain, "
        "contract_id, predicted_prob, predicted_at, settled_at, outcome, quarantined, "
        "quarantine_reason, is_backtest, strategy, record_only, side, event_ticker, "
        "quote_bid_cents, quote_ask_cents, quote_observed_at) VALUES "
        "(%s, %s, 1, %s, %s, %s, %s, %s, NULL, %s, %s, %s, %s, %s, 'yes', %s, 20, 30, %s)",
        (pid, model_id, domain, f"{PREFIX}-{leg}", p, predicted, SETTLED, quarantined, reason,
         is_backtest, strategy, record_only, event, quoted),
    )  # fmt: skip
    return pid


def _capture(tx: _Tx, leg: str, result: str) -> None:
    ticker = f"{PREFIX}-{leg}"
    tx.execute(
        "INSERT INTO venue_determination (determination_id, venue_ticker, requested_ticker, "
        "domain, venue, venue_result, venue_status, fetched_at, http_status, fetch_error, "
        "attachment, source_url) VALUES (%s, %s, %s, 'weather', 'kalshi', %s, 'finalized', "
        "%s, 200, NULL, 'confirmed', 'https://example.invalid')",
        (str(uuid.uuid4()), ticker, ticker, result, SETTLED),
    )


def _seed(tx: _Tx) -> dict[str, str]:
    """The ladder (two leaked legs, two clean), its captures, and one leaked canary per
    filter the scan must apply. Returns label -> prediction_id."""
    found = (
        tx.fetch_all_dicts(
            "SELECT count(*) AS n FROM alpha_event_ledger WHERE contract_id LIKE %s",
            (f"{PREFIX}-%",),
        )[0]["n"]
        + tx.fetch_all_dicts(
            "SELECT count(*) AS n FROM venue_determination WHERE requested_ticker LIKE %s",
            (f"{PREFIX}-%",),
        )[0]["n"]
    )
    assert found == 0, f"rows for {PREFIX} already exist; this test needs its event alone"
    model_id = f"__itest_wxcut_{uuid.uuid4().hex[:10]}"
    tx.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'weather', 1, '/dev/null', 'candidate')",
        (model_id,),
    )
    late = CUTOFF + timedelta(hours=1)
    ids = {
        "clean": _ledger(tx, model_id, "B60.5", quoted=PASS_AT),
        "leaked": _ledger(tx, model_id, "B62.5", quoted=late, p=0.5),
        "at_cutoff": _ledger(tx, model_id, "B64.5", quoted=CUTOFF),
        "just_before": _ledger(tx, model_id, "T65", quoted=CUTOFF - US),
        # Canaries: each leaked, each outside what the scorer scores.
        "other_strategy": _ledger(tx, model_id, "CAN-STRAT", quoted=late, strategy="weather_ensemble"),
        "backtest": _ledger(tx, model_id, "CAN-BT", quoted=late, is_backtest=True),
        "not_record_only": _ledger(tx, model_id, "CAN-RO", quoted=late, record_only=False),
        "pre_epoch": _ledger(
            tx, model_id, "CAN-EPOCH", event="WX:DAILY_HIGH:2026-09-15:DEN",
            predicted=datetime(2026, 9, 15, 14, 0, tzinfo=UTC),
            quoted=datetime(2026, 9, 15, 17, 0, tzinfo=UTC),
        ),
        "other_reason": _ledger(tx, model_id, "CAN-Q", quoted=late, quarantined=True,
                                reason=OTHER_REASON),
        "other_domain": _ledger(tx, model_id, "CAN-DOM", quoted=late, domain="crypto"),
    }  # fmt: skip
    for leg, result in (("B60.5", "no"), ("B62.5", "yes"), ("B64.5", "no"), ("T65", "no")):
        _capture(tx, leg, result)
    return ids


def _state(tx: _Tx, ids: dict[str, str]) -> dict[str, tuple[bool, str | None]]:
    rows = tx.fetch_all_dicts(
        "SELECT prediction_id::text AS pid, COALESCE(quarantined, FALSE) AS q, "
        "quarantine_reason AS r FROM alpha_event_ledger WHERE prediction_id = ANY(%s::uuid[])",
        (list(ids.values()),),
    )
    by_pid = {r["pid"]: (r["q"], r["r"]) for r in rows}
    return {label: by_pid[pid] for label, pid in ids.items()}


def _others_digest(tx: _Tx) -> str:
    """Every ledger row the seed did not write: its quarantine state, digested."""
    rows = tx.fetch_all_dicts(
        "SELECT prediction_id::text AS pid, COALESCE(quarantined, FALSE) AS q, "
        "quarantine_reason AS r FROM alpha_event_ledger WHERE contract_id NOT LIKE %s "
        "ORDER BY prediction_id",
        (f"{PREFIX}-%",),
    )
    return hashlib.sha256(repr([tuple(r.values()) for r in rows]).encode()).hexdigest()


def _columns_digest(tx: _Tx, ids: dict[str, str]) -> str:
    """Every column of the seeded rows EXCEPT quarantined and quarantine_reason."""
    rows = tx.fetch_all_dicts(
        "SELECT (to_jsonb(l) - 'quarantined' - 'quarantine_reason')::text AS j "
        "FROM alpha_event_ledger l WHERE prediction_id = ANY(%s::uuid[]) ORDER BY prediction_id",
        (list(ids.values()),),
    )
    return hashlib.sha256("|".join(r["j"] for r in rows).encode()).hexdigest()


UNTOUCHED = (False, None)


def test_apply_flags_exactly_the_look_ahead_legs_and_touches_nothing_else(sibyl_db, capsys):
    with _transaction(sibyl_db) as tx:
        ids = _seed(tx)
        before, others, columns = _state(tx, ids), _others_digest(tx), _columns_digest(tx, ids)
        assert Q.run(tx) == 0  # dry-run
        assert _state(tx, ids) == before
        assert Q.run(tx, apply=True) == 0
        after = _state(tx, ids)
        assert after["leaked"] == after["at_cutoff"] == (True, Q.REASON)
        for label in ("clean", "just_before", "other_strategy", "backtest", "not_record_only",
                      "pre_epoch", "other_domain"):  # fmt: skip
            assert after[label] == UNTOUCHED, label
        assert after["other_reason"] == (True, OTHER_REASON)  # its own provenance kept
        assert _others_digest(tx) == others
        # Round 2 (OpenAI): nothing else on the seeded rows moved, only the two flags.
        assert _columns_digest(tx, ids) == columns
        out = capsys.readouterr().out
        assert "DEN 2027-01-15: 2" in out and "flagged 2 of 2 row(s)" in out
        # Round 2 (Grok): the leaked canary already quarantined under another reason is
        # reported by that reason, and kept it (asserted above).
        assert "already quarantined under ANOTHER reason (report only, never overwritten): 1" in out
        assert f"{OTHER_REASON!r}: 1" in out
        # The pass keeps clean legs, so it is not WHOLE-PASS.
        assert f"{EVENT} @ {PASS_AT.isoformat()}: 2 of 4\n" in out and "WHOLE-PASS" not in out


def test_a_second_apply_changes_zero_rows(sibyl_db, capsys):
    with _transaction(sibyl_db) as tx:
        ids = _seed(tx)
        assert Q.run(tx, apply=True) == 0
        once, others = _state(tx, ids), _others_digest(tx)
        capsys.readouterr()
        assert Q.run(tx, apply=True) == 0
        assert _state(tx, ids) == once and _others_digest(tx) == others
        out = capsys.readouterr().out
        assert "LOOK-AHEAD, to quarantine: 0" in out and "nothing new to flag" in out
        # Our own flagged rows are never "another reason": the foreign bucket still holds
        # only the other-reason canary.
        assert "already quarantined under ANOTHER reason (report only, never overwritten): 1" in out


def test_the_scorer_reads_the_quarantined_legs_as_rest_of_ladder(sibyl_db):
    """The real cohort SQL (its ``NOT COALESCE(quarantined, FALSE)``) and the real
    scorer: the two leaked legs leave the priced cells for the rest cell, and the event
    is still scored."""
    with _transaction(sibyl_db) as tx:
        _seed(tx)
        before = wf.load_weather_fitness_rows(tx, **WINDOW)
        leaked = {f"{PREFIX}-B62.5", f"{PREFIX}-B64.5"}
        assert before.n_events == 1
        assert {r.contract_id for r in before.rows if not r.is_rest} >= leaked
        assert Q.run(tx, apply=True) == 0
        after = wf.load_weather_fitness_rows(tx, **WINDOW)
        assert after.n_events == before.n_events == 1
        assert after.unpriced_legs == before.unpriced_legs + 2
        assert not leaked & {r.contract_id for r in after.rows if not r.is_rest}
        assert any(r.is_rest for r in after.rows)


def test_restore_unflags_only_this_scripts_reason(sibyl_db, capsys):
    with _transaction(sibyl_db) as tx:
        ids = _seed(tx)
        assert Q.run(tx, apply=True) == 0
        assert Q.run(tx, restore=True) == 0  # a restore dry-run changes nothing
        assert _state(tx, ids)["leaked"] == (True, Q.REASON)
        assert Q.run(tx, restore=True, apply=True) == 0
        after = _state(tx, ids)
        assert after["leaked"] == after["at_cutoff"] == UNTOUCHED
        assert after["other_reason"] == (True, OTHER_REASON)
