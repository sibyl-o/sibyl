"""Build the default provider set a consumer hands to `registry.expectation`.

The only impure construction in the package lives here, so the trading loop's
call site is one line and cannot get the composition wrong:

    from sibyl.temporal.wiring import default_providers
    from sibyl.temporal.registry import expectation

    verdict = expectation(domain, day, providers=default_providers())

FAIL-SOFT AT CONSTRUCTION. `event_coverage` needs a Postgres handle. If one
cannot be built (no env, pool exhausted, driver missing) the coverage provider
is simply OMITTED — and the registry then renders an UNKNOWN reading that says
"no provider registered for event_coverage". That is the correct signal: the
instrument is missing, the verdict says so, and the book keeps trading. A
constructor that raised here would turn a monitoring gap into a dead loop.

The handle is `SibylDatabase.from_env()`, which wraps the module-level pool in
`sibyl/db.py` (max 5 connections, shared) — it does not open a second pool.
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.temporal import Provider
from sibyl.temporal.event_coverage import EventCoverageProvider
from sibyl.temporal.fetchers import default_fetch
from sibyl.temporal.print_schedule import PrintScheduleProvider
from sibyl.temporal.venue_session import VenueSessionProvider

logger = logging.getLogger(__name__)


def _db_from_env() -> Any:
    from sibyl.db import SibylDatabase

    return SibylDatabase.from_env()


def default_providers(db: Any | None = None) -> list[Provider]:
    """Venue + coverage + print. Coverage is omitted, loudly, if no DB can be had."""
    providers: list[Provider] = [VenueSessionProvider(), PrintScheduleProvider()]
    try:
        handle = db if db is not None else _db_from_env()
    except Exception as exc:  # noqa: BLE001 — a missing instrument must not kill the loop
        logger.warning(
            "temporal: no DB handle for event_coverage (%s: %s) — the clock will read UNKNOWN",
            type(exc).__name__,
            exc,
        )
        return providers
    providers.insert(1, EventCoverageProvider(fetch=default_fetch(handle)))
    return providers
