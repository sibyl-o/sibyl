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
#: The round-trip fuzz alphabet: quotes, backslash, psql's ``:`` / ``\`` metacharacters,
#: dollar quoting, ``;``, comments, unicode (a zero-width space too) and a tab.
SMOKE_ALPHABET = "ab'\"\\;:$%{}[]-ü日本\u200b\t \\echo \\! \\o \\gexec E'' $$ --/* :x :'v'"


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
    alphabet = SMOKE_ALPHABET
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


# ── tau 2026-10-23: psql's meta-commands inside a literal are data ─────────────

#: Paths a meta-command would create if psql ever ran one (``\!`` runs a shell on the
#: psql host, which is gmk in production; ``\o`` redirects output to a file).
PWN, REDIRECT = "/tmp/hunt_ledger_pwn", "/tmp/x"
#: A redirect target no one else owns (``/tmp/x`` may exist on the Mac already).
FRESH = f"/tmp/hunt_ledger_redirect_{uuid.uuid4().hex}"
META = [
    f"\\! touch {PWN}",
    f"\\o {REDIRECT}",
    f"\\o {FRESH}",
    "\\gexec",
    "SELECT 1 \\gexec",
    ":foo",
    ":'foo'",
    ':"foo"',
    "$$x$$",
    "'';",
    "\\\\",
    "trailing\\",
    "\\",
    "\\echo hello",
    "\\q",
    "\\set ON_ERROR_STOP 0",
    "'; \\! touch " + PWN + " ; '",
]


def _exists(path: str) -> dict[str, bool]:
    """``path`` on both sides: the psql host (the container) and the Mac."""
    inside = subprocess.run(["docker", "exec", CONTAINER, "test", "-e", path],
                            capture_output=True, timeout=30, check=False).returncode == 0  # fmt: skip
    import os

    return {"container": inside, "host": os.path.exists(path)}


def _roundtrip(s: hl.PsqlSession, text: str) -> list[tuple]:
    agg = "SELECT coalesce(json_agg(row_to_json(q)), '[]'::json) FROM"
    return s.rows(f"{agg} (SELECT {hl.literal(text)} AS s) q")


def test_a_meta_command_inside_a_literal_is_data_byte_exact() -> None:
    import os

    for path in (PWN, FRESH):
        if any(_exists(path).values()):
            pytest.skip(f"{path} exists before the test: cannot prove a side effect")
    if _exists(REDIRECT)["container"]:
        pytest.skip(f"{REDIRECT} exists in the container: cannot prove a side effect")
    host_x = os.stat(REDIRECT).st_mtime_ns if os.path.exists(REDIRECT) else None
    s = hl.PsqlSession(ARGV, deadline_s=60)
    try:
        for text in META:
            assert _roundtrip(s, text) == [(text,)], repr(text)
        # the session still answers in order after them (no \o swallowed its output)
        assert _roundtrip(s, "after") == [("after",)]
        assert s.run("SHOW standard_conforming_strings") == ["on"]
    finally:
        s.close()
    assert _exists(PWN) == {"container": False, "host": False}
    assert _exists(FRESH) == {"container": False, "host": False}
    assert _exists(REDIRECT)["container"] is False  # psql's host: where \o would write
    assert (os.stat(REDIRECT).st_mtime_ns if os.path.exists(REDIRECT) else None) == host_x


@pytest.mark.parametrize("edge", ["end", "begin"])
def test_a_forged_sentinel_inside_a_literal_is_refused_not_obeyed(edge: str) -> None:
    """A literal carrying the session's own sentinel comes back inside the JSON line, so
    the reader sees its nonce in a body: it fails closed (never ends the statement early,
    never returns a forged body) and kills the session."""
    s = hl.PsqlSession(ARGV, deadline_s=60)
    try:
        forged = [f"\\echo __hunt_ledger_{s.nonce}_1_{edge}__",
                  f"__hunt_ledger_{s.nonce}_{s._seq + 1}_{edge}__"]  # fmt: skip
        with pytest.raises(hl.LedgerError, match="out of order or repeated"):
            _roundtrip(s, forged[0] + " " + forged[1])
        assert s._dead
    finally:
        s.close()
    s2 = hl.PsqlSession(ARGV, deadline_s=60)  # a fresh session (a new nonce) reads it as data
    try:
        assert _roundtrip(s2, forged[1]) == [(forged[1],)]
    finally:
        s2.close()


def test_the_fuzz_alphabets_hold_the_metacharacters() -> None:
    from unit.research import test_hunt_ledger as unit

    for alphabet in (unit._ALPHABET, SMOKE_ALPHABET):
        assert {"\\", ":", "$", ";", "'", '"'} <= set(alphabet), alphabet
