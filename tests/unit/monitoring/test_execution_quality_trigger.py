"""Tests for execution quality retrain trigger."""

from __future__ import annotations

import pytest

from sibyl.monitoring.execution_quality_trigger import ExecutionQualityTrigger


class TestExecutionQualityTrigger:
    def test_no_trigger_with_good_quality(self):
        trigger = ExecutionQualityTrigger(min_trades=10, edge_capture_threshold=0.3)
        for _ in range(20):
            trigger.record_trade(predicted_edge=10.0, captured_edge=8.0)
        assert not trigger.should_retrain()

    def test_trigger_on_degraded_quality(self):
        trigger = ExecutionQualityTrigger(min_trades=10, edge_capture_threshold=0.3)
        for _ in range(20):
            trigger.record_trade(predicted_edge=10.0, captured_edge=1.0)
        assert trigger.should_retrain()

    def test_no_trigger_insufficient_trades(self):
        trigger = ExecutionQualityTrigger(min_trades=50, edge_capture_threshold=0.3)
        for _ in range(10):
            trigger.record_trade(predicted_edge=10.0, captured_edge=0.0)
        assert not trigger.should_retrain()

    def test_reset_after_retrain(self):
        trigger = ExecutionQualityTrigger(min_trades=10, edge_capture_threshold=0.3)
        for _ in range(20):
            trigger.record_trade(predicted_edge=10.0, captured_edge=1.0)
        assert trigger.should_retrain()
        trigger.reset()
        assert not trigger.should_retrain()

    def test_edge_capture_ratio(self):
        trigger = ExecutionQualityTrigger(min_trades=5)
        trigger.record_trade(predicted_edge=10.0, captured_edge=5.0)
        trigger.record_trade(predicted_edge=10.0, captured_edge=3.0)
        assert abs(trigger.edge_capture_ratio - 0.4) < 1e-6

    def test_zero_predicted_edge_skipped(self):
        trigger = ExecutionQualityTrigger(min_trades=5)
        trigger.record_trade(predicted_edge=0.0, captured_edge=0.0)
        assert trigger.n_trades == 0

    def test_negative_predicted_edge_skipped(self):
        trigger = ExecutionQualityTrigger(min_trades=5)
        trigger.record_trade(predicted_edge=-1.0, captured_edge=0.0)
        assert trigger.n_trades == 0

    def test_n_trades_property(self):
        trigger = ExecutionQualityTrigger()
        assert trigger.n_trades == 0
        trigger.record_trade(predicted_edge=5.0, captured_edge=3.0)
        trigger.record_trade(predicted_edge=5.0, captured_edge=4.0)
        assert trigger.n_trades == 2

    def test_edge_capture_ratio_no_trades(self):
        trigger = ExecutionQualityTrigger()
        assert trigger.edge_capture_ratio == 1.0  # default: assume perfect

    def test_threshold_boundary(self):
        trigger = ExecutionQualityTrigger(min_trades=2, edge_capture_threshold=0.5)
        trigger.record_trade(predicted_edge=10.0, captured_edge=5.0)
        trigger.record_trade(predicted_edge=10.0, captured_edge=5.0)
        # Ratio = 0.5, threshold = 0.5 -> at boundary, should NOT trigger
        assert not trigger.should_retrain()

    def test_just_below_threshold(self):
        trigger = ExecutionQualityTrigger(min_trades=2, edge_capture_threshold=0.5)
        trigger.record_trade(predicted_edge=10.0, captured_edge=4.0)
        trigger.record_trade(predicted_edge=10.0, captured_edge=5.0)
        # Ratio = 0.45, threshold = 0.5 -> below, should trigger
        assert trigger.should_retrain()
