"""Seal a unit test off every database (#2373 round 3). Not a test module.

``seal_database(monkeypatch)`` makes three things raise before a socket opens:

* ``psycopg2.connect``: a new connection (``PgEventBus``, a fresh pool);
* ``SibylDatabase._fresh_connection``: a borrow from a pool some earlier test in this
  worker already opened, which never calls ``psycopg2.connect`` again;
* ``psycopg2._connect``: the libpq entry the ORIGINAL ``psycopg2.connect`` calls. A caller
  that bound ``connect`` before the seal (``from psycopg2 import connect``) goes around the
  first patch and lands here. It is a COUNTER: a sealed test must never reach it, and the
  fixtures that use this assert ``reached_libpq == 0`` at teardown.

Every production path that reaches these is fail-soft, so a sealed test runs as it does in
CI without PG.
"""

from __future__ import annotations

from typing import Any


class SealedDatabase:
    def __init__(self) -> None:
        self.refused = 0
        self.reached_libpq = 0


def seal_database(monkeypatch: Any) -> SealedDatabase:
    import psycopg2

    import sibyl.db as sibyl_db

    seal = SealedDatabase()

    def refuse(*args: Any, **kwargs: Any) -> Any:
        seal.refused += 1
        raise psycopg2.OperationalError("no database in this test (sealed)")

    def libpq(*args: Any, **kwargs: Any) -> Any:
        seal.reached_libpq += 1
        raise psycopg2.OperationalError("a connection got past the seal to libpq")

    monkeypatch.setattr(psycopg2, "connect", refuse)
    monkeypatch.setattr(psycopg2, "_connect", libpq)
    monkeypatch.setattr(sibyl_db.SibylDatabase, "_fresh_connection", refuse)
    return seal
