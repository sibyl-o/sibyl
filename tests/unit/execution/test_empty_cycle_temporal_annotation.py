"""The first consumer of the temporal layer: the empty-cycle warning says
whether the quiet was EXPECTED.

Chosen as the first consumer on panel review: a NEW liveness check cannot
validate a NEW provider (if the tri-state wrongly says QUIET and the book is
dead, `(QUIET, 0 rows)` emits nothing and silence reads as success). This
warning already fires — noisily, every N empty cycles — so the annotation is
validated against a known-noisy baseline where an operator can see "the old
alarm fired, the new layer says expected-quiet" and check by hand which is
right. Phase 1 is annotate-only: nothing gates on the verdict.

Three properties matter more than the text:

* IT NEVER RAISES INTO THE CYCLE. The annotation runs inside `_poll_cycle`. A
  monitoring note that can kill a paper book is worse than no note. Any
  exception — provider, DB, the layer itself — becomes "expected: unknown
  (…raised X)" and the cycle completes.
* IT NEVER WAITS. The lookup is a single-flight task the cycle starts and
  later harvests; the first warning of a civil day says the lookup started,
  the next carries the verdict. `test_empty_cycle_temporal_note_cache.py`
  holds the timing and thread-count proofs.
* IT KEYS OFF THE LEDGER'S OWN DOMAIN. `_process_ledger_domain()` — the same
  resolver the fill/settlement producers use — so "did this domain write
  rows" and "should it have" share one identity by construction.
  `trader_config.domain` is structurally unpopulated and resolves to
  "unknown"; keying off it would fold the wrong bucket, which is the bug behind
  `reconcile_on_boot` (factory.py). A trader with no resolvable domain gets
  "unknown (no domain …)", never a guess.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from unittest.mock import patch

import pytest

from sibyl.temporal import Expectation, Reading, Verdict

# `tests/` has no __init__.py, so pytest's prepend import mode puts it on
# sys.path and the importable package root is `unit` (tests/unit/__init__.py).
from unit.execution.test_live_trader import _make_trader

DAY = date(2026, 9, 7)


def _verdict(domain: str, state: Expectation, reason: str) -> Verdict:
    r = Reading(
        clock="event_coverage", state=state, reason=reason, coverage_until=date(2027, 4, 11)
    )
    return Verdict(
        domain=domain,
        as_of=DAY,
        state=state,
        readings=(r,),
        reason=f"event_coverage={state.value}: {reason}",
    )


def _empty_trader(ledger_domain: str | None = "nhl"):
    trader, mocks = _make_trader(signals=[])
    trader._config.empty_cycle_warn_threshold = 1  # trip on the first empty cycle
    if ledger_domain is not None:
        trader._config.ledger_domain = ledger_domain
    trader._temporal_today = lambda: DAY
    return trader, mocks


async def _warn_twice(trader) -> None:
    """The first warning starts the lookup, the second harvests it."""
    await trader._poll_cycle()
    inflight = getattr(trader, "_temporal_note_inflight", None)
    if inflight is not None:
        await asyncio.wait({inflight})
    await trader._poll_cycle()


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "No signals for" in r.getMessage()]


class TestTheAnnotation:
    @pytest.mark.asyncio
    async def test_an_expected_quiet_is_named_in_the_warning(self, caplog):
        trader, _ = _empty_trader("nhl")
        v = _verdict("nhl", Expectation.QUIET, "no games until 2026-10-01")
        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=[]),
            patch("sibyl.temporal.registry.expectation", return_value=v) as exp,
            caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"),
        ):
            await _warn_twice(trader)

        msgs = _warnings(caplog)
        assert len(msgs) == 2
        for msg in msgs:
            assert "No signals for" in msg, "the original alarm text must survive"
        assert "lookup started" in msgs[0], msgs[0]
        assert "expected: quiet" in msgs[1]
        assert "no games until 2026-10-01" in msgs[1], "the clock's reason must reach the operator"
        # keyed off the LEDGER domain, on a civil day
        (args, kwargs) = exp.call_args
        assert args[0] == "nhl" and args[1] == DAY

    @pytest.mark.asyncio
    async def test_an_unexpected_quiet_is_named_too(self, caplog):
        trader, _ = _empty_trader("nfl")
        v = _verdict("nfl", Expectation.ACTIVE, "event scheduled 2026-09-07 (games)")
        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=[]),
            patch("sibyl.temporal.registry.expectation", return_value=v),
            caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"),
        ):
            await _warn_twice(trader)
        assert "expected: active" in _warnings(caplog)[1]

    @pytest.mark.asyncio
    async def test_the_cycle_never_awaits_the_lookup(self):
        """`_expected_activity_note` returns before the lookup has run at all:
        the task is scheduled, not awaited. Annotate-only in the sense that
        matters — the cycle's timing does not depend on Postgres."""
        trader, _ = _empty_trader("nhl")
        v = _verdict("nhl", Expectation.QUIET, "x")
        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=[]),
            patch("sibyl.temporal.registry.expectation", return_value=v) as exp,
        ):
            note = await trader._expected_activity_note()
            assert exp.call_count == 0, "the lookup ran before the note returned"
            assert "lookup started" in note
            inflight = trader._temporal_note_inflight
            assert inflight is not None and not inflight.done()
            await asyncio.wait({inflight})
        assert exp.call_count == 1


