"""The ledger write path must refuse the ambient DB pool while pytest runs.

Regression cover for a fabricated row that reached the PRODUCTION
``paper_ledger_events`` table: ``domain=equities, contract_id=GOOG,
realized_pnl_cents=500``, idempotency key ending ``|close-goog``. Those values
are a test mock's — ``AsyncMock(return_value={"id": "close-goog"})`` over a
position carrying ``unrealized_pl: "5"``, which the producer turns into
``int(round(5.0 * 100)) == 500``. No production path can produce that triple.

It got there because ``append_event`` falls back to the ambient ``get_db()``
when no ``db=`` is passed, and on the production host that resolves to
production. The whole path is fail-soft, so the misdirected write left no error
and surfaced weeks later as an unexplained $5.00 reconciliation drift.
"""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime

import pytest

from sibyl.learning.paper_ledger import (
    AmbientDbWriteUnderTest,
    AppendOutcome,
    LedgerEvent,
    append_event,
    idempotency_key,
)


def _event() -> LedgerEvent:
    at = datetime(2026, 7, 24, 12, 25, 48, tzinfo=UTC)
    return LedgerEvent(
        domain="equities",
        account="paper",
        event_type="adjustment",
        contract_id="GOOG",
        side=None,
        quantity=None,
        price_cents=None,
        fee_cents=None,
        multiplier=None,
        realized_pnl_cents=500,
        occurred_at=at,
        trace_id=None,
        idempotency_key=idempotency_key("adjustment", "GOOG", at, "close-goog"),
    )


def test_omitting_db_under_pytest_raises():
    """The exact shape of the incident: a producer calls append_event with no db=."""
    assert os.environ.get("PYTEST_CURRENT_TEST"), "guard is keyed on pytest being active"
    with pytest.raises(AmbientDbWriteUnderTest):
        append_event(_event())


def test_guard_is_not_swallowed_by_a_caller_except_exception():
    """The property the whole fix rests on.

    Every one of the six ``append_event`` call sites wraps it in a bare
    ``except Exception`` ("shadow path must never break trading"), and
    ``append_event`` has one of its own. A guard raising an ``Exception``
    subclass would be caught by that chain and silently do nothing — looking
    correct while protecting nothing. ``AmbientDbWriteUnderTest`` derives from
    ``BaseException`` precisely so it passes through.
    """
    # Behavioural assertion FIRST, so a regression fails on the harm ("a caller
    # ate the guard") rather than on the taxonomy. Verified by mutation: flipping
    # the base class to Exception turns `swallowed` True and fails here.
    swallowed = False
    try:
        try:
            append_event(_event())  # no db= — must raise
        except Exception:  # noqa: BLE001 — reproduces every real call site
            swallowed = True
    except AmbientDbWriteUnderTest:
        pass
    assert not swallowed, "an `except Exception` caller must NOT be able to eat the guard"

    assert not issubclass(AmbientDbWriteUnderTest, Exception)


def test_explicit_db_is_allowed():
    """Injecting a db is the supported path and must not trip the guard."""

    class _Cur:
        rowcount = 1

        def execute(self, *a, **k):
            return None

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Conn:
        def cursor(self):
            return _Cur()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _Db:
        def transaction(self):
            return _Conn()

    assert append_event(_event(), db=_Db()) is AppendOutcome.INSERTED


def test_fail_soft_still_swallows_db_errors_with_explicit_db():
    """The pre-existing contract: a DB error returns False, never raises."""

    class _Boom:
        def transaction(self):
            raise RuntimeError("PG down")

    assert append_event(_event(), db=_Boom()) is AppendOutcome.ERROR


def test_guard_is_inert_on_the_ambient_path_without_pytest(monkeypatch):
    """The gate condition itself, exercised on the path the guard intercepts.

    The earlier version of this test passed an explicit ``db=``, so it never
    reached the ambient branch and could not have caught an inverted or
    always-on gate. Here ``db=`` is omitted — exactly the incident shape — with
    pytest's markers removed, and the call must fall through to the normal
    fail-soft return rather than raising.
    """
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delitem(sys.modules, "pytest", raising=False)

    import sibyl.db as db_mod

    def _boom_get_db():
        raise RuntimeError("PG down")

    monkeypatch.setattr(db_mod, "get_db", _boom_get_db, raising=False)

    assert append_event(_event()) is AppendOutcome.ERROR


def test_env_var_alone_does_not_arm_the_guard(monkeypatch):
    """A stray PYTEST_CURRENT_TEST must not raise inside the trading loop.

    ``AmbientDbWriteUnderTest`` is a BaseException, so if the env var alone
    armed it, an exported leftover in a production shell would crash the live
    shadow path — the one thing it is required never to do. Requiring pytest to
    be imported in-process makes the leak inert.
    """
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "stale::leftover")
    monkeypatch.delitem(sys.modules, "pytest", raising=False)

    import sibyl.db as db_mod

    def _boom_get_db():
        raise RuntimeError("PG down")

    monkeypatch.setattr(db_mod, "get_db", _boom_get_db, raising=False)

    assert append_event(_event()) is AppendOutcome.ERROR


@pytest.mark.integration
def test_shadow_flag_is_neutralized_for_integration_tests_too():
    """The hole that let the row through.

    Both autouse fixtures used to early-return for ``@pytest.mark.integration``.
    That is right for credentials but backwards for this flag: integration tests
    are the ones that reach a real database, so they were the only tests able to
    write to production and the only ones unprotected from the flag authorizing
    it.
    """
    assert os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") is None
