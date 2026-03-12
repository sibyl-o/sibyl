"""Tests for execution timing analytics."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from sibyl.execution.execution_timing import ExecutionTimingAnalyzer, LiquidityProfile


class TestLiquidityProfile:
    def test_from_empty(self):
        prof = LiquidityProfile.empty()
        assert len(prof.hourly_volume) == 24
        assert all(v == 0.0 for v in prof.hourly_volume)
        assert len(prof.hourly_fill_rate) == 24
        assert len(prof.hourly_spread) == 24

    def test_normalized(self):
        prof = LiquidityProfile(
            hourly_volume=[1.0] * 12 + [3.0] * 12,
            hourly_fill_rate=[0.5] * 24,
            hourly_spread=[10.0] * 24,
        )
        normed = prof.normalized()
        assert abs(sum(normed.hourly_volume) - 24.0) < 1e-6

    def test_normalized_zero_volume(self):
        prof = LiquidityProfile.empty()
        normed = prof.normalized()
        assert all(v == 0.0 for v in normed.hourly_volume)

    def test_best_hour(self):
        vols = [0.0] * 24
        vols[14] = 100.0
        prof = LiquidityProfile(
            hourly_volume=vols,
            hourly_fill_rate=[0.5] * 24,
            hourly_spread=[10.0] * 24,
        )
        assert prof.best_hour() == 14


class TestExecutionTimingAnalyzer:
    def test_record_and_query(self):
        ana = ExecutionTimingAnalyzer()
        for _ in range(100):
            ana.record_fill(
                contract_type="crypto",
                hour=14,
                day_of_week=1,
                fill_rate=0.95,
                spread_bps=5.0,
                volume=1000.0,
            )
        for _ in range(10):
            ana.record_fill(
                contract_type="crypto",
                hour=3,
                day_of_week=1,
                fill_rate=0.4,
                spread_bps=30.0,
                volume=50.0,
            )
        profile = ana.get_profile("crypto")
        assert profile.hourly_volume[14] > profile.hourly_volume[3]

    def test_optimal_window_defers_illiquid(self):
        ana = ExecutionTimingAnalyzer(max_deferral_hours=6)
        for _ in range(100):
            ana.record_fill(
                contract_type="crypto",
                hour=8,
                day_of_week=1,
                fill_rate=0.95,
                spread_bps=5.0,
                volume=1000.0,
            )
        delay = ana.optimal_delay_hours(
            contract_type="crypto",
            current_hour=3,
            current_dow=1,
            is_time_critical=False,
        )
        assert delay > 0  # should defer from hour 3 to hour 8 (5h away)

    def test_time_critical_no_defer(self):
        ana = ExecutionTimingAnalyzer(max_deferral_hours=6)
        delay = ana.optimal_delay_hours(
            contract_type="crypto",
            current_hour=3,
            current_dow=1,
            is_time_critical=True,
        )
        assert delay == 0

    def test_already_in_liquid_window(self):
        ana = ExecutionTimingAnalyzer()
        for _ in range(100):
            ana.record_fill(
                contract_type="crypto",
                hour=14,
                day_of_week=1,
                fill_rate=0.95,
                spread_bps=5.0,
                volume=1000.0,
            )
        delay = ana.optimal_delay_hours(
            contract_type="crypto",
            current_hour=14,
            current_dow=1,
            is_time_critical=False,
        )
        assert delay == 0

    def test_unknown_contract_type_returns_zero(self):
        ana = ExecutionTimingAnalyzer()
        delay = ana.optimal_delay_hours(
            contract_type="unknown",
            current_hour=3,
            current_dow=1,
            is_time_critical=False,
        )
        assert delay == 0

    def test_empty_profile(self):
        ana = ExecutionTimingAnalyzer()
        profile = ana.get_profile("crypto")
        assert all(v == 0.0 for v in profile.hourly_volume)

    def test_save_load_roundtrip(self):
        ana = ExecutionTimingAnalyzer()
        for h in range(24):
            ana.record_fill(
                contract_type="crypto",
                hour=h,
                day_of_week=1,
                fill_rate=0.5 + h * 0.01,
                spread_bps=10.0,
                volume=float(h + 1) * 100,
            )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "timing.json"
            ana.save(str(path))
            loaded = ExecutionTimingAnalyzer.load(str(path))
        profile = loaded.get_profile("crypto")
        assert profile.hourly_volume[23] > profile.hourly_volume[0]

    def test_multiple_contract_types(self):
        ana = ExecutionTimingAnalyzer()
        ana.record_fill(
            "crypto", hour=14, day_of_week=1, fill_rate=0.9, spread_bps=5.0, volume=1000.0
        )
        ana.record_fill("nfl", hour=20, day_of_week=0, fill_rate=0.8, spread_bps=8.0, volume=500.0)
        crypto_prof = ana.get_profile("crypto")
        nfl_prof = ana.get_profile("nfl")
        assert crypto_prof.hourly_volume[14] > 0
        assert nfl_prof.hourly_volume[20] > 0
        assert crypto_prof.hourly_volume[20] == 0.0
