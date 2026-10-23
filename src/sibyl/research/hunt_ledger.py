"""The hunt's ledger of record on gmk: ``research_verdicts`` hunt rows over ssh (tau
2026-10-23, PR B1; dro: the ledger of record is gmk's prod DB, ``sibyl-db-1``).

:class:`GmkLedger` is a ``db`` for :mod:`sibyl.research.hunt` (``transaction()`` ->
``cursor()`` -> ``execute`` / ``fetchone`` / ``fetchall``) backed by ONE persistent
``ssh <host> docker exec -i sibyl-db-1 psql`` session: the transport the look reader reads
gmk through (``build_packets.psql_runner``: BatchMode ssh, ``docker exec`` into the
container, ``ON_ERROR_STOP``), so no database credential ever leaves gmk. A session, not a
one-shot script, because a freeze is a multi-statement transaction under the domain's
advisory lock with Python between the statements.

Append-only, hunt rows only. A statement is sent only when its text IS one of
:data:`ALLOWED` (imported from the hunt modules, compared exactly, never restated): the
domain lock, the hunt ledger read and the strict verdict INSERT. The lock's key must be a
:func:`hunt.domain_lock`, the read's ``subject_kind`` and the INSERT's must be
:data:`HUNT_SUBJECT_KIND`, and the INSERT's ``source`` the hunt's own. Anything else (an
UPDATE, a DELETE, any other text) is :class:`LedgerRefused` before a byte is written.

Parameters are rendered here as SQL literals (``str`` / ``int`` / ``None`` only; a string
with a newline, a carriage return or a NUL refuses), under ``standard_conforming_strings``
set on and then read back (``SHOW``) at session start: a quote is doubled, a backslash is
an ordinary character.

Framing: every statement's output is bracketed by ``\\echo`` sentinels carrying a random
per-session nonce and the statement's sequence number. The reader fails closed
(:class:`LedgerError`) on output before the opening sentinel, a sentinel out of order or
repeated, the nonce inside a body, a truncated stream (psql exits on any error under
``ON_ERROR_STOP``) or a read past the client deadline. Every failure kills the session:
the dropped connection rolls the open transaction back and releases its advisory lock.
The server side bounds a stalled client too (``statement_timeout``, ``lock_timeout``,
``idle_in_transaction_session_timeout``).

A COMMIT whose acknowledgement is lost is the one ambiguous outcome: the row may have
committed. It raises :class:`CommitUnacknowledged`; a re-run is safe, because every hunt
write is keyed (the slot's idempotency key) and a committed charge is found again
(``hunt.AlreadyCharged`` / ``hunt.receipt_for``), never charged twice.
"""

from __future__ import annotations

import contextlib
import json
import queue
import re
import secrets
import shlex
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from typing import IO, Any, Protocol

from sibyl.research import hunt, verdicts
from sibyl.research.verdicts import HUNT_SUBJECT_KIND

#: The ONLY statement texts this ledger sends (exact match): the domain's advisory lock,
#: the hunt ledger read and the strict verdict INSERT.
ALLOWED: tuple[str, ...] = (hunt._LOCK, hunt._LEDGER_ROWS, verdicts._INSERT)

#: The strict INSERT's columns, in its parameter order (parsed from the constant itself).
_INSERT_COLUMNS: tuple[str, ...] = tuple(
    c.strip()
    for c in re.search(r"INSERT INTO research_verdicts \(([^)]*)\)", verdicts._INSERT)
    .group(1)  # type: ignore[union-attr]
    .split(",")
)
#: The hunt writer's ``source`` (hunt._insert stamps every row with it).
HUNT_SOURCE = "sibyl.research.hunt"

#: Session settings, sent before anything else. ``standard_conforming_strings`` is then
#: read back: the literal renderer depends on it.
SESSION_SETTINGS: tuple[str, ...] = (
    "SET standard_conforming_strings = on",
    "SET client_encoding = 'UTF8'",
    "SET statement_timeout = '120s'",
    "SET lock_timeout = '60s'",
    "SET idle_in_transaction_session_timeout = '180s'",
)
#: The client's read deadline per statement (s): past it the session is killed.
READ_DEADLINE_S = 150.0


class LedgerRefused(Exception):
    """A statement or parameter this ledger will not send (nothing was written)."""


class LedgerError(RuntimeError):
    """The session failed (transport, protocol, psql error, deadline): it is killed, and
    an open transaction rolls back."""


class CommitUnacknowledged(LedgerError):
    """COMMIT was sent and its acknowledgement never arrived: the transaction MAY have
    committed. Re-run: the idempotency key finds a committed row, never writes a second."""


# ── rendering ──────────────────────────────────────────────────────────────────


