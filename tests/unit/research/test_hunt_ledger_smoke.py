"""The gmk ledger's session against a REAL psql (tau 2026-10-23, PR B1): the Mac dev
container ``sibyl-mac-db-1`` (database ``sibyl_gmk_test``), never gmk. Every transaction is
a rehearsal (``GmkLedger(commit=False)``: ROLLBACK), so nothing is written; the last test
reads the ledger back in a fresh session and finds no row. Integration: skipped without
docker or the container."""

from __future__ import annotations

import random
import shutil
import subprocess
import uuid

import pytest

from sibyl.research import hunt, verdicts
from sibyl.research import hunt_ledger as hl
from sibyl.research.verdicts import HUNT_SUBJECT_KIND

pytestmark = pytest.mark.integration

CONTAINER, DATABASE = "sibyl-mac-db-1", "sibyl_gmk_test"
ARGV = hl.psql_argv(None, container=CONTAINER, database=DATABASE)


def _container_up() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        out = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True,
                             text=True, timeout=10, check=False)  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return False
    return CONTAINER in out.stdout.split()


@pytest.fixture(scope="module", autouse=True)
def _needs_the_container() -> None:
    if not _container_up():
        pytest.skip(f"no {CONTAINER} container")


def _ledger_rows(domain: str) -> list[dict]:
    db = hl.GmkLedger(argv=ARGV, commit=False)
    try:
        with db.transaction() as conn, conn.cursor() as cur:
            return hunt._read_ledger(cur, domain)
    finally:
        db.close()


def test_a_fuzzed_literal_round_trips_through_psql() -> None:
    rng = random.Random(1)
    alphabet = "ab'\"\\;:$%{}[]-ü日本\u200b\t \\echo E'' $$ --/* :x :'v'"
    cases = ["".join(rng.choice(alphabet) for _ in range(rng.randint(0, 30))) for _ in range(200)]
    s = hl.PsqlSession(ARGV, deadline_s=60)
    try:
        for text in cases:
            q = f"SELECT coalesce(json_agg(row_to_json(q)), '[]'::json) FROM (SELECT {hl.literal(text)} AS s) q"  # noqa: E501
            assert s.rows(q) == [(text,)], text
    finally:
        s.close()


def test_a_rehearsed_insert_returns_its_id_and_leaves_no_row() -> None:
    key = f"hunt-smoke:{uuid.uuid4().hex}"
    db = hl.GmkLedger(argv=ARGV, commit=False)
    try:
        with db.transaction() as conn, conn.cursor() as cur:
            cur.execute(hunt._LOCK, (hunt.domain_lock("weather"),))
            before = hunt._read_ledger(cur, "weather")
            vid = verdicts.insert_verdict_on(
                cur, subject_kind=HUNT_SUBJECT_KIND, subject_id="smoke", domain="weather",
                definition={"smoke": key}, outcome="ABANDONED", stage="season_open",
                reason_code="season_open", idempotency_key=key, source=hl.HUNT_SOURCE,
                written_by="b1-smoke", write_trigger="operator",
                reason_detail={"season": "smoke", "why": "it's a \\ \"quote\" 日本"},
            )  # fmt: skip
            assert isinstance(vid, int)
            inside = hunt._read_ledger(cur, "weather")
            assert len(inside) == len(before) + 1
            (mine,) = [r for r in inside if r["verdict_id"] == vid]
            assert mine["reason_detail"]["why"] == 'it\'s a \\ "quote" 日本'
            again = verdicts.insert_verdict_on(
                cur, subject_kind=HUNT_SUBJECT_KIND, subject_id="smoke", domain="weather",
                definition={"smoke": key}, outcome="ABANDONED", stage="season_open",
                reason_code="season_open", idempotency_key=key, source=hl.HUNT_SOURCE,
                written_by="b1-smoke", write_trigger="operator",
            )  # fmt: skip
            assert again is None  # the key is taken: ON CONFLICT DO NOTHING
    finally:
        db.close()
    assert all(r["verdict_id"] != vid for r in _ledger_rows("weather"))


def test_open_season_runs_end_to_end_in_a_rehearsal() -> None:
    domain = next((d for d in sorted(hunt.HUNT_DOMAINS)
                   if hunt.open_season_of(_ledger_rows(d), hunt.hunt_today()) is None), None)  # fmt: skip
    if domain is None:
        pytest.skip("every domain has an open season in the dev copy")
    season = f"smoke-{uuid.uuid4().hex[:8]}"
    db = hl.GmkLedger(argv=ARGV, commit=False)
    try:
        s = hunt.open_season(db, domain=domain, season=season, clock_end=None,
                             opened_by="b1-smoke", today=hunt.hunt_today())  # fmt: skip
    finally:
        db.close()
    assert s == hunt.Season(season, None)
    rows = _ledger_rows(domain)
    assert not any((r.get("reason_detail") or {}).get("season") == season for r in rows)
    assert hunt.open_season_of(rows, hunt.hunt_today()) is None


def test_a_psql_error_ends_the_session_and_rolls_back() -> None:
    before = len(_ledger_rows("weather"))
    db = hl.GmkLedger(argv=ARGV, commit=False)
    key = f"hunt-smoke:{uuid.uuid4().hex}"
    try:
        with pytest.raises(hl.LedgerError), db.transaction() as conn, conn.cursor() as cur:
            cur.execute(hunt._LOCK, (hunt.domain_lock("weather"),))
            verdicts.insert_verdict_on(
                cur, subject_kind=HUNT_SUBJECT_KIND, subject_id="smoke", domain="weather",
                definition={"smoke": key}, outcome="ABANDONED", stage="season_open",
                reason_code="season_open", idempotency_key=key, source=hl.HUNT_SOURCE,
                written_by="b1-smoke", write_trigger="operator",
            )  # fmt: skip
            # a statement the server rejects: psql exits (ON_ERROR_STOP), the stream ends
            # before its end sentinel, and the dropped session rolls the insert back
            cur._session.run("SELECT 1/0")
    finally:
        db.close()
    assert len(_ledger_rows("weather")) == before
