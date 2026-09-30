"""#2427 round 3 on REAL PostgreSQL: the incident store is the watch's truth.

The REAL ``IncidentStore`` (its own SQL: the upsert on the open signature, the scheduled
close, ``latest_incidents``) under the REAL ``IncidentIngress``, and the REAL
``scripts/flip_write_watch.py`` ``main()`` reading the REAL ``ATTEMPTS_SQL``, all in a
throwaway schema holding copies of ``incidents`` and ``research_verdicts`` (schema-local
sequences; the search path is that schema alone). Dropped at the end, whatever happened.

Each property is pinned from BOTH sides (tau, round 3): a close with no new failure is
not re-paged / a new failure (a higher verdict_id) re-pages; a recovery whose close is
already scheduled is not sent again / an unscheduled one is; an open incident's paged
failure is still read once it leaves the window / nothing older is.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from .test_live_gate_decisions_pg import _local_sequences, _SchemaDb, _unavailable

pytestmark = pytest.mark.integration

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "flip_write_watch.py"
_COPIED = ("incidents", "research_verdicts")
NOW = datetime.now(UTC)


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("flip_write_watch_script_pg", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # a dataclass resolves its module through sys.modules
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


class _Db(_SchemaDb):
    """``_SchemaDb`` plus the ``get_connection`` the incident store reads through."""

    @contextmanager
    def get_connection(self) -> Any:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


@contextmanager
def _schema() -> Any:
    psycopg2 = pytest.importorskip("psycopg2")
    from sibyl.db import SibylDatabaseConfig

    url = SibylDatabaseConfig.from_env().to_url()
    try:
        admin = psycopg2.connect(url)
    except Exception as exc:  # noqa: BLE001
        _unavailable(f"no database: {type(exc).__name__}")
    schema = f"s3a1_itest_{uuid.uuid4().hex[:10]}"
    try:
        with admin.cursor() as cur:
            for table in _COPIED:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    _unavailable(f"public.{table} absent (its migration is not applied)")
            cur.execute(f"CREATE SCHEMA {schema}")
            for table in _COPIED:
                cur.execute(f"CREATE TABLE {schema}.{table} (LIKE public.{table} INCLUDING ALL)")
                _local_sequences(cur, schema, table)
        admin.commit()
        yield _Db(url, schema)
    finally:
        admin.rollback()
        with admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        admin.commit()
        admin.close()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """(sdb, store, run): incidents ON through a real ingress on the schema's store, NO
    Slack configured; ``run(lookback_days)`` drives the real ``main()``, recording sends."""
    from sibyl.monitoring import incident_hook
    from sibyl.monitoring.incident_ingress import IncidentIngress
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector
    from sibyl.monitoring.incident_store import IncidentStore

    with _schema() as sdb:
        store = IncidentStore.__new__(IncidentStore)
        store._db, store._event_hook = sdb, None
        ingress = IncidentIngress(store, DryRunProjector())
        monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
        for var in ("SIBYL_WEBHOOK_URLS", "SLACK_WEBHOOK_URL", "SLACK_BOT_TOKEN"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(incident_hook, "get_ingress", lambda: ingress)
        S = _load()
        sent: list[str] = []

        def notify(event: str, message: str, details: dict, severity: str) -> bool:
            sent.append(event)
            return S._webhook_notify(event, message, details, severity)

        def run(lookback_days: int = 30) -> int:
            return S.main(
                ["--artifact", str(tmp_path / "watch.json"), "--lookback-days", str(lookback_days)],
                _db=sdb,
                _notify=notify,
            )

        yield sdb, store, run, sent


def _verdict(sdb: Any, outcome: str, at: datetime, *, domain: str = "weather",
             kind: str | None = "registry_write_failed") -> int:  # fmt: skip
    """One auto_promote row with an EXPLICIT decided_at (a raw insert: the archive is
    append-only, so an aged row cannot be made by an UPDATE). Returns its verdict_id."""
    detail: dict[str, Any] = {}
    if kind is not None:
        detail["write_failure"] = {"kind": kind, "exc_type": "UndefinedTable", "pgcode": "42P01"}
    key = f"auto_promote|{domain}|t|3|x|bar:d|run:{uuid.uuid4().hex}"
    row = sdb.execute_returning(
        "INSERT INTO research_verdicts (subject_kind, subject_id, subject_fingerprint, domain,"
        " idempotency_key, outcome, stage, reason_code, reason_detail, decided_at, source,"
        " written_by, write_trigger) VALUES ('model', 't', 'fp', %s, %s, %s, 'auto_promote',"
        " 'text', %s::jsonb, %s, 'test', 'test:pg2427r3', 'test') RETURNING verdict_id",
        (domain, key, outcome, json.dumps(detail), at),
    )
    return int(row[0])


def _incidents(sdb: Any) -> list[dict[str, Any]]:
    return sdb.fetch_all_dicts(
        "SELECT id, state, recovery_pending_since IS NOT NULL AS closing, "
        "payload->'details'->>'failure_verdict_id' AS recorded "
        "FROM incidents WHERE event_type = 'flip_write_failed' ORDER BY id"
    )


def test_latest_incidents_is_the_latest_row_per_domain_in_any_state() -> None:
    """Kimi (round 2): the store query's REAL SQL, never through a fake."""
    from sibyl.monitoring.incident_store import IncidentStore

    with _schema() as sdb:
        store = IncidentStore.__new__(IncidentStore)
        store._db, store._event_hook = sdb, None

        def rec(sig: str, domain: str, n: int, event: str = "flip_write_failed") -> int:
            return store.record(
                signature_hash=sig, signature_debug=sig, event_type=event, domain=domain,
                entity=None, severity="critical",
                payload={"message": "m", "details": {"failure_verdict_id": n}},
            ).id  # fmt: skip

        old = rec("a1", "weather", 10)
        store.close(old, close_reason="operator_resolved")
        newest_weather = rec("a2", "weather", 20)
        store.schedule_close(newest_weather)
        crypto = rec("b1", "crypto", 30)
        rec("c1", "weather", 99, event="another_fault")
        latest = {r["domain"]: r for r in store.latest_incidents("flip_write_failed")}
        assert set(latest) == {"weather", "crypto"}
        w, c = latest["weather"], latest["crypto"]
        assert (w["id"], w["active"], w["closing"]) == (newest_weather, True, True)
        assert w["payload"]["details"]["failure_verdict_id"] == 20
        assert (c["id"], c["active"], c["closing"]) == (crypto, True, False)
        assert (w["close_reason"], c["close_reason"]) == (None, None)
        store.close(crypto, close_reason="operator_resolved")
        (c,) = [r for r in store.latest_incidents("flip_write_failed") if r["domain"] == "crypto"]
        assert (c["active"], c["state"], c["close_reason"]) == (
            False,
            "resolved",
            "operator_resolved",
        )
        store.close(newest_weather, close_reason="auto_resolved")  # the sweep, after a recovery
        (w,) = [r for r in store.latest_incidents("flip_write_failed") if r["domain"] == "weather"]
        assert (w["id"], w["active"], w["close_reason"]) == (newest_weather, False, "auto_resolved")


