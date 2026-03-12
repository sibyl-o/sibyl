"""Tests for CME FedWatch data fetcher."""

from __future__ import annotations

import math
import time

import pytest

from sibyl.domains.economics.data.fedwatch_fetcher import (
    FedWatchData,
    FedWatchFetcher,
    MeetingProbabilities,
)


class TestMeetingProbabilities:
    def test_dataclass_creation(self):
        m = MeetingProbabilities(
            meeting_date="2026-03-19",
            hold_prob=0.35,
            cut_25_prob=0.45,
            cut_50_prob=0.15,
            hike_25_prob=0.05,
            any_cut_prob=0.60,
            current_rate=5.25,
        )
        assert m.meeting_date == "2026-03-19"
        assert m.hold_prob == 0.35
        assert m.any_cut_prob == 0.60


class TestFedWatchData:
    def test_next_meeting_empty(self):
        d = FedWatchData()
        assert d.next_meeting is None

    def test_next_meeting_returns_first(self):
        m1 = MeetingProbabilities("2026-03-19", 0.3, 0.5, 0.15, 0.05, 0.65, 5.25)
        m2 = MeetingProbabilities("2026-05-07", 0.4, 0.4, 0.1, 0.1, 0.50, 5.25)
        d = FedWatchData(meetings=[m1, m2], year_end_expected_cuts=2.5)
        assert d.next_meeting is m1

    def test_features_with_meetings(self):
        m = MeetingProbabilities("2026-03-19", 0.35, 0.45, 0.15, 0.05, 0.60, 5.25)
        d = FedWatchData(meetings=[m], year_end_expected_cuts=2.5)
        f = d.features()
        assert f["fedwatch_hold_prob"] == 0.35
        assert f["fedwatch_cut_prob"] == 0.60
        assert f["fedwatch_year_end_cuts"] == 2.5
        assert math.isnan(f["fedwatch_vs_model_divergence"])

    def test_features_empty(self):
        d = FedWatchData()
        f = d.features()
        assert math.isnan(f["fedwatch_hold_prob"])
        assert math.isnan(f["fedwatch_cut_prob"])
        assert f["fedwatch_year_end_cuts"] == 0.0


class TestFedWatchFetcher:
    @pytest.fixture
    def fetcher(self):
        return FedWatchFetcher(cache_ttl_seconds=60)

    def test_cache_stores_result(self, fetcher):
        m = MeetingProbabilities("2026-03-19", 0.35, 0.45, 0.15, 0.05, 0.60, 5.25)
        data = FedWatchData(meetings=[m], year_end_expected_cuts=2.5)
        fetcher._cache = (time.monotonic(), data)
        cached = fetcher._check_cache()
        assert cached is not None
        assert cached.year_end_expected_cuts == 2.5

    def test_cache_miss(self, fetcher):
        assert fetcher._check_cache() is None

    def test_cache_expiry(self):
        fetcher = FedWatchFetcher(cache_ttl_seconds=0)
        m = MeetingProbabilities("2026-03-19", 0.35, 0.45, 0.15, 0.05, 0.60, 5.25)
        data = FedWatchData(meetings=[m], year_end_expected_cuts=2.5)
        fetcher._cache = (time.monotonic(), data)
        time.sleep(0.01)
        assert fetcher._check_cache() is None

    def test_clear_cache(self, fetcher):
        m = MeetingProbabilities("2026-03-19", 0.35, 0.45, 0.15, 0.05, 0.60, 5.25)
        data = FedWatchData(meetings=[m])
        fetcher._cache = (time.monotonic(), data)
        fetcher.clear_cache()
        assert fetcher._check_cache() is None

    def test_get_features_no_network(self, fetcher):
        # Without network/cache, returns NaN features
        f = fetcher.get_features()
        assert math.isnan(f["fedwatch_hold_prob"])
        assert math.isnan(f["fedwatch_cut_prob"])


