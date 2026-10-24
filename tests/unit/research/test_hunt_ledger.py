"""sibyl.research.hunt_ledger: the hunt's gmk ledger over one ssh psql session (tau
2026-10-23, PR B1). Driven against a scripted psql (:class:`_FakePsql`): framing, the
deadline, the allowlist, the literal renderer, the transaction and a lost COMMIT
acknowledgement. The round trip through a REAL psql is test_hunt_ledger_smoke.py."""

from __future__ import annotations

import io
import json
import os
import random
import threading
from collections.abc import Callable
from typing import Any

import pytest

from sibyl.research import hunt, verdicts
from sibyl.research import hunt_ledger as hl
from sibyl.research.verdicts import HUNT_SUBJECT_KIND

Handler = Callable[[str, "_FakePsql"], list[str] | None]


class _FakePsql:
    """psql reading its script from stdin: ``\\echo X`` prints X, a statement (its lines
    up to one ending ``;``) prints what ``handler`` returns. ``None`` from the handler HANGS the
    session (nothing more is printed); :meth:`die` ends the stream (psql exiting)."""

    def __init__(self, handler: Handler) -> None:
        r, w = os.pipe()
        self.stdout = os.fdopen(r, "r", encoding="utf-8")
        self._out = os.fdopen(w, "w", encoding="utf-8", buffering=1)
        self.stderr = io.StringIO("")
        self.stdin = self
        self.handler = handler
        self.sent: list[str] = []
        self.killed = False
        self.hung = False
        self._buf: list[str] = []
        self._lock = threading.Lock()

    # stdin
    def write(self, text: str) -> int:
        for line in text.splitlines():
            if self.hung or self._out.closed:
                break
            if line.startswith("\\echo ") and not self._buf:
                self.emit(line[len("\\echo ") :])
                continue
            self._buf.append(line)
            if not line.endswith(";"):
                continue
            stmt = "\n".join(self._buf)[:-1]
            self._buf = []
            self.sent.append(stmt)
            out = self.handler(stmt, self)
            if out is None:
                self.hung = True
                break
            for o in out:
                self.emit(o)
        return len(text)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.die()

    def emit(self, line: str) -> None:
        with self._lock:
            if not self._out.closed:
                self._out.write(line + "\n")

    def die(self) -> None:
        with self._lock:
            if not self._out.closed:
                self._out.close()

    # the process
    def poll(self) -> int | None:
        return None

    def kill(self) -> None:
        self.killed = True
        self.die()

    def wait(self, timeout: float | None = None) -> int:
        return 0


def _psql(stmt: str, proc: _FakePsql) -> list[str] | None:
    """A healthy session: settings print nothing, SHOW prints on, a wrapped query []."""
    if stmt.startswith(("SET ", "BEGIN", "COMMIT", "ROLLBACK")):
        return []
    if stmt == "SHOW standard_conforming_strings":
        return ["on"]
    return ["[]"]


def _only(target: str, reply: list[str] | None) -> Handler:
    """The healthy session, but ``target`` replies ``reply``."""
    return lambda stmt, proc: reply if stmt == target else _psql(stmt, proc)


def _session(handler: Handler = _psql, **kw: Any) -> tuple[hl.PsqlSession, _FakePsql]:
    box: list[_FakePsql] = []

    def popen(argv, **_: Any) -> _FakePsql:
        box.append(_FakePsql(handler))
        return box[0]

    s = hl.PsqlSession(["psql"], popen=popen, nonce="n0nce", **kw)
    return s, box[0]


def _ledger(handler: Handler = _psql, **kw: Any) -> tuple[hl.GmkLedger, list[_FakePsql]]:
    procs: list[_FakePsql] = []

    def popen(argv, **_: Any) -> _FakePsql:
        procs.append(_FakePsql(handler))
        return procs[-1]

    return hl.GmkLedger(argv=["psql"], popen=popen, **kw), procs


LOCK = (hunt._LOCK, (hunt.domain_lock("weather"),))
READ = (hunt._LEDGER_ROWS, (HUNT_SUBJECT_KIND, "weather"))


def _insert_params(**over: Any) -> tuple[Any, ...]:
    row = dict.fromkeys(hl._INSERT_COLUMNS)
    row.update(subject_kind=HUNT_SUBJECT_KIND, source=hl.HUNT_SOURCE, outcome="ABANDONED",
               stage="season_open", idempotency_key="k", domain="weather")  # fmt: skip
    row.update(over)
    return tuple(row.values())


