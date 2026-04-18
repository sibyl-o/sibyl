"""Tests for shared FileBackedSource + AccumulationSource adapter.

EquitiesV7Source already exercises most FileBackedSource logic (see
test_equities_v7_source.py). This file adds targeted coverage for
(a) the shared behavior not visible through EquitiesV7Source alone,
and (b) AccumulationSource protocol adherence.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.trading.festina_sources import SignalSource
from sibyl.trading.festina_sources._file_backed import (
    FileBackedSource,
    _mean_and_sigma,
    _min_max_to_signed,
)
from sibyl.trading.festina_sources.accumulation_source import AccumulationSource
from sibyl.trading.festina_sources.equities_v7_source import EquitiesV7Source

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


def _write_artifact(path: Path, scores: dict[str, float], as_of: datetime = NOW) -> None:
    path.write_text(json.dumps({"as_of": as_of.isoformat(), "scores": scores}))


class TestHelperFunctions:
    def test_min_max_empty_input(self):
        assert _min_max_to_signed({}) == {}

    def test_min_max_single_ticker_is_zero(self):
        # A single ticker has no range, so min-max collapses to 0.
        assert _min_max_to_signed({"A": 5.0}) == {"A": 0.0}

    def test_mean_and_sigma_empty(self):
        assert _mean_and_sigma([]) == (0.0, 1.0)

    def test_mean_and_sigma_single_value(self):
        # n=1 cannot estimate variance; sigma falls back to 1.0.
        mean, sigma = _mean_and_sigma([3.5])
        assert mean == pytest.approx(3.5)
        assert sigma == 1.0

    def test_mean_and_sigma_floors_tiny_sigma(self):
        # All values equal → variance 0 → sigma would be 0 → we floor it
        # so downstream division doesn't explode.
        mean, sigma = _mean_and_sigma([2.0, 2.0, 2.0])
        assert mean == pytest.approx(2.0)
        assert sigma >= 1e-9


class TestAccumulationSource:
    def test_satisfies_signal_source_protocol(self, tmp_path):
        adapter = AccumulationSource(tmp_path / "any.json")
        assert isinstance(adapter, SignalSource)

    def test_name_is_accumulation(self, tmp_path):
        assert AccumulationSource(tmp_path / "x.json").name == "accumulation"

    def test_halflife_is_shorter_than_factor_model(self, tmp_path):
        # A/D decays faster than Equities v7 because flow is short-horizon.
        accum = AccumulationSource(tmp_path / "x.json")
        v7 = EquitiesV7Source(tmp_path / "x.json")
        assert accum.halflife_days < v7.halflife_days

    def test_halflife_is_fourteen_days(self, tmp_path):
        # 14d means a week-old reading decays to 2^(-0.5) ≈ 0.71 — still
        # informative for the weekly cadence. Locked to a specific value
        # because tuning this changes cross-source weight behavior.
        assert AccumulationSource(tmp_path / "x.json").halflife_days == pytest.approx(14.0)

    def test_fetch_end_to_end(self, tmp_path):
        # Smoke test: the shared fetch logic works against an AccumulationSource
        # without needing adapter-specific setup.
        path = tmp_path / "accum.json"
        _write_artifact(path, {"AAPL": 2.0, "MSFT": 0.0, "XOM": -1.0})
        adapter = AccumulationSource(path)
        result = adapter.fetch(["AAPL", "MSFT", "XOM"], as_of=NOW)
        assert result["AAPL"].magnitude == pytest.approx(1.0)
        assert result["XOM"].magnitude == pytest.approx(-1.0)
        for sv in result.values():
            assert sv.source == "accumulation"


class TestSubclassContractEnforcement:
    def test_missing_name_raises_at_class_creation(self):
        with pytest.raises(TypeError, match="name: str"):

            class _BadSource(FileBackedSource):
                halflife_days = 7.0  # name missing

    def test_missing_halflife_raises_at_class_creation(self):
        with pytest.raises(TypeError, match="halflife_days: float"):

            class _BadSource(FileBackedSource):
                name = "bad"  # halflife_days missing

    def test_negative_halflife_raises_at_class_creation(self):
        with pytest.raises(ValueError, match="halflife_days"):

            class _BadSource(FileBackedSource):
                name = "bad"
                halflife_days = -1.0

    def test_bool_halflife_rejected(self):
        # Python lets bool pass float checks; explicit guard rejects it.
        with pytest.raises(TypeError, match="halflife_days: float"):

            class _BadSource(FileBackedSource):
                name = "bad"
                halflife_days = True  # type: ignore[assignment]


class TestCustomNormalizationHook:
    def test_subclass_can_override_normalize(self, tmp_path):
        # A subclass that reports raw scores unchanged (no normalization)
        # should get its override honored by the shared fetch().
        class _PassthroughSource(FileBackedSource):
            name = "passthrough"
            halflife_days = 7.0

            def _normalize(self, raw_scores):
                return dict(raw_scores)  # no transformation

        path = tmp_path / "raw.json"
        _write_artifact(path, {"A": 0.3, "B": -0.7})
        adapter = _PassthroughSource(path)
        result = adapter.fetch(["A", "B"], as_of=NOW)
        assert result["A"].magnitude == pytest.approx(0.3)
        assert result["B"].magnitude == pytest.approx(-0.7)


class TestBaseClassEdges:
    def test_missing_artifact_warns_with_source_name(self, tmp_path, caplog):
        import logging

        path = tmp_path / "nope.json"
        accum = AccumulationSource(path)
        with caplog.at_level(logging.WARNING):
            accum.fetch(["A"], as_of=NOW)
        # Warning should name the adapter, not just "file not found",
        # so operators can tell which source is missing in a multi-source run.
        assert any("accumulation" in rec.message for rec in caplog.records)

    def test_malformed_json_returns_empty_and_warns(self, tmp_path, caplog):
        # Regression for C4: an invalid JSON artifact used to raise
        # JSONDecodeError uncaught into run_pipeline, tearing down the
        # weekly run. Now logs a warning and returns {} — the composite's
        # min_sources guard handles the gap.
        import logging

        path = tmp_path / "bad.json"
        path.write_text("{ this is not valid json")
        adapter = AccumulationSource(path)
        with caplog.at_level(logging.WARNING):
            result = adapter.fetch(["A"], as_of=NOW)
        assert result == {}
        assert any("malformed" in rec.message.lower() for rec in caplog.records)

    def test_missing_scores_key_returns_empty_and_warns(self, tmp_path, caplog):
        # Regression for C4: an artifact without a "scores" key would raise
        # KeyError uncaught. Now handled as a malformed artifact.
        import logging

        path = tmp_path / "no_scores.json"
        path.write_text('{"as_of": "2026-04-18T12:00:00+00:00"}')
        adapter = AccumulationSource(path)
        with caplog.at_level(logging.WARNING):
            result = adapter.fetch(["A"], as_of=NOW)
        assert result == {}
        assert any("malformed" in rec.message.lower() for rec in caplog.records)

    def test_missing_as_of_key_returns_empty_and_warns(self, tmp_path, caplog):
        import logging

        path = tmp_path / "no_as_of.json"
        path.write_text('{"scores": {"A": 1.0}}')
        adapter = AccumulationSource(path)
        with caplog.at_level(logging.WARNING):
            result = adapter.fetch(["A"], as_of=NOW)
        assert result == {}
        assert any("malformed" in rec.message.lower() for rec in caplog.records)

    def test_invalid_as_of_format_returns_empty_and_warns(self, tmp_path, caplog):
        import logging

        path = tmp_path / "bad_date.json"
        path.write_text('{"as_of": "not-a-date", "scores": {"A": 1.0}}')
        adapter = AccumulationSource(path)
        with caplog.at_level(logging.WARNING):
            result = adapter.fetch(["A"], as_of=NOW)
        assert result == {}
        assert any("malformed" in rec.message.lower() for rec in caplog.records)

    def test_acceleration_uses_same_previous_path_semantics(self, tmp_path):
        # Confirm accumulation acceleration behaves like v7 (shared impl).
        curr = tmp_path / "curr.json"
        prev = tmp_path / "prev.json"
        _write_artifact(curr, {"A": 2.0, "B": 0.0, "C": -2.0})
        _write_artifact(prev, {"A": -2.0, "B": 0.1, "C": 2.0})
        adapter = AccumulationSource(curr, previous_predictions_path=prev)
        result = adapter.fetch(["A", "B", "C"], as_of=NOW)
        # A went from -1 to +1 → strong positive z-score.
        # C went from +1 to -1 → strong negative z-score.
        assert result["A"].acceleration > 0.5
        assert result["C"].acceleration < -0.5

    def test_stale_artifact_decay(self, tmp_path):
        path = tmp_path / "accum.json"
        stale = NOW - timedelta(days=14)  # one AccumulationSource halflife
        _write_artifact(path, {"A": 1.0, "B": 0.0}, as_of=stale)
        adapter = AccumulationSource(path)
        result = adapter.fetch(["A"], as_of=NOW)
        assert result["A"].decay == pytest.approx(0.5, abs=1e-6)
