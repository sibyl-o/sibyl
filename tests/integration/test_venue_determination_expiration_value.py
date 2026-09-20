"""Migration 070's column, against a real PostgreSQL — the parts a fake cannot prove.

The unit tests in ``tests/unit/reality/`` hold the Python half: the decode path copies
``expiration_value`` verbatim, the store binds it to its own placeholder. Neither can
fail if the COLUMN is missing, the wrong type, or if 070 quietly disarmed 069's
append-only trigger, because a `_FakeDb` records the SQL it was handed and never
executes it. Those three are what this file is for, and each one is a way the scalar
could look captured while being unusable or unsafe.

SAFETY. This suite INSERTs into ``venue_determination``, which is append-only by
trigger (ADR-031 §1.0) — the rows it writes can never be deleted, by this suite or by
anyone. They carry ``venue='kalshi'`` and invented verdicts, in the one table the
agreement check treats as the venue's own record. So the target must be disposable,
and three conditions are re-proven immediately before EVERY run, against a connection
rebuilt from the CURRENT environment (vetting the fixture's frozen object is the one
check guaranteed to tell you nothing about where the next write lands):

    local host                  gmk is remote.
    a `*_test` name             a dev box also carries a dev database.
    no live crypto ledger       DATA, not a name: the production ledger is full of
                                non-backtest crypto rows and a disposable one has
                                none. (The local dev `*_test` database was measured
                                at 0 on 2026-09-20; the production count was not
                                measured from this worktree.)

The third is there because the first two are both defeatable. "localhost" is a CLIENT
endpoint — `ssh -L 5432:localhost:5432 gmk` looks local — and `_test` is a naming
convention, not a lifecycle guarantee. What the data check buys is that a tunnel to the
real ledger is refused. It is NOT a locality proof and it is NOT a licence: a database
that passes all three still ends up with permanent fabricated determinations in it.
Point this suite only at a database you can throw away.

Every row this suite writes uses a unique `KXTEST<hex>` requested_ticker, so it is
findable afterwards even though it cannot be removed.

In CI the same conditions FAIL rather than skip — including "no database available",
which is the likeliest way to lose this coverage while leaving the job green.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from sibyl.reality.determination_store import DeterminationStore
from sibyl.reality.kalshi_determination import VenueDetermination

pytestmark = pytest.mark.integration

SEED_PREFIX = "KXTEST"
COLUMN = "venue_expiration_value"
# Live capture, 2026-09-20: every one of KXBTC-26AUG2909's 188 finalized brackets
# reported this string, and the one bracket containing it settled YES.
VENUE_SCALAR = "77583.15"


def _in_ci() -> bool:
    """Both spellings. Widening this cannot admit a database — `_refuse` is only ever
    reached once the guard has already decided to refuse; this picks loud or quiet."""
    return any(os.environ.get(k, "").lower() == "true" for k in ("GITHUB_ACTIONS", "CI"))


def _refuse(reason: str) -> None:
    """Skip locally, FAIL in CI — a misconfigured CI must not silently lose the coverage."""
    if _in_ci():
        pytest.fail(f"CI must run this suite against a disposable database: {reason}")
    pytest.skip(reason)


def _vet(database: Any) -> None:
    """Prove the target is disposable, or refuse. Re-run before every write."""
    config = database.config
    host = str(getattr(config, "host", "")).lower()
    name = str(getattr(config, "dbname", ""))
    where = f"{host}:{getattr(config, 'port', '?')}/{name}"
    if host not in {"localhost", "127.0.0.1", "::1"} or not name.endswith("_test"):
        _refuse(f"refusing to write to {where} — needs a LOCAL *_test database")
    if database.fetch_one("SELECT to_regclass('public.venue_determination')")[0] is None:
        _refuse(f"{name} is not migrated: venue_determination is missing (needs 069)")
    # DATA, not a name. A production ledger has crypto in it; a disposable one does not.
    live_crypto = database.fetch_one(
        "SELECT count(*) FROM alpha_event_ledger "
        "WHERE domain = 'crypto' AND NOT COALESCE(is_backtest, FALSE)"
    )[0]
    if live_crypto:
        _refuse(
            f"refusing to write to {where} — it holds {live_crypto} live crypto ledger "
            "row(s), so it is not a database anyone should be seeding fabricated "
            "venue determinations into"
        )


def _fresh_db() -> Any:
    from sibyl.db import SibylDatabase

    return SibylDatabase.from_env()


@pytest.fixture
def db() -> Any:
    """A disposable local database at revision >= 070, or the suite refuses."""
    try:
        database = _fresh_db()
        database.fetch_one("SELECT 1")
    except Exception as exc:  # noqa: BLE001 — any failure means "no database here"
        _refuse(f"no database available: {type(exc).__name__}: {exc}")

    _vet(database)
    present = database.fetch_one(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'venue_determination' AND column_name = %s",
        (COLUMN,),
    )[0]
    if not present:
        _refuse(f"{COLUMN} is missing — run `sibyl db migrate` to apply 070")
    return database


def _det(ticker: str, **over: Any) -> VenueDetermination:
    base: dict[str, Any] = dict(
        requested_ticker=ticker,
        venue_ticker=ticker,
        venue_result="no",
        venue_status="finalized",
        venue_expiration_value=VENUE_SCALAR,
        fetched_at=datetime.now(UTC),
        source_url=f"https://api.elections.kalshi.com/trade-api/v2/markets/{ticker}",
    )
    base.update(over)
    return VenueDetermination(**base)


def _ticker() -> str:
    return f"{SEED_PREFIX}{uuid.uuid4().hex[:10].upper()}"


class TestTheColumnExistsAndAcceptsTheVenuesBytes:
    def test_the_scalar_round_trips_through_the_real_driver_unchanged(self, db: Any) -> None:
        _vet(_fresh_db())
        ticker = _ticker()
        assert DeterminationStore(db).record(_det(ticker), domain="crypto") is True
        row = db.fetch_one(
            f"SELECT venue_result, {COLUMN} FROM venue_determination WHERE requested_ticker = %s",
            (ticker,),
        )
        # The STRING, not a number. A NUMERIC column would have returned Decimal
        # ('77583.15') and a float column 77583.15 — both of them values we computed.
        assert row[1] == VENUE_SCALAR
        assert isinstance(row[1], str)
        assert row[0] == "no"

    def test_trailing_zeros_survive_the_database(self, db: Any) -> None:
        # "75.00" is what the venue sent for KXHIGHCHI-26SEP16-T78.
        #
        # NOT a NUMERIC-vs-TEXT test: PostgreSQL NUMERIC preserves input scale —
        # measured, `'75.00'::numeric::text` is `75.00`. It is FLOAT that drops the
        # digit (`'75.00'::float8::text` is `75`). An earlier version of this comment
        # blamed NUMERIC and was simply wrong about Postgres. What actually rules
        # NUMERIC out is the `isinstance(row[1], str)` assertion in the round-trip
        # test above: NUMERIC returns Decimal, which is a value we computed.
        _vet(_fresh_db())
        ticker = _ticker()
        DeterminationStore(db).record(
            _det(ticker, venue_expiration_value="75.00"), domain="weather"
        )
        value = db.fetch_one(
            f"SELECT {COLUMN} FROM venue_determination WHERE requested_ticker = %s", (ticker,)
        )[0]
        assert value == "75.00"

    def test_the_column_is_nullable_so_a_failed_fetch_still_records(self, db: Any) -> None:
        # A capture that could not reach the venue has no scalar and must still be a
        # row: ADR-031's predicted death is failures becoming absent rows.
        _vet(_fresh_db())
        ticker = _ticker()
        det = _det(
            ticker,
            venue_ticker=None,
            venue_result=None,
            venue_status=None,
            venue_expiration_value=None,
            fetch_error="HTTP 404",
            http_status=404,
        )
        assert DeterminationStore(db).record(det, domain="crypto") is True
        row = db.fetch_one(
            f"SELECT {COLUMN}, fetch_error FROM venue_determination WHERE requested_ticker = %s",
            (ticker,),
        )
        assert row[0] is None
        assert row[1] == "HTTP 404"

    def test_an_empty_scalar_is_stored_as_empty_not_null(self, db: Any) -> None:
        # An unsettled market sends "". 069 makes the NULL/'' distinction load-bearing
        # for `venue_result`; it has to hold here too, or "the venue published nothing"
        # and "we never asked" collapse into one value.
        _vet(_fresh_db())
        ticker = _ticker()
        DeterminationStore(db).record(
            _det(ticker, venue_result="", venue_status="active", venue_expiration_value=""),
            domain="crypto",
        )
        value = db.fetch_one(
            f"SELECT {COLUMN} FROM venue_determination WHERE requested_ticker = %s", (ticker,)
        )[0]
        assert value == ""
        assert value is not None


class TestSeventyDidNotDisarmSixtyNine:
    """070 is additive. These prove it, rather than asserting it in a docstring."""

    def test_updating_the_new_column_is_refused_by_the_append_only_trigger(self, db: Any) -> None:
        _vet(_fresh_db())
        ticker = _ticker()
        DeterminationStore(db).record(_det(ticker), domain="crypto")
        with pytest.raises(Exception) as excinfo:
            db.execute(
                f"UPDATE venue_determination SET {COLUMN} = %s WHERE requested_ticker = %s",
                ("0.00", ticker),
            )
        assert "append-only" in str(excinfo.value)
        still = db.fetch_one(
            f"SELECT {COLUMN} FROM venue_determination WHERE requested_ticker = %s", (ticker,)
        )[0]
        assert still == VENUE_SCALAR

    def test_deleting_a_determination_is_still_refused(self, db: Any) -> None:
        _vet(_fresh_db())
        ticker = _ticker()
        DeterminationStore(db).record(_det(ticker), domain="crypto")
        with pytest.raises(Exception) as excinfo:
            db.execute("DELETE FROM venue_determination WHERE requested_ticker = %s", (ticker,))
        assert "append-only" in str(excinfo.value)

    def test_two_captures_disagreeing_about_the_scalar_both_persist(self, db: Any) -> None:
        # The interesting case: a venue restatement, or a capture path that is not
        # stable. An upsert would keep one number and destroy the evidence that there
        # were ever two.
        _vet(_fresh_db())
        ticker = _ticker()
        store = DeterminationStore(db)
        store.record(_det(ticker, venue_expiration_value="77583.15"), domain="crypto")
        store.record(_det(ticker, venue_expiration_value="77999.99"), domain="crypto")
        values = [
            r[0]
            for r in db.fetch_all(
                f"SELECT {COLUMN} FROM venue_determination WHERE requested_ticker = %s", (ticker,)
            )
        ]
        assert sorted(values) == ["77583.15", "77999.99"]