# ── the allowlist ──────────────────────────────────────────────────────────────


def test_the_allowlist_is_the_hunt_modules_own_constants() -> None:
    assert hl.ALLOWED[0] is hunt._LOCK
    assert hl.ALLOWED[1] is hunt._LEDGER_ROWS
    assert hl.ALLOWED[2] is verdicts._INSERT
    assert hl._INSERT_COLUMNS[0] == "subject_kind" and len(hl._INSERT_COLUMNS) == 24
    assert verdicts._INSERT.count("%s") == len(hl._INSERT_COLUMNS)


def test_the_three_statements_render() -> None:
    assert hl.render(*LOCK) == (
        "SELECT coalesce(json_agg(row_to_json(q)), '[]'::json) FROM"
        " (SELECT pg_advisory_xact_lock(hashtext('hunt:weather'))) q"
    )
    assert "subject_kind = 'hunt_spec' AND domain = 'weather'" in hl.render(*READ)
    ins = hl.render(verdicts._INSERT, _insert_params())
    assert ins.startswith("WITH q AS (INSERT INTO research_verdicts (") and "'hunt_spec'" in ins


@pytest.mark.parametrize("which", range(3))
def test_one_character_off_a_constant_is_refused(which: int) -> None:
    """Exact text: every single-character mutation (drawn across the whole constant) of
    each allowlisted statement refuses, as do whitespace edits."""
    const = hl.ALLOWED[which]
    params = [LOCK[1], READ[1], _insert_params()][which]
    rng = random.Random(which)
    positions = sorted({0, len(const) - 1, *rng.sample(range(len(const)), 40)})
    for i in positions:
        ch = "X" if const[i] != "X" else "Y"
        with pytest.raises(hl.LedgerRefused, match="not an allowlisted"):
            hl.render(const[:i] + ch + const[i + 1 :], params)
    edits = {const.strip(), const + " ", " " + const, const.replace("\n", " ")} - {const}
    for edit in edits:
        with pytest.raises(hl.LedgerRefused, match="not an allowlisted"):
            hl.render(edit, params)
    hl.render(const, params)  # the constant itself is sent


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE research_verdicts SET outcome = %s",
        "DELETE FROM research_verdicts WHERE subject_kind = %s",
        "SELECT * FROM research_verdicts WHERE subject_kind = %s",
        hunt._LOCK + "; DROP TABLE research_verdicts",
        "",
    ],
)
def test_any_other_statement_is_refused_before_anything_is_sent(sql: str) -> None:
    db, procs = _ledger()
    with pytest.raises(hl.LedgerRefused), db.transaction() as conn, conn.cursor() as cur:
        cur.execute(sql, ("hunt_spec",))
    assert not any(s.startswith(("UPDATE", "DELETE")) or "DROP" in s for s in procs[0].sent)
    assert procs[0].sent[-1] == "ROLLBACK"


@pytest.mark.parametrize(
    ("sql", "params"),
    [
        (hunt._LOCK, ("weather",)),
        (hunt._LOCK, ("other:weather",)),
        (hunt._LOCK, (7,)),
        (hunt._LEDGER_ROWS, ("model", "weather")),
        (verdicts._INSERT, _insert_params(subject_kind="model")),
        (verdicts._INSERT, _insert_params(source="sibyl.research.other")),
        (verdicts._INSERT, _insert_params()[:-1]),
    ],
    ids=[
        "lock-bare",
        "lock-other",
        "lock-int",
        "read-kind",
        "insert-kind",
        "insert-source",
        "insert-short",
    ],  # fmt: skip
)
def test_hunt_rows_only(sql: str, params: tuple[Any, ...]) -> None:
    with pytest.raises(hl.LedgerRefused):
        hl.render(sql, params)


# ── the literal renderer ───────────────────────────────────────────────────────

_ALPHABET = "ab'\"\\;:$%s{}[]-–ü日本\u200b\t \\echo E'' $$ --/*"


def _unquote(lit: str) -> str:
    assert lit[0] == lit[-1] == "'"
    inner = lit[1:-1]
    # every quote inside is doubled: no lone quote can end the literal early
    assert inner.replace("''", "").count("'") == 0
    return inner.replace("''", "'")


def test_a_fuzzed_string_round_trips_its_literal() -> None:
    rng = random.Random(2680)
    for _ in range(2000):
        s = "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, 40)))
        lit = hl.literal(s)
        assert _unquote(lit) == s
        assert "\n" not in lit and "\r" not in lit and "\x00" not in lit