def literal(value: Any) -> str:
    """``value`` as an SQL literal under ``standard_conforming_strings = on``."""
    if value is None:
        return "NULL"
    if type(value) is int:
        return str(value)
    if type(value) is str:
        bad = sorted({repr(c) for c in value if c in "\n\r\x00"})
        if bad:
            raise LedgerRefused(f"a parameter carries {', '.join(bad)}: refused, never escaped")
        return "'" + value.replace("'", "''") + "'"
    raise LedgerRefused(f"a {type(value).__name__} parameter: only str, int and None are sent")


def _check(sql: str, params: Sequence[Any]) -> None:
    """The allowlist: the statement text and its hunt-only parameters."""
    if sql not in ALLOWED:
        raise LedgerRefused("not an allowlisted hunt statement: " + " ".join(sql.split())[:120])
    if sql == hunt._LOCK:
        (key,) = params
        if not (isinstance(key, str) and key.startswith(hunt.domain_lock(""))):
            raise LedgerRefused(f"the advisory lock {key!r} is not a hunt domain lock")
    elif sql == hunt._LEDGER_ROWS:
        if len(params) != 2 or params[0] != HUNT_SUBJECT_KIND:
            raise LedgerRefused(f"the ledger read is for {HUNT_SUBJECT_KIND!r} rows only")
    else:
        if len(params) != len(_INSERT_COLUMNS):
            raise LedgerRefused(f"the INSERT takes {len(_INSERT_COLUMNS)} parameters")
        row = dict(zip(_INSERT_COLUMNS, params, strict=True))
        if row["subject_kind"] != HUNT_SUBJECT_KIND or row["source"] != HUNT_SOURCE:
            raise LedgerRefused(
                f"only {HUNT_SUBJECT_KIND!r} rows from {HUNT_SOURCE!r} are appended"
                f" (got {row['subject_kind']!r} from {row['source']!r})"
            )


def render(sql: str, params: Sequence[Any]) -> str:
    """The allowlisted statement with its parameters as literals, wrapped so psql prints
    its rows as ONE line of JSON (``[{column: value}, ...]``, columns in order)."""
    _check(sql, params)
    parts = sql.split("%s")
    if len(parts) - 1 != len(params):
        raise LedgerRefused(f"{len(parts) - 1} placeholders, {len(params)} parameters")
    text = parts[0] + "".join(literal(p) + rest for p, rest in zip(params, parts[1:], strict=True))
    text = text.strip()
    agg = "SELECT coalesce(json_agg(row_to_json(q)), '[]'::json) FROM"
    if sql == verdicts._INSERT:
        return f"WITH q AS ({text}) {agg} q"
    return f"{agg} ({text}) q"


# ── the psql session ───────────────────────────────────────────────────────────


class _Process(Protocol):
    stdin: IO[str] | None
    stdout: IO[str] | None
    stderr: IO[str] | None

    def poll(self) -> int | None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


def psql_argv(host: str | None, *, container: str = "sibyl-db-1", database: str = "sibyl",
              user: str = "sibyl") -> list[str]:  # fmt: skip
    """``build_packets.psql_runner``'s command, as a session: ``ssh -o BatchMode=yes <host>
    docker exec -i <container> psql ... -v ON_ERROR_STOP=1`` (no ssh with ``host`` None)."""
    argv = ["docker", "exec", "-i", container, "psql", "-U", user, "-d", database,
            "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"]  # fmt: skip
    return ["ssh", "-o", "BatchMode=yes", host, shlex.join(argv)] if host else argv


