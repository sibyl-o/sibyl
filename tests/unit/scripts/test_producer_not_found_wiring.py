"""The producer's "not found" declaration must match what the vendor RAISES.

`run_session` treats a recovery failure two ways, and the distinction decides
whether a session records `failed` (an object-level claim: no order exists) or
`unknown` (a meta-level one: I could not find out). The caller declares which of
ITS vendor's exceptions mean "the broker answered, no such order", because only
the adapter layer knows that.

A declaration is a GUESS until something checks it against the vendor. Writing
this fix I guessed twice and was wrong both times:

  1. first that `_request` raises a generic `MarketError` whose text contains
     "404" — it does not; it raises `ContractNotFoundError`, whose message is
     `f"Not found: {path}"` and contains no "404" anywhere;
  2. then that `ContractNotFoundError` is a `LookupError` subclass, which would
     have made the default work by accident — its MRO is
     `ContractNotFoundError -> MarketError -> Exception`.

Either guess ships a producer where EVERY genuinely-unplaced order records
`unknown` instead of `failed`: the translation never fires, and the status that
exists to be rare becomes the status that is always. The gate would not break
(both are non-green), so nothing would have complained — it would just quietly
stop distinguishing the two things this change was made to distinguish.

So the assertion here is the ROUND TRIP, not the declaration: drive a real 404
through the real client and require the declared tuple to catch what actually
comes out. If Alpaca's 404 handling is ever re-typed, this reddens.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from run_sleeve_producer import NOT_FOUND_EXCEPTIONS, _BrokerAdapter  # noqa: E402

from sibyl.exchanges.alpaca.auth import AlpacaAuth  # noqa: E402
from sibyl.exchanges.alpaca.client import AlpacaClient  # noqa: E402


class _Transport(httpx.AsyncBaseTransport):
    """Answers every request with the status the test asks for."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=self.status_code, json={}, request=request)


def _client(status_code: int) -> AlpacaClient:
    auth = AlpacaAuth(api_key="k", api_secret="s", paper=True)
    client = AlpacaClient(auth=auth, max_retries=0, timeout_seconds=5.0)
    client._http = httpx.AsyncClient(
        base_url=auth.base_url,
        headers=auth.headers(),
        transport=_Transport(status_code),
        timeout=httpx.Timeout(5.0),
    )
    return client


def _recover(status_code: int) -> BaseException:
    """Return the exception the REAL client raises for this status."""

    async def go() -> BaseException:
        client = _client(status_code)
        try:
            await _BrokerAdapter(client).get_order_by_client_id("some-client-id")
        except BaseException as exc:  # noqa: BLE001 — the exception IS the result
            return exc
        finally:
            await client._http.aclose()
        raise AssertionError(f"status {status_code} raised nothing")

    return asyncio.run(go())


def test_a_404_raises_something_the_producer_DECLARES_as_not_found() -> None:
    """The round trip. Fails if the declared tuple and the vendor disagree —
    which is exactly what both of my guesses did."""
    exc = _recover(404)
    assert isinstance(exc, NOT_FOUND_EXCEPTIONS), (
        f"a 404 raises {type(exc).__name__}, which the producer does NOT declare as "
        f"not-found ({[e.__name__ for e in NOT_FOUND_EXCEPTIONS]}) — every unplaced "
        "order would record `unknown` instead of `failed`"
    )


def test_the_declared_type_is_not_a_LookupError_so_the_DEFAULT_is_insufficient() -> None:
    """Pins the reason this wiring must exist at all.

    `run_session` defaults to `(LookupError,)` because that is the stdlib's
    "not found" and a fake can raise it. Alpaca's is not one. If a future
    refactor re-parents `ContractNotFoundError` under `LookupError`, this test
    reddens and tells the next reader the explicit wiring became redundant —
    rather than leaving a mystery parameter nobody dares remove.
    """
    exc = _recover(404)
    assert not isinstance(exc, LookupError), (
        "ContractNotFoundError is now a LookupError; run_session's default would "
        "cover it and the explicit not_found_exceptions wiring is redundant"
    )


@pytest.mark.parametrize("status_code", [500, 503])
def test_a_SERVER_error_is_NOT_declared_not_found(status_code: int) -> None:
    """The other direction, and the one that matters for honesty: a broker
    having a bad day must NOT be read as "no such order". That reading is what
    lets a live position be recorded as a confirmed flat book."""
    exc = _recover(status_code)
    assert not isinstance(exc, NOT_FOUND_EXCEPTIONS), (
        f"status {status_code} ({type(exc).__name__}) is being read as a confirmed "
        "absence — an unreachable broker would assert `failed` on a live order"
    )


def test_the_producer_actually_PASSES_the_declaration_to_run_session() -> None:
    """A constant that nothing reads is a comment. The three tests above pin
    the tuple's contents; this pins that the production path uses it.

    Checked against the source of `_main` rather than by executing it, because
    executing it constructs a live AlpacaClient from real env credentials.
    """
    import inspect

    import run_sleeve_producer

    src = inspect.getsource(run_sleeve_producer._main)
    assert "not_found_exceptions=NOT_FOUND_EXCEPTIONS" in src, (
        "_main does not pass NOT_FOUND_EXCEPTIONS to run_session — the declaration "
        "is inert and the default (LookupError,) governs, which no Alpaca error matches"
    )