def test_json_column_text_round_trips() -> None:
    detail = {"why": "it's a \\ back\"slash", "u": "日本 ü", "nl": "a\nb"}
    text = json.dumps(detail)  # json escapes the newline: no raw one reaches psql
    assert json.loads(_unquote(hl.literal(text))) == detail


@pytest.mark.parametrize("bad", ["a\nb", "a\rb", "a\x00b", "\n"])
def test_a_newline_cr_or_nul_is_refused_never_escaped(bad: str) -> None:
    with pytest.raises(hl.LedgerRefused, match="refused, never escaped"):
        hl.literal(bad)


@pytest.mark.parametrize("bad", [1.5, True, b"x", {"a": 1}, [1]])
def test_only_str_int_and_none_are_rendered(bad: Any) -> None:
    with pytest.raises(hl.LedgerRefused, match="only str, int and None"):
        hl.literal(bad)


def test_null_and_int_literals() -> None:
    assert (hl.literal(None), hl.literal(0), hl.literal(-12)) == ("NULL", "0", "-12")


# ── the session: settings, framing, deadline ───────────────────────────────────


def test_the_session_sets_its_bounds_and_asserts_standard_strings() -> None:
    s, proc = _session()
    assert proc.sent == [*hl.SESSION_SETTINGS, "SHOW standard_conforming_strings"]
    assert "SET standard_conforming_strings = on" in hl.SESSION_SETTINGS
    assert any("statement_timeout" in x for x in hl.SESSION_SETTINGS)
    assert any("lock_timeout" in x for x in hl.SESSION_SETTINGS)
    assert any("idle_in_transaction_session_timeout" in x for x in hl.SESSION_SETTINGS)
    s.close()


@pytest.mark.parametrize("show", [["off"], [], ["on", "on"]])
def test_standard_strings_not_on_ends_the_session(show: list[str]) -> None:
    def h(stmt: str, proc: _FakePsql) -> list[str] | None:
        return show if stmt.startswith("SHOW") else _psql(stmt, proc)

    with pytest.raises(hl.LedgerError, match="standard_conforming_strings"):
        _session(h)


def test_a_body_is_returned_between_its_sentinels() -> None:
    s, _ = _session(_only("Q", ['[{"a": 1, "b": "x"}]']))
    assert s.rows("Q") == [(1, "x")]


def test_stray_output_before_a_sentinel_fails_closed() -> None:
    s, proc = _session()
    proc.emit("WARNING: stray")  # printed before the next statement's begin sentinel
    with pytest.raises(hl.LedgerError, match="output before the statement's sentinel"):
        s.run("SELECT 2")
    assert proc.killed


def test_a_body_carrying_the_nonce_fails_closed() -> None:
    s, proc = _session(_only("X", ["__hunt_ledger_n0nce_9_end__"]))
    with pytest.raises(hl.LedgerError, match="out of order or repeated"):
        s.run("X")
    assert proc.killed


def test_a_duplicated_sentinel_fails_closed() -> None:
    s, proc = _session(lambda stmt, p: [f"__hunt_ledger_n0nce_{s._seq}_begin__"]
                       if stmt == "X" else _psql(stmt, p))  # fmt: skip
    with pytest.raises(hl.LedgerError, match="out of order or repeated"):
        s.run("X")


def test_a_truncated_stream_fails_closed() -> None:
    def h(stmt: str, proc: _FakePsql) -> list[str] | None:
        if stmt == "X":
            proc.die()  # psql exited (ON_ERROR_STOP): no end sentinel
        return _psql(stmt, proc)

    s, proc = _session(h)
    with pytest.raises(hl.LedgerError, match="stream ended"):
        s.run("X")
    assert proc.killed
    with pytest.raises(hl.LedgerError, match="closed"):
        s.run("SELECT 1")


@pytest.mark.parametrize("lines", [[], ["[]", "[]"], ["not json"], ['{"a": 1}'], ["[1]"]])
def test_a_reply_that_is_not_one_json_row_list_fails_closed(lines: list[str]) -> None:
    s, proc = _session(_only("Q", lines))
    with pytest.raises(hl.LedgerError):
        s.rows("Q")
    assert proc.killed


def test_a_hung_read_kills_the_session_at_the_deadline() -> None:
    s, proc = _session(lambda stmt, p: None if stmt == "HANG" else _psql(stmt, p),
                       deadline_s=0.3)  # fmt: skip
    with pytest.raises(hl.LedgerError, match="no reply within 0.3s"):
        s.run("HANG")
    assert proc.killed