def test_a_close_with_no_new_failure_is_not_re_paged_and_a_new_failure_is(world: Any) -> None:
    sdb, store, run, sent = world
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=2))
    f2 = _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=1))
    assert run() == 42
    ((inc,),) = [_incidents(sdb)]
    assert int(inc["recorded"]) == f2
    store.close(inc["id"], close_reason="operator_resolved")
    assert run() == 42  # the streak stands ...
    assert sent == ["flip_write_failed"] and len(_incidents(sdb)) == 1  # ... not re-paged
    f3 = _verdict(sdb, "INSUFFICIENT", NOW)
    assert run() == 42
    assert sent == ["flip_write_failed", "flip_write_failed"]
    rows = _incidents(sdb)
    assert len(rows) == 2 and rows[-1]["state"] == "open" and int(rows[-1]["recorded"]) == f3


def test_two_failures_at_one_instant_re_page(world: Any) -> None:
    sdb, _store, run, sent = world
    at = NOW - timedelta(hours=1)
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=1))
    _verdict(sdb, "INSUFFICIENT", at)
    run()
    twin = _verdict(sdb, "INSUFFICIENT", at)
    run()
    assert sent == ["flip_write_failed", "flip_write_failed"]
    assert int(_incidents(sdb)[-1]["recorded"]) == twin


def test_a_recovery_is_sent_until_the_close_is_scheduled_and_never_again(world: Any) -> None:
    sdb, _store, run, sent = world
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=3))
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=2))
    run()
    _verdict(sdb, "PASS", NOW - timedelta(days=1), kind=None)
    assert run() == 0
    (inc,) = _incidents(sdb)
    assert inc["closing"] is True and inc["state"] == "open"
    assert run() == 0
    assert sent == ["flip_write_failed", "flip_write_recovered"]


def test_an_open_incident_s_failure_is_read_after_it_leaves_the_window(world: Any) -> None:
    """ATTEMPTS_SQL's second arm on real SQL: with a 1-day window, the paged failure (9
    days old) is still read, so nothing closes and a streak of one stands; an older
    failure is NOT read (below the paged id). A PASS inside the window then recovers."""
    sdb, _store, run, sent = world
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=10))
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=9))
    assert run(lookback_days=30) == 42
    assert run(lookback_days=1) == 0  # a streak of one (the paged failure), nothing sent
    assert sent == ["flip_write_failed"]
    (inc,) = _incidents(sdb)
    assert inc["state"] == "open" and inc["closing"] is False  # expiry closed nothing
    # NEW EVIDENCE beside the aged-out page: a failure inside the window. Read back to the
    # paged failure, it is a streak of 2 and re-pages; the window alone saw a streak of 1
    # and suppressed it (panel round 2).
    f3 = _verdict(sdb, "INSUFFICIENT", NOW - timedelta(hours=2))
    assert run(lookback_days=1) == 42
    assert sent == ["flip_write_failed", "flip_write_failed"]
    assert int(_incidents(sdb)[0]["recorded"]) == f3
    _verdict(sdb, "PASS", NOW, kind=None)
    assert run(lookback_days=1) == 0
    assert sent == ["flip_write_failed", "flip_write_failed", "flip_write_recovered"]
    assert _incidents(sdb)[0]["closing"] is True


