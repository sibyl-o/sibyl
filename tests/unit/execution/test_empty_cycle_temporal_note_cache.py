"""The annotation must never STALL the trading loop, and must not re-query for a
fact that only changes once a day.

Panel review (PR #2145, six of six legs): the first draft called
`expectation()` inline from `_poll_cycle`. `fetch_all_dicts` is synchronous
psycopg2, so that BLOCKED the asyncio event loop for the statement's duration
— "never raises" was not "never stalls" — and it ran two SQL statements on the
trading pool every threshold-th empty cycle (~50 s per idle book), forever, for
a log line.

Now: memoised on (ledger domain, ET civil day), run via `asyncio.to_thread`
under `asyncio.wait_for`, and a timeout is reported honestly and NOT cached so
the next warning retries.
"""

from __future__ import annotations

import time
from datetime import date
from unittest.mock import patch

import pytest

from sibyl.temporal import Expectation, Reading, Verdict

# `tests/` has no __init__.py; pytest's prepend mode makes `unit` the package root.
from unit.execution.test_live_trader import _make_trader

DAY = date(2026, 9, 8)


def _verdict(domain: str = "nhl") -> Verdict:
    r = Reading(
        clock="event_coverage",
        state=Expectation.QUIET,
        reason="fixture",
        coverage_until=date(2027, 4, 11),
    )
    return Verdict(
        domain=domain,
        as_of=DAY,
        state=Expectation.QUIET,
        readings=(r,),
        reason="event_coverage=quiet: fixture",
    )


def _trader():
    trader, _ = _make_trader(signals=[])
    trader._config.empty_cycle_warn_threshold = 1
    trader._config.ledger_domain = "nhl"
    return trader


class TestMemoisedPerCivilDay:
    @pytest.mark.asyncio
    async def test_two_warnings_on_one_day_query_once(self):
        trader = _trader()
        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=[]),
            patch("sibyl.temporal.registry.expectation", return_value=_verdict()) as exp,
        ):
            await trader._poll_cycle()
            await trader._poll_cycle()
            await trader._poll_cycle()
        assert exp.call_count == 1, "a per-day fact was re-queried on a threshold tick"
        assert len(trader._temporal_note_cache) == 1

    @pytest.mark.asyncio
    async def test_a_cache_entry_for_another_day_is_ignored(self):
        """The ET midnight rollover must recompute. Seed yesterday's entry and
        prove it is not served today (Kimi, PR #2145: a memo keyed loosely
        serves a stale ACTIVE on the first day of the off-season)."""
        trader = _trader()
        trader._temporal_note_cache = {("nhl", date(2000, 1, 1)): "expected: active (stale)"}
        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=[]),
            patch("sibyl.temporal.registry.expectation", return_value=_verdict()) as exp,
        ):
            await trader._poll_cycle()
        assert exp.call_count == 1
        assert ("nhl", date(2000, 1, 1)) not in trader._temporal_note_cache, "stale day evicted"
        assert len(trader._temporal_note_cache) == 1


class TestNeverStalls:
    @pytest.mark.asyncio
    async def test_a_slow_lookup_times_out_and_the_loop_is_not_blocked(self, caplog):
        """The query runs OFF the event loop under a bound. A 0.3 s synchronous
        lookup with a 0.05 s bound must return the timed-out note in well under
        0.3 s — if the cycle took the full 0.3 s, the loop was blocked."""
        import logging

        trader = _trader()
        trader._temporal_note_timeout_s = 0.05

        def slow(domain, as_of, *, providers):
            time.sleep(0.3)  # synchronous, like psycopg2
            return _verdict()

        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=[]),
            patch("sibyl.temporal.registry.expectation", side_effect=slow),
            caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"),
        ):
            t0 = time.perf_counter()
            await trader._poll_cycle()
            elapsed = time.perf_counter() - t0

        msg = "\n".join(
            r.getMessage() for r in caplog.records if "No signals for" in r.getMessage()
        )
        assert "timed out" in msg, msg
        assert elapsed < 0.25, f"cycle took {elapsed:.3f}s — the lookup blocked the loop"
        assert trader._temporal_note_cache == {}, "a timeout must not be cached"

    @pytest.mark.asyncio
    async def test_after_a_timeout_the_next_warning_retries_and_can_succeed(self, caplog):
        import logging

        trader = _trader()
        trader._temporal_note_timeout_s = 0.05
        calls = {"n": 0}

        def flaky(domain, as_of, *, providers):
            calls["n"] += 1
            if calls["n"] == 1:
                time.sleep(0.3)
            return _verdict()

        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=[]),
            patch("sibyl.temporal.registry.expectation", side_effect=flaky),
            caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"),
        ):
            await trader._poll_cycle()
            await trader._poll_cycle()

        msgs = [r.getMessage() for r in caplog.records if "No signals for" in r.getMessage()]
        assert "timed out" in msgs[0]
        assert "expected: quiet" in msgs[1], msgs[1]
        assert calls["n"] == 2
        assert len(trader._temporal_note_cache) == 1, "the successful retry is cached"
