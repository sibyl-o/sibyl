"""The annotation must never STALL the trading loop, must not re-query for a
fact that only changes once a day, and must not accumulate threads.

Panel review (PR #2145), two rounds. The first draft called `expectation()`
inline from `_poll_cycle`; `fetch_all_dicts` is synchronous psycopg2, so that
BLOCKED the asyncio event loop for the statement's duration — "never raises"
was not "never stalls". The second draft ran it under
`asyncio.wait_for(asyncio.to_thread(...), 1.0 s)` and round 1 (six legs)
showed why that is not a fix: a timeout cancels the AWAIT, not the OS thread,
and the timed-out path deliberately retried, so a stalled Postgres left one
zombie thread per warning, each holding a pool connection and a
default-executor worker — the executor the settlement sweeps run on. And
`default_providers()` (a DB handle) ran ON the loop, outside any bound.

Now: SINGLE-FLIGHT and FIRE-AND-FORGET. A warning serves the cached note,
reports the in-flight lookup, or starts one — it never awaits it. At most one
lookup task exists; a lookup that outruns its bound is reported, not
restarted. Provider construction runs inside the task. The proofs here are
timing (the cycle returns before a slow lookup could), thread counting
(`threading.active_count()` across N warnings on a stalled lookup), and the
midnight rollover through the `_temporal_today` seam (Kimi, round 1: the old
key test pre-seeded a key shape the `key = domain` mutant never produced).
"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import date
from unittest.mock import patch

import pytest

from sibyl.temporal import Expectation, Reading, Verdict

# `tests/` has no __init__.py; pytest's prepend mode makes `unit` the package root.
from unit.execution.test_live_trader import _make_trader

DAY = date(2026, 9, 8)
NEXT_DAY = date(2026, 9, 9)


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


class _FakeProvider:
    def __init__(self, clock: str) -> None:
        self.clock = clock

    def read(self, domain: str, as_of: date) -> Reading:
        return Reading(clock=self.clock, state=Expectation.ACTIVE, reason="fake")


def _complete_providers() -> list:
    return [_FakeProvider(c) for c in ("venue_session", "event_coverage", "print_schedule")]


def _trader(today: date = DAY):
    trader, _ = _make_trader(signals=[])
    trader._config.empty_cycle_warn_threshold = 1
    trader._config.ledger_domain = "nhl"
    trader._temporal_today = lambda: today  # the civil-day seam
    return trader


async def _settle(trader) -> None:
    """Let the in-flight lookup finish, deterministically, without the test
    itself awaiting it inside a cycle."""
    # getattr: the pre-fold consumer had no such attribute, and a mutation
    # run against it must fail on the thread/timing assertions, not here.
    inflight = getattr(trader, "_temporal_note_inflight", None)
    if inflight is not None:
        await asyncio.wait({inflight})


async def _warn_twice(trader) -> None:
    """First warning starts the lookup; second harvests it."""
    await trader._poll_cycle()
    await _settle(trader)
    await trader._poll_cycle()


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "No signals for" in r.getMessage()]


class TestMemoisedPerCivilDay:
    @pytest.mark.asyncio
    async def test_warnings_on_one_day_query_once(self):
        trader = _trader()
        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=_complete_providers()),
            patch("sibyl.temporal.registry.expectation", return_value=_verdict()) as exp,
        ):
            await _warn_twice(trader)
            await trader._poll_cycle()
            await trader._poll_cycle()
        assert exp.call_count == 1, "a per-day fact was re-queried on a threshold tick"
        assert trader._temporal_note_cache == {
            ("nhl", DAY): "expected: quiet (event_coverage=quiet: fixture)"
        }

    @pytest.mark.asyncio
    async def test_the_midnight_rollover_recomputes_and_evicts_yesterday(self):
        """Drive the civil day across midnight through the seam and prove a
        SECOND lookup happens and yesterday's entry is gone. A key of `domain`
        alone would serve yesterday's note today (Kimi, round 1: the previous
        test pre-seeded `("nhl", 2000-01-01)`, a shape that mutant never
        produces, so it pinned dict replacement, not day-sensitivity)."""
        trader = _trader(today=DAY)
        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=_complete_providers()),
            patch("sibyl.temporal.registry.expectation", return_value=_verdict()) as exp,
        ):
            await _warn_twice(trader)
            assert exp.call_count == 1
            assert set(trader._temporal_note_cache) == {("nhl", DAY)}

            trader._temporal_today = lambda: NEXT_DAY
            await _warn_twice(trader)
        assert exp.call_count == 2, "the ET midnight rollover did not recompute"
        assert set(trader._temporal_note_cache) == {("nhl", NEXT_DAY)}, "yesterday evicted"
        assert exp.call_args_list[1].args[1] == NEXT_DAY


class TestNeverStalls:
    @pytest.mark.asyncio
    async def test_a_slow_lookup_never_holds_the_cycle(self, caplog):
        """A 0.3 s synchronous lookup: the cycle must return in well under
        0.3 s, saying the lookup was started; the NEXT warning carries the
        verdict once it has landed. Nothing in the cycle waits."""
        import logging

        trader = _trader()

        def slow(domain, as_of, *, providers):
            time.sleep(0.3)  # synchronous, like psycopg2
            return _verdict()

        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=_complete_providers()),
            patch("sibyl.temporal.registry.expectation", side_effect=slow),
            caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"),
        ):
            t0 = time.perf_counter()
            await trader._poll_cycle()
            elapsed = time.perf_counter() - t0
            assert elapsed < 0.25, f"cycle took {elapsed:.3f}s — the lookup held the loop"
            assert trader._temporal_note_cache == {}, "nothing to cache yet"
            await _settle(trader)
            await trader._poll_cycle()

        msgs = _warnings(caplog)
        assert "lookup started" in msgs[0], msgs[0]
        assert "expected: quiet" in msgs[1], msgs[1]
        assert len(trader._temporal_note_cache) == 1

    @pytest.mark.asyncio
    async def test_a_stalled_lookup_neither_holds_the_cycle_nor_accumulates_threads(self, caplog):
        """A Postgres that never answers. Five warnings must each return
        promptly, leave exactly ONE thread stuck in the lookup, and — once the
        executor has spawned the workers the cycle's own `_settle_*`
        `to_thread` calls need — add NO further threads. The
        `wait_for(to_thread())` draft failed all three: it timed out each
        warning, retried on the next, and left one zombie thread per warning
        (Gemini, round 1: "all connections permanently hijacked").

        Two measurements: `stuck` counts threads inside the stalled call (the
        zombies themselves, whatever the executor does around them);
        `threading.active_count()` is taken after the second warning, when
        the executor's housekeeping has settled, and must not grow over the
        remaining three."""
        import logging

        trader = _trader()
        trader._temporal_note_timeout_s = 0.05
        release = threading.Event()  # the "forever" is released at teardown so pytest can exit
        entered = {"n": 0}
        exited = {"n": 0}

        def stalled(domain, as_of, *, providers):
            entered["n"] += 1
            release.wait()
            exited["n"] += 1
            return _verdict()

        try:
            with (
                patch(
                    "sibyl.temporal.wiring.default_providers", return_value=_complete_providers()
                ),
                patch("sibyl.temporal.registry.expectation", side_effect=stalled),
                caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"),
            ):
                settled = None
                for i in range(5):
                    t0 = time.perf_counter()
                    await trader._poll_cycle()
                    assert time.perf_counter() - t0 < 0.25, "the cycle waited on the lookup"
                    await asyncio.sleep(0.03)  # let the task reach the executor; > the bound
                    if i == 1:
                        settled = threading.active_count()
                growth = threading.active_count() - settled
            stuck = entered["n"] - exited["n"]
            assert stuck == 1, f"{stuck} threads stuck in the stalled lookup — one per warning"
            assert growth == 0, f"{growth} threads accumulated across the last 3 warnings"
            assert trader._temporal_note_cache == {}, "a stalled lookup must not be cached"
            msgs = _warnings(caplog)
            assert "lookup started" in msgs[0], msgs[0]
            assert any("still running" in m and "past its" in m for m in msgs[1:]), (
                "a lookup past its bound must be reported as slow, not restarted:\n"
                + "\n".join(msgs)
            )
            assert all("timed out" not in m for m in msgs), "nothing times out; nothing waits"
        finally:
            release.set()
            await _settle(trader)

    @pytest.mark.asyncio
    async def test_a_late_result_for_today_is_still_used(self, caplog):
        """Late is "for a civil day that has passed", not "past the bound". A
        verdict that lands after the bound but for TODAY is a per-day fact and
        is cached; the operator gets it on the next warning."""
        import logging

        trader = _trader()
        trader._temporal_note_timeout_s = 0.01
        release = threading.Event()

        def slow(domain, as_of, *, providers):
            release.wait()
            return _verdict()

        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=_complete_providers()),
            patch("sibyl.temporal.registry.expectation", side_effect=slow),
            caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"),
        ):
            await trader._poll_cycle()
            await asyncio.sleep(0.03)
            await trader._poll_cycle()  # past the bound, still in flight
            release.set()
            await _settle(trader)
            await trader._poll_cycle()  # harvested
        msgs = _warnings(caplog)
        assert "past its" in msgs[1], msgs[1]
        assert "expected: quiet" in msgs[2], msgs[2]
        assert set(trader._temporal_note_cache) == {("nhl", DAY)}

    @pytest.mark.asyncio
    async def test_a_result_for_a_day_that_rolled_over_is_dropped(self):
        """The lookup was started for DAY, the civil day rolled to NEXT_DAY
        before it landed: the stale verdict must not be served as today's.
        A fresh lookup for NEXT_DAY starts instead."""
        trader = _trader(today=DAY)
        release = threading.Event()
        seen: list[date] = []

        def slow(domain, as_of, *, providers):
            seen.append(as_of)
            release.wait()
            return _verdict()

        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=_complete_providers()),
            patch("sibyl.temporal.registry.expectation", side_effect=slow),
        ):
            await trader._poll_cycle()  # starts DAY's lookup
            trader._temporal_today = lambda: NEXT_DAY
            release.set()
            await _settle(trader)  # DAY's result lands, late by a day
            await trader._poll_cycle()  # drops it, starts NEXT_DAY's
            await _settle(trader)
            await trader._poll_cycle()
        assert seen == [DAY, NEXT_DAY]
        assert set(trader._temporal_note_cache) == {("nhl", NEXT_DAY)}


class TestProviderConstruction:
    @pytest.mark.asyncio
    async def test_construction_runs_inside_the_task_not_on_the_loop(self):
        """`default_providers()` opens a DB handle. The first draft called it
        on the event loop with no bound (Grok, round 1). Now it runs in the
        same worker as the lookup: a construction that blocks cannot hold the
        cycle, and the loop thread never calls it."""
        trader = _trader()
        loop_thread = threading.get_ident()
        built_on: list[int] = []

        def build():
            built_on.append(threading.get_ident())
            return _complete_providers()

        with (
            patch("sibyl.temporal.wiring.default_providers", side_effect=build),
            patch("sibyl.temporal.registry.expectation", return_value=_verdict()),
        ):
            await _warn_twice(trader)
        assert built_on and all(t != loop_thread for t in built_on), "built on the loop thread"

    @pytest.mark.asyncio
    async def test_a_complete_provider_set_is_built_once_across_days(self):
        trader = _trader(today=DAY)
        with (
            patch(
                "sibyl.temporal.wiring.default_providers", return_value=_complete_providers()
            ) as build,
            patch("sibyl.temporal.registry.expectation", return_value=_verdict()),
        ):
            await _warn_twice(trader)
            trader._temporal_today = lambda: NEXT_DAY
            await _warn_twice(trader)
        assert build.call_count == 1, "a DB handle per lookup is a leak, not a feature"

    @pytest.mark.asyncio
    async def test_an_incomplete_provider_set_is_not_cached(self, caplog):
        """`default_providers()` omits `event_coverage` when the DB handle
        fails. Caching that turned one transient failure into "no provider
        registered for event_coverage" in every note for the process's life
        (OpenAI, Kimi — round 1). It is used for the reading it was built for
        and rebuilt on the next lookup."""
        import logging

        trader = _trader(today=DAY)
        incomplete = [_FakeProvider("venue_session"), _FakeProvider("print_schedule")]
        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=incomplete) as build,
            caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"),
        ):
            await _warn_twice(trader)
            trader._temporal_today = lambda: NEXT_DAY
            await _warn_twice(trader)
        assert build.call_count == 2, "an incomplete provider set was memoised"
        assert trader._temporal_providers is None
        msgs = _warnings(caplog)
        assert "no provider registered for event_coverage" in msgs[1], msgs[1]
