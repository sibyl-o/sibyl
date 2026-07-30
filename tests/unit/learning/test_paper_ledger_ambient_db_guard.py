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
from datetime import UTC, datetime

import pytest

from sibyl.learning.paper_ledger import (
    AmbientDbWriteUnderTest,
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

    assert append_event(_event(), db=_Db()) is True


def test_production_path_is_untouched(monkeypatch):
    """With pytest not advertising itself, the guard is inert.

    This is what keeps the fix from weakening fail-soft on the trading path:
    the guard is a no-op in production, and a DB failure there still returns
    False rather than raising.
    """
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    class _Boom:
        def transaction(self):
            raise RuntimeError("PG down")

    assert append_event(_event(), db=_Boom()) is False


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
