"""Unit tests for W3-T3: server-timer-driven topbar push over /ws/live.

Tests cover:
  - _compute_topbar_snapshot: returns the expected fields from mocked state.
  - Snapshot change-detection: publishes only when something changed.
  - _run_topbar_push_loop: starts/stops cleanly; survives iteration errors.
  - Off-loop dispatch: _run_topbar_push_loop dispatches compute via
    asyncio.to_thread (review finding W3-T3 fix), not inline on the event
    loop, so blocking file I/O and psycopg2 queries don't stall /ws/live.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.monitoring.ops_dashboard import (
    _compute_topbar_snapshot,
    _run_topbar_push_loop,
)

from ._book_registry import required_rows

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeBus:
    """Records publish() calls; async-compatible."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    async def publish(self, event: dict[str, Any]) -> None:
        self.published.append(event)


class _FakeReader:
    """Minimal DashboardDataReader stand-in."""

    def __init__(
        self,
        *,
        rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self._rows = rows or []

    def read_paper_states(
        self, *, venues: tuple[str, ...] = ("paper",), missing: bool = False
    ) -> list[Any]:
        # The halt count reads both venues (#2582 fold-1), the NAV miss path the default.
        # The halt count's read (``missing``, #2583) holds a row for every book that
        # requires a checkpoint: the books a test sets, the rest clean.
        if not missing:
            return list(self._rows)
        have = tuple(r["book"] for r in self._rows)
        return [*required_rows(but=have), *self._rows]


def _book_row(key: str, *, tripped: bool) -> dict[str, Any]:
    """A read_paper_states row in the reader's own field shape (books.BOOKS)."""
    from sibyl.monitoring.books import BOOKS

    book = next(b for b in BOOKS if b.key == key)
    return {
        "version": book.key,
        "book": book.key,
        "domain": book.domain,
        "label": book.label,
        "venue": book.venue,
        "state_age_s": 12.0,
        "kill_switch_latch": tripped,
        "kill_switch_active": tripped,
        "daily_loss_cutout": False,
    }


@pytest.fixture(autouse=True)
def _no_halt_files_or_pg(monkeypatch: pytest.MonkeyPatch) -> None:
    """The halt count runs list_active_halts: no portal halt files, no PG trip rows."""
    from pathlib import Path

    from sibyl.monitoring import decision_support as ds

    monkeypatch.setattr(ds, "_fetch_latest_trips_from_pg", lambda d: {})
    monkeypatch.setattr(ds, "_halt_dir", lambda: Path("/nonexistent-halts"))


async def _cancel(task: asyncio.Task) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def _wait_for(predicate, *, timeout: float = 2.0, step: float = 0.005) -> bool:
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(step)
    return bool(predicate())


# ---------------------------------------------------------------------------
# _compute_topbar_snapshot tests
# ---------------------------------------------------------------------------


class TestComputeTopbarSnapshot:
    def test_returns_required_fields(self) -> None:
        reader = _FakeReader()
        import sibyl.monitoring.portal_routes as pr

        orig_nav = pr._NAV_CACHE
        orig_wl = pr._WORKLIST_CACHE
        try:
            mock_nav = MagicMock()
            mock_nav.get.return_value = {"total_nav_cents": 50000, "day_pnl_cents": -1200}
            mock_wl = MagicMock()
            mock_wl.get.return_value = {
                "n_items": 2,
                "items": [{"ts": "2026-06-20T10:00:00", "severity": "high"}],
            }
            pr._NAV_CACHE = mock_nav
            pr._WORKLIST_CACHE = mock_wl
            result = _compute_topbar_snapshot(reader)
        finally:
            pr._NAV_CACHE = orig_nav
            pr._WORKLIST_CACHE = orig_wl

        assert result is not None
        assert "total_nav_cents" in result
        assert "day_pnl_cents" in result
        assert "halt_count" in result
        assert "worklist_sig" in result

    def test_halt_count_from_kill_switches(self) -> None:
        reader = _FakeReader(
            rows=[
                _book_row("futures", tripped=True),
                _book_row("economics", tripped=False),
                _book_row("weather_v2", tripped=True),
            ]
        )
        import sibyl.monitoring.portal_routes as pr

        orig_nav = pr._NAV_CACHE
        orig_wl = pr._WORKLIST_CACHE
        try:
            mock_nav = MagicMock()
            mock_nav.get.return_value = {"total_nav_cents": 0, "day_pnl_cents": 0}
            mock_wl = MagicMock()
            mock_wl.get.return_value = {"n_items": 2, "items": []}
            pr._NAV_CACHE = mock_nav
            pr._WORKLIST_CACHE = mock_wl
            result = _compute_topbar_snapshot(reader)
        finally:
            pr._NAV_CACHE = orig_nav
            pr._WORKLIST_CACHE = orig_wl

        assert result is not None
        assert result["halt_count"] == 2

    def test_zero_halts_when_all_inactive(self) -> None:
        reader = _FakeReader(rows=[_book_row("economics", tripped=False)])
        import sibyl.monitoring.portal_routes as pr

        orig_nav = pr._NAV_CACHE
        orig_wl = pr._WORKLIST_CACHE
        try:
            mock_nav = MagicMock()
            mock_nav.get.return_value = {"total_nav_cents": 0, "day_pnl_cents": 0}
            mock_wl = MagicMock()
            mock_wl.get.return_value = {"n_items": 0, "items": []}
            pr._NAV_CACHE = mock_nav
            pr._WORKLIST_CACHE = mock_wl
            result = _compute_topbar_snapshot(reader)
        finally:
            pr._NAV_CACHE = orig_nav
            pr._WORKLIST_CACHE = orig_wl

        assert result is not None
        assert result["halt_count"] == 0

    def test_nav_values_from_cache(self) -> None:
        reader = _FakeReader()
        import sibyl.monitoring.portal_routes as pr

        orig_nav = pr._NAV_CACHE
        orig_wl = pr._WORKLIST_CACHE
        try:
            mock_nav = MagicMock()
            mock_nav.get.return_value = {"total_nav_cents": 99999, "day_pnl_cents": 500}
            mock_wl = MagicMock()
            mock_wl.get.return_value = {"n_items": 0, "items": []}
            pr._NAV_CACHE = mock_nav
            pr._WORKLIST_CACHE = mock_wl
            result = _compute_topbar_snapshot(reader)
        finally:
            pr._NAV_CACHE = orig_nav
            pr._WORKLIST_CACHE = orig_wl

        assert result is not None
        assert result["total_nav_cents"] == 99999
        assert result["day_pnl_cents"] == 500

    def test_worklist_sig_encodes_count_and_top_ts(self) -> None:
        reader = _FakeReader()
        import sibyl.monitoring.portal_routes as pr

        orig_nav = pr._NAV_CACHE
        orig_wl = pr._WORKLIST_CACHE
        try:
            mock_nav = MagicMock()
            mock_nav.get.return_value = {"total_nav_cents": 0, "day_pnl_cents": 0}
            mock_wl = MagicMock()
            mock_wl.get.return_value = {
                "n_items": 3,
                "items": [{"ts": "2026-06-20T15:00:00", "severity": "high"}],
            }
            pr._NAV_CACHE = mock_nav
            pr._WORKLIST_CACHE = mock_wl
            result = _compute_topbar_snapshot(reader)
        finally:
            pr._NAV_CACHE = orig_nav
            pr._WORKLIST_CACHE = orig_wl

        assert result is not None
        assert "3" in result["worklist_sig"]
        assert "2026-06-20T15:00:00" in result["worklist_sig"]

    def test_worklist_sig_changes_when_state_changes(self) -> None:
        reader = _FakeReader()
        import sibyl.monitoring.portal_routes as pr

        orig_nav = pr._NAV_CACHE
        orig_wl = pr._WORKLIST_CACHE

        def _run(items, n):
            mock_nav = MagicMock()
            mock_nav.get.return_value = {"total_nav_cents": 0, "day_pnl_cents": 0}
            mock_wl = MagicMock()
            mock_wl.get.return_value = {"n_items": n, "items": items}
            pr._NAV_CACHE = mock_nav
            pr._WORKLIST_CACHE = mock_wl
            return _compute_topbar_snapshot(reader)

        try:
            snap1 = _run([{"ts": "2026-06-20T10:00:00"}], 1)
            snap2 = _run([{"ts": "2026-06-20T11:00:00"}], 2)
        finally:
            pr._NAV_CACHE = orig_nav
            pr._WORKLIST_CACHE = orig_wl

        assert snap1 is not None
        assert snap2 is not None
        assert snap1["worklist_sig"] != snap2["worklist_sig"]


# ---------------------------------------------------------------------------
# _run_topbar_push_loop tests
# ---------------------------------------------------------------------------


def _make_mocks(nav_cents=10000, day_pnl=100, n_items=0):
    """Return (mock_nav_cache, mock_wl_cache) preloaded with given values."""
    mock_nav = MagicMock()
    mock_nav.get.return_value = {"total_nav_cents": nav_cents, "day_pnl_cents": day_pnl}
    mock_wl = MagicMock()
    mock_wl.get.return_value = {"n_items": n_items, "items": []}
    return mock_nav, mock_wl


class TestTopbarPushLoop:
    @pytest.mark.asyncio
    async def test_publishes_on_first_snapshot(self) -> None:
        bus = _FakeBus()
        reader = _FakeReader()
        import sibyl.monitoring.portal_routes as pr

        orig_nav, orig_wl = pr._NAV_CACHE, pr._WORKLIST_CACHE
        try:
            pr._NAV_CACHE, pr._WORKLIST_CACHE = _make_mocks(10000, 100)
            task = asyncio.create_task(
                _run_topbar_push_loop(lambda: bus, reader, interval_s=0.001, initial_delay_s=0.0)
            )
            ok = await _wait_for(lambda: len(bus.published) >= 1)
        finally:
            await _cancel(task)
            pr._NAV_CACHE = orig_nav
            pr._WORKLIST_CACHE = orig_wl

        assert ok, "loop never published"
        first = bus.published[0]
        assert first["event"] == "topbar"
        assert "total_nav_cents" in first
        assert "halt_count" in first
        assert "worklist_sig" in first

    @pytest.mark.asyncio
    async def test_does_not_publish_when_unchanged(self) -> None:
        """Idle state → no repeat publishes after the first."""
        bus = _FakeBus()
        reader = _FakeReader()
        import sibyl.monitoring.portal_routes as pr

        orig_nav, orig_wl = pr._NAV_CACHE, pr._WORKLIST_CACHE
        try:
            pr._NAV_CACHE, pr._WORKLIST_CACHE = _make_mocks(10000, 100)
            task = asyncio.create_task(
                _run_topbar_push_loop(lambda: bus, reader, interval_s=0.002, initial_delay_s=0.0)
            )
            await _wait_for(lambda: len(bus.published) >= 1)
            await asyncio.sleep(0.02)  # let the loop spin several more times
        finally:
            await _cancel(task)
            pr._NAV_CACHE = orig_nav
            pr._WORKLIST_CACHE = orig_wl

        # No state change → exactly one publish
        assert len(bus.published) == 1

    @pytest.mark.asyncio
    async def test_publishes_again_when_nav_changes(self) -> None:
        bus = _FakeBus()
        reader = _FakeReader()
        import sibyl.monitoring.portal_routes as pr

        orig_nav, orig_wl = pr._NAV_CACHE, pr._WORKLIST_CACHE
        nav_value = [10000]

        def _get_nav(_key):
            return {"total_nav_cents": nav_value[0], "day_pnl_cents": 0}

        try:
            mock_nav = MagicMock()
            mock_nav.get.side_effect = _get_nav
            mock_wl = MagicMock()
            mock_wl.get.return_value = {"n_items": 0, "items": []}
            pr._NAV_CACHE = mock_nav
            pr._WORKLIST_CACHE = mock_wl

            task = asyncio.create_task(
                _run_topbar_push_loop(lambda: bus, reader, interval_s=0.002, initial_delay_s=0.0)
            )
            await _wait_for(lambda: len(bus.published) >= 1)
            nav_value[0] = 10001  # mutate NAV
            ok = await _wait_for(lambda: len(bus.published) >= 2)
        finally:
            await _cancel(task)
            pr._NAV_CACHE = orig_nav
            pr._WORKLIST_CACHE = orig_wl

        assert ok, "second publish never arrived after NAV changed"
        assert bus.published[0]["total_nav_cents"] == 10000
        assert bus.published[1]["total_nav_cents"] == 10001

    @pytest.mark.asyncio
    async def test_survives_iteration_error(self) -> None:
        """A compute failure in one iteration must not kill the loop."""
        bus = _FakeBus()
        reader = _FakeReader()
        import sibyl.monitoring.portal_routes as pr

        orig_nav, orig_wl = pr._NAV_CACHE, pr._WORKLIST_CACHE
        call_count = [0]
        orig_compute = _compute_topbar_snapshot

        def _flaky(r):
            call_count[0] += 1
            if call_count[0] == 1:
                raise RuntimeError("transient failure")
            return orig_compute(r)

        try:
            pr._NAV_CACHE, pr._WORKLIST_CACHE = _make_mocks(0, 0)
            import sibyl.monitoring.ops_dashboard as dash

            orig_fn = dash._compute_topbar_snapshot
            dash._compute_topbar_snapshot = _flaky
            try:
                task = asyncio.create_task(
                    _run_topbar_push_loop(
                        lambda: bus, reader, interval_s=0.002, initial_delay_s=0.0
                    )
                )
                survived = await _wait_for(lambda: len(bus.published) >= 1, timeout=2.0)
            finally:
                dash._compute_topbar_snapshot = orig_fn
                await _cancel(task)
        finally:
            pr._NAV_CACHE = orig_nav
            pr._WORKLIST_CACHE = orig_wl

        assert survived, "loop died after compute raised"

    @pytest.mark.asyncio
    async def test_cancels_cleanly(self) -> None:
        bus = _FakeBus()
        reader = _FakeReader()
        import sibyl.monitoring.portal_routes as pr

        orig_nav, orig_wl = pr._NAV_CACHE, pr._WORKLIST_CACHE
        try:
            pr._NAV_CACHE, pr._WORKLIST_CACHE = _make_mocks(0, 0)
            task = asyncio.create_task(
                _run_topbar_push_loop(lambda: bus, reader, interval_s=30.0, initial_delay_s=0.0)
            )
            await _wait_for(lambda: len(bus.published) >= 1)
            await _cancel(task)
        finally:
            pr._NAV_CACHE = orig_nav
            pr._WORKLIST_CACHE = orig_wl

        assert task.cancelled()


# ---------------------------------------------------------------------------
# Off-loop dispatch test (review finding W3-T3)
# ---------------------------------------------------------------------------


class TestTopbarPushOffLoop:
    """Assert that _run_topbar_push_loop dispatches the blocking compute
    through asyncio.to_thread, not inline on the event loop.

    Strategy: patch asyncio.to_thread in the ops_dashboard module namespace
    with an AsyncMock that returns a fixed snapshot dict.  Run one loop
    iteration and assert to_thread was called with _compute_topbar_snapshot
    as its first positional argument.  This is the most direct assertion of
    the fix — it is NOT brittle on the snapshot value, only on the dispatch
    path, which is the property we care about.
    """

    @pytest.mark.asyncio
    async def test_compute_dispatched_via_to_thread(self) -> None:
        """One loop iteration must dispatch compute through asyncio.to_thread."""
        import sibyl.monitoring.ops_dashboard as dash

        bus = _FakeBus()
        reader = _FakeReader()

        fixed_snap = {
            "total_nav_cents": 12345,
            "day_pnl_cents": 0,
            "halt_count": 0,
            "worklist_sig": "0:",
        }

        # Replace asyncio.to_thread in the ops_dashboard module so we can
        # intercept the call without replacing the real asyncio.to_thread
        # globally (which would break other concurrent asyncio usage).
        mock_to_thread = AsyncMock(return_value=fixed_snap)
        with patch.object(dash.asyncio, "to_thread", mock_to_thread):
            task = asyncio.create_task(
                _run_topbar_push_loop(lambda: bus, reader, interval_s=30.0, initial_delay_s=0.0)
            )
            # Wait until the bus receives the publish from our fixed snap
            ok = await _wait_for(lambda: len(bus.published) >= 1, timeout=2.0)
            await _cancel(task)

        assert ok, "loop never published — to_thread mock may not have been called"
        # Assert to_thread was called with _compute_topbar_snapshot as the func arg
        assert mock_to_thread.called, "asyncio.to_thread was never awaited"
        call_args = mock_to_thread.call_args
        assert call_args is not None
        func_arg = call_args.args[0] if call_args.args else call_args[0][0]
        assert func_arg is dash._compute_topbar_snapshot, (
            f"Expected to_thread(dash._compute_topbar_snapshot, ...) but got "
            f"to_thread({func_arg!r}, ...)"
        )
        # Sanity: the published event contains the fixed snap fields
        assert bus.published[0]["total_nav_cents"] == 12345


class _UnreadableRiskReader(_FakeReader):
    def read_paper_states(
        self, *, venues: tuple[str, ...] = ("paper",), missing: bool = False
    ) -> list[Any]:
        raise OSError("book states unreadable")


class TestUnreadHaltsArePushedUnknown:
    """INC, round 2 (MUST 4): a halt set that could not be read pushes ``halt_count: None``
    (the topbar's amber "?"), never 0, the confirmed-empty "—". The client side is pinned in
    tests/unit/monitoring/test_live_page_incidents.py (the real portal.js, run in node);
    the push's halts/active judgement (#2582 fold-1) in test_halts_active_fails_closed.py."""

    def test_an_unread_risk_state_pushes_an_unknown_halt_count(self) -> None:
        import sibyl.monitoring.portal_routes as pr

        orig_nav, orig_wl = pr._NAV_CACHE, pr._WORKLIST_CACHE
        try:
            mock_nav = MagicMock()
            mock_nav.get.return_value = {"total_nav_cents": 0, "day_pnl_cents": 0}
            mock_wl = MagicMock()
            mock_wl.get.return_value = {"n_items": 0, "items": []}
            pr._NAV_CACHE, pr._WORKLIST_CACHE = mock_nav, mock_wl
            unread = _compute_topbar_snapshot(_UnreadableRiskReader())
            read = _compute_topbar_snapshot(_FakeReader())
        finally:
            pr._NAV_CACHE, pr._WORKLIST_CACHE = orig_nav, orig_wl
        assert unread is not None and unread["halt_count"] is None
        assert read is not None and read["halt_count"] == 0  # the control: a read, 0 halts