def test_the_argv_is_the_look_readers_transport() -> None:
    """The look reader's runner (build_packets.psql_runner behind ssh_runner) and this
    session run the same command: BatchMode ssh, docker exec into sibyl-db-1, psql."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[3] / "scripts" / "hunt" / "build_packets.py"
    import sys

    name = "hunt_build_packets"  # the name look_reader loads it under
    bp = sys.modules.get(name)
    if bp is None:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec is not None and spec.loader is not None
        bp = importlib.util.module_from_spec(spec)
        sys.modules[name] = bp
        spec.loader.exec_module(bp)
    seen: list[list[str]] = []

    def run(argv, **_: Any):
        seen.append(argv)
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    bp.psql_runner(["ssh", "-o", "BatchMode=yes", "gmk"], run=run)(
        name="x", sql="SELECT 1", variables={}, timeout_s=1
    )
    assert hl.psql_argv("gmk") == seen[0]


# ── the transaction ────────────────────────────────────────────────────────────


def test_a_transaction_commits_its_statements_in_order() -> None:
    db, procs = _ledger()
    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute(*LOCK)
        cur.execute(*READ)
        assert cur.fetchall() == [] and cur.fetchone() is None
    sent = procs[0].sent[len(hl.SESSION_SETTINGS) + 1 :]
    assert sent[0] == "BEGIN" and sent[-1] == "COMMIT" and len(sent) == 4
    db.close()


def test_an_insert_returns_its_verdict_id() -> None:
    db, _ = _ledger(lambda stmt, p: ['[{"verdict_id": 41}]'] if "INSERT" in stmt
                    else _psql(stmt, p))  # fmt: skip
    with db.transaction() as conn, conn.cursor() as cur:
        assert verdicts.insert_verdict_on(
            cur, subject_kind=HUNT_SUBJECT_KIND, subject_id="s", domain="weather",
            definition={"a": 1}, outcome="ABANDONED", stage="season_open",
            reason_code="season_open", idempotency_key="k", source=hl.HUNT_SOURCE,
            written_by="dro", write_trigger="operator", reason_detail={"season": "s"},
        ) == 41  # fmt: skip


def test_an_error_inside_rolls_back_and_raises() -> None:
    db, procs = _ledger()
    with pytest.raises(ValueError), db.transaction() as conn, conn.cursor() as cur:
        cur.execute(*LOCK)
        raise ValueError("boom")
    assert procs[0].sent[-1] == "ROLLBACK" and "COMMIT" not in procs[0].sent


def test_a_hung_read_inside_a_transaction_commits_nothing() -> None:
    """The deadline kills ssh: the server drops the session, rolls the transaction back
    and releases the advisory lock. No COMMIT is ever sent."""
    db, procs = _ledger(lambda stmt, p: None if "research_verdicts" in stmt else _psql(stmt, p),
                        deadline_s=0.3)  # fmt: skip
    with pytest.raises(hl.LedgerError, match="no reply"), db.transaction() as conn, \
            conn.cursor() as cur:  # fmt: skip
        cur.execute(*LOCK)
        cur.execute(*READ)
    assert procs[0].killed and "COMMIT" not in procs[0].sent
    # the next transaction is a NEW session (the killed one is never reused)
    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute(*LOCK)
    assert len(procs) == 2 and procs[1].sent[-1] == "COMMIT"


def test_a_lost_commit_ack_is_its_own_error() -> None:
    def h(stmt: str, proc: _FakePsql) -> list[str] | None:
        if stmt == "COMMIT":
            proc.die()  # committed (or not): the ack never arrives
        return _psql(stmt, proc)

    db, _ = _ledger(h)
    with pytest.raises(hl.CommitUnacknowledged), db.transaction() as conn, \
            conn.cursor() as cur:  # fmt: skip
        cur.execute(*LOCK)


def test_a_rehearsal_rolls_every_transaction_back() -> None:
    db, procs = _ledger(commit=False)
    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute(*LOCK)
    assert procs[0].sent[-1] == "ROLLBACK" and "COMMIT" not in procs[0].sent


def test_no_nested_transaction() -> None:
    db, procs = _ledger()
    with pytest.raises(hl.LedgerError, match="already open"), db.transaction(), \
            db.transaction():  # fmt: skip
        pass
    assert "COMMIT" not in procs[0].sent