class PsqlSession:
    """One psql process, one statement at a time, each framed by nonce sentinels."""

    def __init__(
        self, argv: Sequence[str], *, popen: Callable[..., _Process] = subprocess.Popen,
        deadline_s: float = READ_DEADLINE_S, nonce: str | None = None,
    ) -> None:  # fmt: skip
        self.nonce = nonce or secrets.token_hex(16)
        self.deadline_s = deadline_s
        self._seq = 0
        self._dead = False
        self._err: list[str] = []
        self._proc = popen(
            list(argv), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", bufsize=1,
        )  # fmt: skip
        self._lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._pump, args=(self._proc.stdout, self._lines),
                         daemon=True).start()  # fmt: skip
        threading.Thread(target=self._drain, args=(self._proc.stderr,), daemon=True).start()
        for setting in SESSION_SETTINGS:
            self.run(setting)
        if self.run("SHOW standard_conforming_strings") != ["on"]:
            self.kill()
            raise LedgerError("standard_conforming_strings is not on: nothing is rendered")

    @staticmethod
    def _pump(stream: IO[str] | None, out: queue.Queue[str | None]) -> None:
        try:
            for line in stream or ():
                out.put(line.rstrip("\n"))
        finally:
            out.put(None)  # EOF

    def _drain(self, stream: IO[str] | None) -> None:
        for line in stream or ():
            self._err = [*self._err[-40:], line.rstrip("\n")]

    def _marker(self, edge: str) -> str:
        return f"__hunt_ledger_{self.nonce}_{self._seq}_{edge}__"

    def kill(self) -> None:
        """End the session: the server rolls an open transaction back."""
        self._dead = True
        with contextlib.suppress(Exception):
            self._proc.kill()
        with contextlib.suppress(Exception):
            self._proc.wait(timeout=5)

    def _fail(self, why: str, cls: type[LedgerError] = LedgerError) -> LedgerError:
        self.kill()
        tail = " | ".join(self._err[-5:])
        return cls(f"{why}{f' (psql stderr: {tail})' if tail else ''}")

    def run(self, statement: str, *, on_lost: type[LedgerError] = LedgerError) -> list[str]:
        """Send one statement; return its output lines (between its sentinels)."""
        if self._dead:
            raise LedgerError("the session is closed")
        self._seq += 1
        begin, end = self._marker("begin"), self._marker("end")
        try:
            assert self._proc.stdin is not None
            self._proc.stdin.write(f"\\echo {begin}\n{statement};\n\\echo {end}\n")
            self._proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise self._fail(f"write failed ({exc})", on_lost) from None
        stop = time.monotonic() + self.deadline_s
        body: list[str] | None = None
        while True:
            left = stop - time.monotonic()
            try:
                if left <= 0:
                    raise queue.Empty
                line = self._lines.get(timeout=left)
            except queue.Empty:
                raise self._fail(f"no reply within {self.deadline_s:g}s", on_lost) from None
            if line is None:
                raise self._fail("the stream ended before the statement's end sentinel", on_lost)
            if body is None:
                if line != begin:
                    raise self._fail(f"output before the statement's sentinel: {line[:80]!r}",
                                     on_lost)  # fmt: skip
                body = []
            elif line == end:
                return body
            elif self.nonce in line:
                raise self._fail("a sentinel out of order or repeated", on_lost)
            else:
                body.append(line)

    def rows(self, statement: str) -> list[tuple[Any, ...]]:
        """A wrapped statement's rows: its one JSON line, as tuples in column order."""
        out = self.run(statement)
        if len(out) != 1:
            raise self._fail(f"expected one JSON line, got {len(out)}")
        try:
            data = json.loads(out[0])
        except ValueError:
            raise self._fail("the reply is not JSON") from None
        if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
            raise self._fail("the reply is not a list of rows")
        return [tuple(r.values()) for r in data]

    def close(self) -> None:
        if not self._dead:
            with contextlib.suppress(Exception):
                assert self._proc.stdin is not None
                self._proc.stdin.close()
            with contextlib.suppress(Exception):
                self._proc.wait(timeout=10)
            self.kill()


# ── the hunt's db ──────────────────────────────────────────────────────────────


class _Cursor:
    def __init__(self, session: PsqlSession) -> None:
        self._session = session
        self._rows: list[tuple[Any, ...]] = []

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        self._rows = self._session.rows(render(sql, tuple(params)))

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _Conn:
    def __init__(self, session: PsqlSession) -> None:
        self._session = session

    @contextlib.contextmanager
    def cursor(self) -> Iterator[_Cursor]:
        yield _Cursor(self._session)


class GmkLedger:
    """The hunt's ``db`` on gmk (see the module docstring). ``commit=False`` ends every
    transaction with ROLLBACK (a rehearsal: nothing is ever written)."""

    def __init__(
        self, host: str | None = "gmk", *, argv: Sequence[str] | None = None,
        popen: Callable[..., _Process] = subprocess.Popen,
        deadline_s: float = READ_DEADLINE_S, commit: bool = True,
    ) -> None:  # fmt: skip
        self._argv = list(argv) if argv is not None else psql_argv(host)
        self._popen = popen
        self._deadline_s = deadline_s
        self._commit = commit
        self._session: PsqlSession | None = None
        self._open = False

    def _live(self) -> PsqlSession:
        if self._session is None or self._session._dead:
            self._session = PsqlSession(self._argv, popen=self._popen, deadline_s=self._deadline_s)
        return self._session

    @contextlib.contextmanager
    def transaction(self) -> Iterator[_Conn]:
        if self._open:
            raise LedgerError("a transaction is already open on this ledger")
        session = self._live()
        session.run("BEGIN")
        self._open = True
        try:
            yield _Conn(session)
        except BaseException:
            self._open = False
            try:
                session.run("ROLLBACK")
            except LedgerError:
                pass  # the session is killed: the server rolled it back
            raise
        self._open = False
        if not self._commit:
            session.run("ROLLBACK")
            return
        session.run("COMMIT", on_lost=CommitUnacknowledged)

    def close(self) -> None:
        if self._session is not None:
            self._session.close()