class TestFromManual:
    def test_basic(self):
        data = FedWatchFetcher.from_manual(
            hold_prob=0.35,
            cut_prob=0.65,
            year_end_cuts=3.2,
            current_rate=5.25,
        )
        assert data.next_meeting is not None
        assert data.next_meeting.hold_prob == 0.35
        assert data.next_meeting.any_cut_prob == 0.65
        assert data.year_end_expected_cuts == 3.2

    def test_probabilities_sum(self):
        data = FedWatchFetcher.from_manual(hold_prob=0.40, cut_prob=0.60, year_end_cuts=2.0)
        nm = data.next_meeting
        assert nm is not None
        total = nm.hold_prob + nm.cut_25_prob + nm.cut_50_prob + nm.hike_25_prob
        assert abs(total - 1.0) < 0.01


class TestParseFedWatch:
    def test_parse_list_format(self):
        data = [
            {
                "date": "2026-03-19",
                "probabilities": {"hold": 0.35, "cut_25": 0.45, "cut_50": 0.15, "hike_25": 0.05},
            },
        ]
        result = FedWatchFetcher._parse_fedwatch(data)
        assert result is not None
        assert len(result.meetings) == 1
        assert result.meetings[0].hold_prob == 0.35

    def test_parse_dict_with_meetings_key(self):
        data = {
            "meetings": [
                {
                    "meetingDate": "2026-03-19",
                    "probabilities": {"hold": 0.35, "cut_25": 0.45, "cut_50": 0.15},
                },
            ],
        }
        result = FedWatchFetcher._parse_fedwatch(data)
        assert result is not None
        assert len(result.meetings) == 1

    def test_parse_dict_with_data_key(self):
        data = {
            "data": [
                {
                    "date": "2026-03-19",
                    "probabilities": {"unchanged": 0.40, "-25": 0.40, "-50": 0.10, "+25": 0.10},
                },
            ],
        }
        result = FedWatchFetcher._parse_fedwatch(data)
        assert result is not None
        assert result.meetings[0].hold_prob == 0.40

    def test_parse_percentage_normalization(self):
        data = [
            {
                "date": "2026-03-19",
                "probabilities": {"hold": 35, "cut_25": 45, "cut_50": 15, "hike_25": 5},
            },
        ]
        result = FedWatchFetcher._parse_fedwatch(data)
        assert result is not None
        assert abs(result.meetings[0].hold_prob - 0.35) < 0.01

    def test_parse_list_probabilities(self):
        data = [
            {
                "date": "2026-03-19",
                "outcomes": [
                    {"target": "hold", "probability": 0.35},
                    {"target": "cut_25", "probability": 0.45},
                    {"target": "cut_50", "probability": 0.15},
                    {"target": "hike_25", "probability": 0.05},
                ],
            },
        ]
        result = FedWatchFetcher._parse_fedwatch(data)
        assert result is not None
        assert result.meetings[0].hold_prob == 0.35

    def test_parse_empty_list(self):
        assert FedWatchFetcher._parse_fedwatch([]) is None

    def test_parse_empty_dict(self):
        assert FedWatchFetcher._parse_fedwatch({}) is None

    def test_parse_invalid_data(self):
        assert FedWatchFetcher._parse_fedwatch("not valid") is None

    def test_year_end_cuts_computation(self):
        data = [
            {
                "date": "2026-03-19",
                "probabilities": {"hold": 0.3, "cut_25": 0.5, "cut_50": 0.1, "hike_25": 0.1},
            },
            {
                "date": "2026-05-07",
                "probabilities": {"hold": 0.4, "cut_25": 0.4, "cut_50": 0.1, "hike_25": 0.1},
            },
        ]
        result = FedWatchFetcher._parse_fedwatch(data)
        assert result is not None
        # Meeting 1: 0.5*1 + 0.1*2 = 0.7
        # Meeting 2: 0.4*1 + 0.1*2 = 0.6
        # Total = 1.3
        assert abs(result.year_end_expected_cuts - 1.3) < 0.01

    def test_current_rate_from_data(self):
        data = [
            {
                "date": "2026-03-19",
                "currentRate": 4.75,
                "probabilities": {"hold": 0.5, "cut_25": 0.3, "cut_50": 0.1},
            },
        ]
        result = FedWatchFetcher._parse_fedwatch(data)
        assert result is not None
        assert result.meetings[0].current_rate == 4.75
