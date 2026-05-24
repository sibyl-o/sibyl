"""Tests for `_freshness_state` — the 5-state classifier driving the
dashboard's per-cell freshness badge.

Locks in the 1.5× grace-factor behavior introduced after the 2026-05-24
visual audit. Pre-grace, the same boundary at `age == threshold` made
every daily source flash red at the next midnight even when ingest ran
on cadence; ~17 cells lit red across markets+live pages every day
under normal operation.
"""

from __future__ import annotations

import pytest

from sibyl.monitoring.ops_dashboard import STALE_GRACE_FACTOR, _freshness_state

# Daily-cadence example (84600s threshold). All ages expressed as a
# multiple of `threshold_s` so the cases stay readable regardless of the
# absolute number.
THRESHOLD = 86400  # 24h, e.g. a daily UW ingest
WARN_THRESHOLD = int(THRESHOLD * 0.75)  # 18h — matches read_data_freshness


class TestFreshnessStateGraceFactor:
    """Grace factor must change `stale` boundary without moving `warn`."""

    def test_warn_band_unchanged_at_0_9x_threshold(self) -> None:
        # 22h on a daily source: above warn (18h), below stale boundary.
        result = _freshness_state(
            age_s=0.9 * THRESHOLD,
            threshold_s=THRESHOLD,
            warn_threshold_s=WARN_THRESHOLD,
            sidecar=None,
        )
        assert result == "warn"

    def test_fresh_at_0_5x_threshold(self) -> None:
        # 12h on a daily source: well below warn boundary.
        result = _freshness_state(
            age_s=0.5 * THRESHOLD,
            threshold_s=THRESHOLD,
            warn_threshold_s=WARN_THRESHOLD,
            sidecar=None,
        )
        assert result == "fresh"

    def test_just_over_threshold_is_warn_not_stale(self) -> None:
        """Regression: pre-grace this was `stale`; with grace it's `warn`."""
        # 1.2× threshold = 28.8h on a daily source. Used to flash red the
        # moment the next midnight passed; now stays amber within grace.
        result = _freshness_state(
            age_s=1.2 * THRESHOLD,
            threshold_s=THRESHOLD,
            warn_threshold_s=WARN_THRESHOLD,
            sidecar=None,
        )
        assert result == "warn"

    def test_just_under_grace_boundary_is_warn(self) -> None:
        # Right at the edge — 1.49× threshold should still be warn.
        result = _freshness_state(
            age_s=(STALE_GRACE_FACTOR - 0.01) * THRESHOLD,
            threshold_s=THRESHOLD,
            warn_threshold_s=WARN_THRESHOLD,
            sidecar=None,
        )
        assert result == "warn"

    def test_past_grace_boundary_is_stale(self) -> None:
        # 1.6× threshold = 38.4h on a daily source. Real outage territory.
        result = _freshness_state(
            age_s=1.6 * THRESHOLD,
            threshold_s=THRESHOLD,
            warn_threshold_s=WARN_THRESHOLD,
            sidecar=None,
        )
        assert result == "stale"


class TestFreshnessStateWriterEmpty:
    """The writer-empty path must still take precedence within the grace
    band (otherwise a writer that runs at zero rows hides behind grace).
    """

    def test_writer_empty_at_fresh_age(self) -> None:
        result = _freshness_state(
            age_s=0.5 * THRESHOLD,
            threshold_s=THRESHOLD,
            warn_threshold_s=WARN_THRESHOLD,
            sidecar={"tickers_with_signals": 0, "global_records_seen": 0},
        )
        assert result == "writer-empty"

    def test_partial_zero_sidecar_does_not_trip(self) -> None:
        # Only one counter zero; not both. Falls through to time-based.
        result = _freshness_state(
            age_s=0.5 * THRESHOLD,
            threshold_s=THRESHOLD,
            warn_threshold_s=WARN_THRESHOLD,
            sidecar={"tickers_with_signals": 5, "global_records_seen": 0},
        )
        assert result == "fresh"

    def test_stale_age_overrides_writer_empty(self) -> None:
        # Pre-grace this was at the edge; post-grace stale is past 1.5×.
        result = _freshness_state(
            age_s=2.0 * THRESHOLD,
            threshold_s=THRESHOLD,
            warn_threshold_s=WARN_THRESHOLD,
            sidecar={"tickers_with_signals": 0, "global_records_seen": 0},
        )
        # `stale` returned BEFORE the writer-empty check (line 247 < 249).
        assert result == "stale"


@pytest.mark.parametrize(
    "age_multiplier, expected",
    [
        (0.0, "fresh"),
        (0.5, "fresh"),
        (0.74, "fresh"),
        (0.75, "fresh"),  # exactly at warn boundary; `>` not `>=`
        (0.8, "warn"),
        (1.0, "warn"),  # exactly at old stale boundary — now warn
        (1.4, "warn"),
        (1.5, "warn"),  # exactly at grace boundary; `>` not `>=`
        (1.51, "stale"),
        (3.0, "stale"),
    ],
)
def test_freshness_state_boundary_table(age_multiplier: float, expected: str) -> None:
    """Locked boundary table — change in lock-step with the implementation."""
    result = _freshness_state(
        age_s=age_multiplier * THRESHOLD,
        threshold_s=THRESHOLD,
        warn_threshold_s=WARN_THRESHOLD,
        sidecar=None,
    )
    assert result == expected, (
        f"age={age_multiplier}× threshold expected {expected!r}, got {result!r}"
    )