# ── round 3's fold (tau, on the round-3 panel) ─────────────────────────────────


def test_m1_an_aged_incident_never_pulls_another_domain_s_aged_rows(world: Any) -> None:
    """DeepSeek's CRITICAL, on real SQL: weather open and aged; crypto has two AGED failures
    with ids above weather's floor and no incident. They are fetched (verdict_id >= the
    floor) and must be DROPPED (out of the window, and crypto reaches back nowhere)."""
    sdb, _store, run, sent = world
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=10))
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=9))
    assert run(lookback_days=30) == 42
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=8), domain="crypto")
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=7), domain="crypto")
    assert run(lookback_days=1) == 0
    assert sent == ["flip_write_failed"]  # weather's page only; crypto never pages


def test_m1_two_open_incidents_the_lower_one_still_re_pages(world: Any) -> None:
    """Weather recorded LOW, crypto recorded HIGH, both aged. A new weather failure inside
    the window, read back to weather's paged failure, is a streak of 2: re-page."""
    sdb, _store, run, sent = world
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=20))
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=19))
    assert run(lookback_days=30) == 42  # weather pages
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=10), domain="crypto")
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=9), domain="crypto")
    assert run(lookback_days=30) == 42  # crypto pages; weather standing
    assert sent == ["flip_write_failed", "flip_write_failed"]
    w3 = _verdict(sdb, "INSUFFICIENT", NOW - timedelta(hours=1))
    assert run(lookback_days=1) == 42
    assert sent == ["flip_write_failed"] * 3
    (weather,) = [r for r in _incidents(sdb) if int(r["recorded"]) == w3]
    assert weather["state"] == "open"


def test_m3_a_run_holding_the_lock_leaves_this_one_sending_nothing(world: Any) -> None:
    sdb, _store, run, sent = world
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=2))
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=1))
    with sdb.transaction() as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("sibyl.flip_write_watch",))
        assert run() == 1
    assert sent == [] and _incidents(sdb) == []
    assert run() == 42 and sent == ["flip_write_failed"]  # released: the next run pages


@pytest.mark.parametrize("state", ["investigating", "draft_pending_review"])
def test_m5_every_active_state_reads_active(world: Any, state: str) -> None:
    sdb, store, _run, _sent = world
    inc = store.record(
        signature_hash="s", signature_debug="s", event_type="flip_write_failed",
        domain="weather", entity=None, severity="critical",
        payload={"message": "m", "details": {"failure_verdict_id": 7}},
    ).id  # fmt: skip
    sdb.execute("UPDATE incidents SET state = %s WHERE id = %s", (state, inc))
    (row,) = store.latest_incidents("flip_write_failed")
    assert (row["state"], row["active"]) == (state, True)


def test_m5_a_page_worthy_streak_cancels_a_scheduled_close(world: Any) -> None:
    """The lifecycle: a scheduled close proceeds unless a page-worthy streak returns; its
    page re-fires the incident and NULLs recovery_pending_since."""
    sdb, _store, run, sent = world
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=5))
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=4))
    run()
    _verdict(sdb, "PASS", NOW - timedelta(days=3), kind=None)
    run()
    assert _incidents(sdb)[0]["closing"] is True
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=2))
    assert run() == 0 and _incidents(sdb)[0]["closing"] is True  # one failure: it proceeds
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=1))
    assert run() == 42
    (inc,) = _incidents(sdb)
    assert inc["closing"] is False and inc["state"] == "open"
    assert sent == ["flip_write_failed", "flip_write_recovered", "flip_write_failed"]


def test_m5_a_newest_failure_below_the_recorded_one_does_not_page(world: Any) -> None:
    """Kills `>` → `!=`: the incident records a HIGHER failure than the streak's newest."""
    sdb, _store, run, sent = world
    _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=2))
    f2 = _verdict(sdb, "INSUFFICIENT", NOW - timedelta(days=1))
    run()
    sdb.execute(
        "UPDATE incidents SET payload = jsonb_set(payload, '{details,failure_verdict_id}', "
        "to_jsonb(%s::bigint)) WHERE event_type = 'flip_write_failed'",
        (f2 + 1000,),
    )
    assert run() == 42
    assert sent == ["flip_write_failed"]
