"""Unit tests for the per-section handler-error counter (audit R-P2-4).

Two surfaces under test:
  1. ``resolve_section`` — URL prefix → section name lookup.
  2. ``HandlerErrorCounter`` — process-local counter with rolling-window
     reads, color-coded snapshot output, and the singleton accessor.
"""

from __future__ import annotations

import pytest

from sibyl.monitoring.handler_error_counter import (
    KNOWN_SECTIONS,
    HandlerErrorCounter,
    _color_for,
    get_counter,
    resolve_section,
)

# ---------------------------------------------------------------------------
# resolve_section — URL prefix routing
# ---------------------------------------------------------------------------


class TestResolveSection:
    """Each prefix in ``_SECTION_PREFIXES`` must map to its declared
    section, including the catch-all and the unknown-path fallback."""

    @pytest.mark.parametrize(
        "path,expected",
        [
            ("/api/portal/halts/active", "live"),
            ("/api/portal/units/failed", "live"),
            ("/api/portal/risk-gates", "live"),
            ("/api/portal/handler-errors", "live"),
            ("/api/portal/festina/details", "festina"),
            ("/api/festina/revalidations", "festina"),
            ("/api/portal/strategies/why-not-firing", "strategies"),
            ("/api/portal/risk/series", "risk"),
            ("/api/portal/models/health", "models"),
            ("/api/portal/markets/overview", "markets"),
            ("/api/data-freshness", "markets"),
            ("/api/audit-trail", "audit"),
            ("/api/portal/chatops/queue", "chatops"),
            ("/api/portal/opportunities/snapshot", "sports"),
            ("/api/portal/alpha-funnel", "alpha-health"),
            ("/api/portal/grafana-embeds", "synthesis"),
        ],
    )
    def test_known_paths_resolve(self, path: str, expected: str) -> None:
        assert resolve_section(path) == expected

    def test_catch_all_for_unmapped_portal_path(self) -> None:
        # Catch-all `/api/portal/` prefix takes anything not claimed by a
        # more specific entry.
        assert resolve_section("/api/portal/some-new-route-no-prefix-yet") == "other"

    def test_unknown_for_non_portal_paths(self) -> None:
        # Static assets, page routes, /metrics, and any other non-/api/portal/
        # path resolves to "unknown" so the dashboard widget can filter
        # them out.
        assert resolve_section("/static/css/portal.css") == "unknown"
        assert resolve_section("/portal/live") == "unknown"
        assert resolve_section("/metrics") == "unknown"
        assert resolve_section("/") == "unknown"

    def test_known_sections_constant_matches_prefix_table(self) -> None:
        # Spot-check the derived constant — every section that appears in
        # the table is in KNOWN_SECTIONS, and the constant is the unique-
        # sorted set.
        for section in (
            "live",
            "festina",
            "strategies",
            "risk",
            "models",
            "markets",
            "audit",
            "chatops",
            "sports",
            "alpha-health",
            "synthesis",
            "other",
        ):
            assert section in KNOWN_SECTIONS


# ---------------------------------------------------------------------------
# HandlerErrorCounter — bump + window read + snapshot
# ---------------------------------------------------------------------------


class TestHandlerErrorCounter:
    """Counter contract: bump is O(1), errors_in_window respects the
    cutoff, snapshot returns stable shape with all known sections."""

    def test_empty_counter_returns_zero(self) -> None:
        c = HandlerErrorCounter()
        assert c.errors_in_window("live") == 0

    def test_single_bump_visible_in_window(self) -> None:
        c = HandlerErrorCounter()
        c.bump("live")
        assert c.errors_in_window("live") == 1

    def test_bumps_isolated_per_section(self) -> None:
        c = HandlerErrorCounter()
        c.bump("live")
        c.bump("live")
        c.bump("risk")
        assert c.errors_in_window("live") == 2
        assert c.errors_in_window("risk") == 1
        assert c.errors_in_window("audit") == 0

    def test_window_filters_old_entries(self, monkeypatch) -> None:
        """Entries older than ``window_s`` are excluded from the count."""
        c = HandlerErrorCounter()
        # Use monkeypatch on time.time to seed a known timeline.
        timeline = [1000.0, 1100.0, 1200.0]
        idx = [0]

        def fake_time() -> float:
            return timeline[idx[0]]

        monkeypatch.setattr(
            "sibyl.monitoring.handler_error_counter.time.time",
            fake_time,
        )
        # Bump at t=1000.
        c.bump("live")
        # Advance to t=1100 and bump again.
        idx[0] = 1
        c.bump("live")
        # Read at t=1200 with window=50s: only the t=1100 bump qualifies.
        idx[0] = 2
        assert c.errors_in_window("live", window_s=50.0) == 0
        # Wider window includes both.
        assert c.errors_in_window("live", window_s=300.0) == 2

    def test_snapshot_shape(self) -> None:
        """Snapshot returns a list of dicts with the expected keys, one
        per known section even when zero, plus the color bucket."""
        c = HandlerErrorCounter()
        c.bump("risk")
        c.bump("risk")
        rows = c.snapshot()
        # Every known section appears.
        sections = {r["section"] for r in rows}
        for known in KNOWN_SECTIONS:
            assert known in sections
        # Each row has the right keys and types.
        for row in rows:
            assert set(row.keys()) >= {"section", "errors_5m", "errors_1h", "color"}
            assert isinstance(row["errors_5m"], int)
            assert isinstance(row["errors_1h"], int)
            assert row["color"] in ("green", "yellow", "red")
        risk_row = next(r for r in rows if r["section"] == "risk")
        assert risk_row["errors_1h"] == 2
        assert risk_row["color"] == "green"

    def test_snapshot_includes_unknown_when_bumped(self) -> None:
        """If a path slipped past the prefix table and bumped 'unknown',
        snapshot must include it so an operator can investigate."""
        c = HandlerErrorCounter()
        c.bump("unknown")
        rows = c.snapshot()
        sections = {r["section"] for r in rows}
        assert "unknown" in sections


# ---------------------------------------------------------------------------
# Color thresholds — the operator's at-a-glance signal
# ---------------------------------------------------------------------------


class TestColorThresholds:
    @pytest.mark.parametrize(
        "errors_1h,expected",
        [
            (0, "green"),
            (4, "green"),
            (5, "yellow"),
            (19, "yellow"),
            (20, "red"),
            (200, "red"),
        ],
    )
    def test_color_for(self, errors_1h: int, expected: str) -> None:
        assert _color_for(errors_1h) == expected


# ---------------------------------------------------------------------------
# Singleton accessor — same instance across calls
# ---------------------------------------------------------------------------


class TestSingleton:
    def test_get_counter_returns_same_instance(self) -> None:
        a = get_counter()
        b = get_counter()
        assert a is b

    def test_singleton_persists_bumps_across_calls(self) -> None:
        # Don't pollute the singleton across the test suite: snapshot the
        # current count, bump, verify, then leave it (since other tests
        # don't depend on a clean singleton).
        c = get_counter()
        before = c.errors_in_window("audit")
        c.bump("audit")
        after = c.errors_in_window("audit")
        assert after == before + 1
