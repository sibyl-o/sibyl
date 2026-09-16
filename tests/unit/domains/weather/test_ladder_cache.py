"""Tests for the weather per-cycle strike-ladder registry (W-c batch seam)."""

from __future__ import annotations

import pytest

from sibyl.domains.weather import ladder_cache


@pytest.fixture(autouse=True)
def _clear_registry():
    ladder_cache.clear()
    yield
    ladder_cache.clear()


class TestRegisterGet:
    def test_register_and_get_sorted_distinct(self):
        ladder_cache.register("NY", "2026-07-17", "daily_high", [90.0, 88.0, 90.0, 92.0])
        assert ladder_cache.get("NY", "2026-07-17", "daily_high") == [88.0, 90.0, 92.0]

    def test_get_unregistered_is_none(self):
        assert ladder_cache.get("NY", "2026-07-17", "daily_high") is None

    def test_register_merges_across_calls(self):
        ladder_cache.register("NY", "2026-07-17", "daily_high", [88.0, 90.0])
        ladder_cache.register("NY", "2026-07-17", "daily_high", [90.0, 92.0])
        assert ladder_cache.get("NY", "2026-07-17", "daily_high") == [88.0, 90.0, 92.0]

    def test_city_is_case_insensitive(self):
        ladder_cache.register("ny", "2026-07-17", "daily_high", [90.0])
        assert ladder_cache.get("NY", "2026-07-17", "daily_high") == [90.0]

    def test_non_ladder_metric_skipped(self):
        ladder_cache.register("NY", "2026-07-17", "precipitation", [0.5, 1.0])
        assert ladder_cache.get("NY", "2026-07-17", "precipitation") is None

    def test_high_and_low_are_separate_ladders(self):
        ladder_cache.register("NY", "2026-07-17", "daily_high", [90.0])
        ladder_cache.register("NY", "2026-07-17", "daily_low", [70.0])
        assert ladder_cache.get("NY", "2026-07-17", "daily_high") == [90.0]
        assert ladder_cache.get("NY", "2026-07-17", "daily_low") == [70.0]

    def test_clear_empties(self):
        ladder_cache.register("NY", "2026-07-17", "daily_high", [90.0])
        ladder_cache.clear()
        assert ladder_cache.get("NY", "2026-07-17", "daily_high") is None
        assert ladder_cache.size() == 0


class TestBuildFromContracts:
    def test_groups_explicit_legacy_thresholds_by_event(self):
        n = ladder_cache.build_from_contracts(
            [
                "KXHIGH-26JUL17-NY-T88",
                "KXHIGH-26JUL17-NY-T90",
                "KXHIGH-26JUL17-NY-T92",
                "KXHIGH-26JUL17-CHI-T91",
            ]
        )
        assert n == 2  # NY high + CHI high
        ny = ladder_cache.get("NY", "2026-07-17", "daily_high")
        assert ny == [88.0, 90.0, 92.0]
        chi = ladder_cache.get("CHI", "2026-07-17", "daily_high")
        assert chi == [91.0]

    def test_clears_previous_cycle(self):
        ladder_cache.register("NY", "2026-06-01", "daily_high", [80.0])
        ladder_cache.build_from_contracts(["KXHIGH-26JUL17-NY-T92"])
        assert ladder_cache.get("NY", "2026-06-01", "daily_high") is None
        assert ladder_cache.get("NY", "2026-07-17", "daily_high") == [92.0]

    def test_skips_unparseable_and_non_weather(self):
        n = ladder_cache.build_from_contracts(
            ["KXBTC-26JUL1518-B60000", "garbage", "KXHIGH-26JUL17-NY-T92"]
        )
        assert n == 1
        assert ladder_cache.get("NY", "2026-07-17", "daily_high") == [92.0]

    def test_empty_input(self):
        assert ladder_cache.build_from_contracts([]) == 0


class TestGeneration:
    def test_clear_bumps_generation(self):
        g0 = ladder_cache.generation()
        ladder_cache.clear()
        assert ladder_cache.generation() == g0 + 1

    def test_build_from_contracts_bumps_generation(self):
        g0 = ladder_cache.generation()
        ladder_cache.build_from_contracts(["KXHIGH-26JUL17-NY-T92"])
        assert ladder_cache.generation() == g0 + 1
