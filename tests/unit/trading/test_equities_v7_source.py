"""Tests for EquitiesV7Source Festina adapter."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.trading.festina_sources import SignalSource
from sibyl.trading.festina_sources.equities_v7_source import EquitiesV7Source

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


def _write_artifact(path: Path, scores: dict[str, float], as_of: datetime = NOW) -> None:
    path.write_text(
        json.dumps(
            {
                "as_of": as_of.isoformat(),
                "trained_at": (as_of - timedelta(days=27)).isoformat(),
                "model_version": "equities_v7",
                "scores": scores,
            }
        )
    )


class TestProtocolAdherence:
    def test_source_satisfies_signal_source_protocol(self, tmp_path):
        adapter = EquitiesV7Source(tmp_path / "nonexistent.json")
        assert isinstance(adapter, SignalSource)

    def test_name_is_equities_v7(self, tmp_path):
        assert EquitiesV7Source(tmp_path / "x.json").name == "equities_v7"

    def test_halflife_is_long_enough_for_weekly_cadence(self, tmp_path):
        # A 30-day halflife means a weekly-scored model still has decay ~0.85
        # after 7 days — fine for cross-sectional factor signals.
        assert EquitiesV7Source(tmp_path / "x.json").halflife_days >= 14.0


class TestFetchBasics:
    def test_missing_file_returns_empty(self, tmp_path, caplog):
        import logging

        adapter = EquitiesV7Source(tmp_path / "missing.json")
        with caplog.at_level(logging.WARNING):
            result = adapter.fetch(["AAPL"], as_of=NOW)
        assert result == {}
        assert any("not found" in rec.message for rec in caplog.records)

    def test_empty_scores_returns_empty(self, tmp_path):
        path = tmp_path / "preds.json"
        _write_artifact(path, {})
        adapter = EquitiesV7Source(path)
        assert adapter.fetch(["AAPL"], as_of=NOW) == {}

    def test_filters_to_requested_tickers(self, tmp_path):
        path = tmp_path / "preds.json"
        _write_artifact(path, {"AAPL": 1.0, "MSFT": 0.5, "XOM": -0.3})
        adapter = EquitiesV7Source(path)
        result = adapter.fetch(["AAPL", "MSFT"], as_of=NOW)
        assert set(result) == {"AAPL", "MSFT"}


class TestNormalization:
    def test_top_of_universe_hits_plus_one(self, tmp_path):
        path = tmp_path / "preds.json"
        _write_artifact(path, {"HI": 2.5, "MID": 1.0, "LOW": -0.5})
        adapter = EquitiesV7Source(path)
        result = adapter.fetch(["HI", "MID", "LOW"], as_of=NOW)
        assert result["HI"].magnitude == pytest.approx(1.0)
        assert result["LOW"].magnitude == pytest.approx(-1.0)

    def test_middle_of_universe_is_zero_when_symmetric(self, tmp_path):
        # -1, 0, +1 → min-max normalizes 0 to 0.5 → signed 0.0.
        path = tmp_path / "preds.json"
        _write_artifact(path, {"A": -1.0, "B": 0.0, "C": 1.0})
        adapter = EquitiesV7Source(path)
        result = adapter.fetch(["A", "B", "C"], as_of=NOW)
        assert result["B"].magnitude == pytest.approx(0.0, abs=1e-9)

    def test_constant_scores_give_zero_magnitude(self, tmp_path):
        # All tickers tied → min-max has no signal → magnitude 0 for everyone.
        path = tmp_path / "preds.json"
        _write_artifact(path, {"A": 0.5, "B": 0.5, "C": 0.5})
        adapter = EquitiesV7Source(path)
        result = adapter.fetch(["A", "B", "C"], as_of=NOW)
        for t in ("A", "B", "C"):
            assert result[t].magnitude == pytest.approx(0.0)

    def test_filtering_does_not_distort_normalization(self, tmp_path):
        # Normalization spans the full artifact universe so a requested subset
        # preserves the relative position of each ticker. This matters because
        # Festina's universe may be larger than the tickers a single briefing
        # touches.
        path = tmp_path / "preds.json"
        _write_artifact(path, {"TOP": 10.0, "MID": 0.0, "BOTTOM": -10.0})
        adapter = EquitiesV7Source(path)
        result_full = adapter.fetch(["TOP", "MID", "BOTTOM"], as_of=NOW)
        result_sub = adapter.fetch(["MID"], as_of=NOW)
        assert result_sub["MID"].magnitude == pytest.approx(result_full["MID"].magnitude)


class TestAcceleration:
    def test_no_previous_file_gives_zero_acceleration(self, tmp_path):
        path = tmp_path / "preds.json"
        _write_artifact(path, {"A": 1.0, "B": 0.5})
        adapter = EquitiesV7Source(path)
        result = adapter.fetch(["A", "B"], as_of=NOW)
        assert result["A"].acceleration == 0.0
        assert result["B"].acceleration == 0.0

    def test_ticker_absent_from_previous_gives_zero_acceleration(self, tmp_path):
        curr = tmp_path / "curr.json"
        prev = tmp_path / "prev.json"
        _write_artifact(curr, {"A": 1.0, "B": 0.5, "NEW": 0.0})
        _write_artifact(prev, {"A": 0.8, "B": 0.5})  # NEW is not in prev
        adapter = EquitiesV7Source(curr, previous_predictions_path=prev)
        result = adapter.fetch(["A", "B", "NEW"], as_of=NOW)
        assert result["NEW"].acceleration == 0.0

    def test_acceleration_is_zscored(self, tmp_path):
        # Build a universe where ticker A moves up +2 (normalized) while
        # others drift ~0. A's acceleration should be the positive z-score.
        curr = tmp_path / "curr.json"
        prev = tmp_path / "prev.json"
        _write_artifact(curr, {"A": 1.0, "B": 0.1, "C": 0.0, "D": -0.1, "E": -1.0})
        _write_artifact(prev, {"A": -1.0, "B": 0.11, "C": 0.0, "D": -0.09, "E": 1.0})
        adapter = EquitiesV7Source(curr, previous_predictions_path=prev)
        result = adapter.fetch(["A", "B", "C", "D", "E"], as_of=NOW)
        # A went from most-bearish to most-bullish → large positive accel.
        # E went from most-bullish to most-bearish → large negative accel.
        # B/C/D drifted ~0 → small magnitude accel.
        assert result["A"].acceleration > 1.0
        assert result["E"].acceleration < -1.0
        assert abs(result["C"].acceleration) < 0.5

    def test_single_overlap_collapses_to_zero(self, tmp_path):
        # With a single overlapping ticker, that ticker's delta IS the mean,
        # so z-score = (delta - mean) / sigma = 0. This is correct behavior:
        # one observation tells you nothing about whether a delta is unusual.
        curr = tmp_path / "curr.json"
        prev = tmp_path / "prev.json"
        _write_artifact(curr, {"A": 1.0, "B": 0.5, "C": -1.0})
        _write_artifact(prev, {"A": -1.0, "X": 0.0, "Y": 1.0})  # only A overlaps
        adapter = EquitiesV7Source(curr, previous_predictions_path=prev)
        result = adapter.fetch(["A", "B"], as_of=NOW)
        assert result["A"].acceleration == pytest.approx(0.0, abs=1e-9)


class TestDecay:
    def test_fresh_predictions_have_full_decay(self, tmp_path):
        path = tmp_path / "preds.json"
        _write_artifact(path, {"A": 1.0, "B": 0.0}, as_of=NOW)
        adapter = EquitiesV7Source(path)
        result = adapter.fetch(["A"], as_of=NOW)
        assert result["A"].decay == pytest.approx(1.0)

    def test_stale_predictions_decay_exponentially(self, tmp_path):
        path = tmp_path / "preds.json"
        stale_as_of = NOW - timedelta(days=30)  # exactly one halflife
        _write_artifact(path, {"A": 1.0, "B": 0.0}, as_of=stale_as_of)
        adapter = EquitiesV7Source(path)
        result = adapter.fetch(["A"], as_of=NOW)
        assert result["A"].decay == pytest.approx(0.5, abs=1e-6)


class TestSignalValueIntegrity:
    def test_every_produced_signalvalue_is_tz_aware(self, tmp_path):
        path = tmp_path / "preds.json"
        _write_artifact(path, {"A": 1.0, "B": 0.0})
        adapter = EquitiesV7Source(path)
        result = adapter.fetch(["A", "B"], as_of=NOW)
        for sv in result.values():
            assert sv.observed_at.tzinfo is not None

    def test_source_field_matches_adapter_name(self, tmp_path):
        path = tmp_path / "preds.json"
        _write_artifact(path, {"A": 1.0, "B": 0.0})
        adapter = EquitiesV7Source(path)
        result = adapter.fetch(["A"], as_of=NOW)
        assert result["A"].source == "equities_v7"