class TestNeverRaisesIntoTheCycle:
    @pytest.mark.asyncio
    async def test_a_raising_layer_still_logs_and_the_cycle_completes(self, caplog):
        trader, _ = _empty_trader("nhl")
        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=[]),
            patch("sibyl.temporal.registry.expectation", side_effect=RuntimeError("boom")),
            caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"),
        ):
            await _warn_twice(trader)  # must not raise
        msgs = _warnings(caplog)
        assert "expected: unknown" in msgs[1] and "RuntimeError" in msgs[1], msgs[1]
        assert trader._temporal_note_cache == {}, "a raise is reported, never cached"

    @pytest.mark.asyncio
    async def test_a_raising_provider_construction_still_logs(self, caplog):
        trader, _ = _empty_trader("nhl")
        with (
            patch("sibyl.temporal.wiring.default_providers", side_effect=OSError("no db")),
            caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"),
        ):
            await _warn_twice(trader)
        msgs = _warnings(caplog)
        assert "expected: unknown" in msgs[1] and "OSError" in msgs[1], msgs[1]

    @pytest.mark.asyncio
    async def test_a_raise_is_retried_on_the_next_warning(self, caplog):
        """A raise is not cached and not sticky: the next warning starts a
        fresh lookup (single-flight still holds — the failed task is gone)."""
        trader, _ = _empty_trader("nhl")
        calls = {"n": 0}

        def flaky(domain, as_of, *, providers):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("first")
            return _verdict("nhl", Expectation.QUIET, "second")

        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=[]),
            patch("sibyl.temporal.registry.expectation", side_effect=flaky),
            caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"),
        ):
            await _warn_twice(trader)  # started, then harvested the raise
            await _warn_twice(trader)  # started again, then harvested the verdict
        msgs = _warnings(caplog)
        assert "RuntimeError" in msgs[1], msgs[1]
        assert "expected: quiet" in msgs[3], msgs[3]
        assert calls["n"] == 2


class TestDomainIdentity:
    @pytest.mark.asyncio
    async def test_no_resolvable_domain_is_unknown_not_a_guess(self, caplog):
        """No override, no checkpoint path → `_process_ledger_domain()` is None →
        the layer must say so, not fall back to `trader_config.domain`."""
        trader, _ = _empty_trader(ledger_domain=None)
        with (
            patch("sibyl.temporal.wiring.default_providers", return_value=[]),
            caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"),
        ):
            await _warn_twice(trader)
        msg = _warnings(caplog)[1]
        assert "expected: unknown" in msg
        assert "domain" in msg.lower()


class TestCostDiscipline:
    @pytest.mark.asyncio
    async def test_a_cycle_with_signals_never_touches_the_layer(self):
        """The negative that keeps the annotation off the signal path.

        PRECONDITION-GUARDED, because the first version of this test passed for
        the wrong reason. `_make_trader()`'s bare `_poll_cycle` never reaches
        the strategy at all (measured: `on_market_data` called 0×), so
        `_cycle_signals` was empty, the warning fired, `expectation` WAS
        called, and the test failed — which was the honest outcome; had the
        threshold been higher it would have passed vacuously. No fixture in the
        suite drives a signal-producing cycle end-to-end; building one is a
        separate change. Until then this test refuses to pretend: if the cycle
        produced no traded signal it SKIPS with that reason, visibly, rather
        than asserting a property it did not exercise."""
        trader, _ = _make_trader()
        trader._config.empty_cycle_warn_threshold = 1
        trader._config.ledger_domain = "nhl"
        with patch("sibyl.temporal.registry.expectation") as exp:
            await trader._poll_cycle()
        if not trader._cycle_signals:
            pytest.skip(
                "fixture gap: _make_trader()'s bare _poll_cycle produces no traded "
                "signal, so the non-empty branch cannot be exercised here"
            )
        exp.assert_not_called()

    @pytest.mark.asyncio
    async def test_below_threshold_never_touches_the_layer(self):
        trader, _ = _empty_trader("nhl")
        trader._config.empty_cycle_warn_threshold = 5
        with patch("sibyl.temporal.registry.expectation") as exp:
            await trader._poll_cycle()
        exp.assert_not_called()
        assert trader._temporal_note_inflight is None
