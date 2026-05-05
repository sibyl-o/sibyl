"""Tests for auto_deprecate_underperformers."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.learning.auto_deprecate import (
    DEFAULT_MAX_DEPRECATIONS_PER_RUN,
    DEFAULT_MIN_TRADES,
    DEFAULT_NEG_PNL_THRESHOLD_CENTS,
    DeprecationOutcome,
    auto_deprecate_underperformers,
)
from sibyl.learning.lessons import Lesson


@pytest.fixture
def mocks() -> tuple[MagicMock, MagicMock]:
    """Return (attribution, store) mocks. Configure each test individually."""
    attr = MagicMock()
    store = MagicMock()
    store.list_recent.return_value = []
    store.write.side_effect = lambda **kwargs: 9000  # default new lesson id
    return attr, store


def _attr_row(*, lesson_id: int, n_trades: int, sum_pnl_cents: int) -> dict:
    return {
        "lesson_id": lesson_id,
        "n_trades": n_trades,
        "sum_pnl_cents": sum_pnl_cents,
        "win_rate": 0.5,
    }


# ── basic deprecation flow ────────────────────────────────────────────


class TestBasicDeprecation:
    def test_deprecates_underperformer(self, mocks) -> None:
        attr, store = mocks
        # 50 trades, mean -150¢ → below default -100¢ threshold.
        attr.pnl_by_lesson.return_value = [
            _attr_row(lesson_id=42, n_trades=50, sum_pnl_cents=-7500),
        ]
        report = auto_deprecate_underperformers(attribution=attr, store=store)
        assert report.n_deprecated == 1
        assert report.deprecated[0].old_lesson_id == 42
        assert report.deprecated[0].mean_pnl_cents == -150.0
        # Both write + supersede were called.
        store.write.assert_called_once()
        store.supersede.assert_called_once_with(old_id=42, new_id=9000)

    def test_skips_below_min_trades(self, mocks) -> None:
        attr, store = mocks
        # Only 10 trades — below default min_trades=30 even with bad PnL.
        attr.pnl_by_lesson.return_value = [
            _attr_row(lesson_id=42, n_trades=10, sum_pnl_cents=-5000),
        ]
        report = auto_deprecate_underperformers(attribution=attr, store=store)
        assert report.n_deprecated == 0
        store.write.assert_not_called()

    def test_skips_above_threshold(self, mocks) -> None:
        attr, store = mocks
        # 50 trades, mean -50¢ → above (less negative than) -100¢ threshold.
        attr.pnl_by_lesson.return_value = [
            _attr_row(lesson_id=42, n_trades=50, sum_pnl_cents=-2500),
        ]
        report = auto_deprecate_underperformers(attribution=attr, store=store)
        assert report.n_deprecated == 0

    def test_positive_pnl_never_deprecates(self, mocks) -> None:
        attr, store = mocks
        attr.pnl_by_lesson.return_value = [
            _attr_row(lesson_id=42, n_trades=100, sum_pnl_cents=10000),
        ]
        report = auto_deprecate_underperformers(attribution=attr, store=store)
        assert report.n_deprecated == 0


# ── caps + idempotency ────────────────────────────────────────────────


class TestCaps:
    def test_max_deprecations_cap(self, mocks) -> None:
        attr, store = mocks
        attr.pnl_by_lesson.return_value = [
            _attr_row(lesson_id=i, n_trades=50, sum_pnl_cents=-7500) for i in range(20)
        ]
        # Cap at 3 — only the first 3 should land.
        report = auto_deprecate_underperformers(attribution=attr, store=store, max_deprecations=3)
        assert report.n_deprecated == 3

    def test_skips_already_superseded(self, mocks) -> None:
        attr, store = mocks
        attr.pnl_by_lesson.return_value = [
            _attr_row(lesson_id=42, n_trades=50, sum_pnl_cents=-7500),
        ]
        # Pretend lesson 42 is already superseded.
        store.list_recent.return_value = [
            Lesson(
                id=42,
                created_at=datetime.now(UTC),
                source="auto:test",
                kind="manual",
                summary="x",
                detail={},
                superseded_by=999,
            ),
        ]
        report = auto_deprecate_underperformers(attribution=attr, store=store)
        assert report.n_deprecated == 0
        assert report.n_skipped_already_superseded == 1
        store.write.assert_not_called()


# ── error handling ────────────────────────────────────────────────────


class TestErrorHandling:
    def test_write_failure_does_not_abort(self, mocks) -> None:
        attr, store = mocks
        # Two underperformers; first store.write raises, second succeeds.
        attr.pnl_by_lesson.return_value = [
            _attr_row(lesson_id=1, n_trades=50, sum_pnl_cents=-7500),
            _attr_row(lesson_id=2, n_trades=50, sum_pnl_cents=-7500),
        ]
        store.write.side_effect = [RuntimeError("db down"), 9000]
        report = auto_deprecate_underperformers(attribution=attr, store=store)
        # First failed; second succeeded.
        assert report.n_deprecated == 1
        assert report.deprecated[0].old_lesson_id == 2


# ── kwarg propagation ─────────────────────────────────────────────────


class TestArgPropagation:
    def test_domain_and_since_passed_to_attribution(self, mocks) -> None:
        attr, store = mocks
        attr.pnl_by_lesson.return_value = []
        ts = datetime(2026, 5, 1, tzinfo=UTC)
        auto_deprecate_underperformers(attribution=attr, store=store, domain="crypto", since=ts)
        attr.pnl_by_lesson.assert_called_once_with(domain="crypto", since=ts)

    def test_custom_thresholds(self, mocks) -> None:
        attr, store = mocks
        # 20 trades, mean -50¢ — both below custom min_trades=10 and
        # custom threshold=-30 → should fire.
        attr.pnl_by_lesson.return_value = [
            _attr_row(lesson_id=42, n_trades=20, sum_pnl_cents=-1000),
        ]
        report = auto_deprecate_underperformers(
            attribution=attr,
            store=store,
            min_trades=10,
            neg_threshold_cents=-30,
        )
        assert report.n_deprecated == 1


# ── module constants ──────────────────────────────────────────────────


class TestModuleConstants:
    def test_defaults_are_conservative(self) -> None:
        assert DEFAULT_MIN_TRADES >= 20
        assert DEFAULT_NEG_PNL_THRESHOLD_CENTS < 0
        assert DEFAULT_MAX_DEPRECATIONS_PER_RUN <= 10


# ── DeprecationOutcome serialization ──────────────────────────────────


class TestSerialization:
    def test_to_dict_includes_all_fields(self) -> None:
        out = DeprecationOutcome(
            old_lesson_id=1,
            new_lesson_id=2,
            n_trades=50,
            sum_pnl_cents=-5000,
            mean_pnl_cents=-100.0,
        )
        d = out.to_dict()
        assert d["old_lesson_id"] == 1
        assert d["new_lesson_id"] == 2
        assert d["mean_pnl_cents"] == -100.0
