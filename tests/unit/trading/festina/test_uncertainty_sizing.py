"""Tests for posterior-uncertainty-aware Festina sizing.

Covers the end-to-end thread: SignalValue.uncertainty -> ConvictionScore.
uncertainty (weight×decay blend) -> ConvictionAllocator effective-composite
shrink. The load-bearing invariant: uncertainty can only SHRINK a position, and
at lambda=0 the allocator is byte-identical to its uncertainty-unaware form.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.trading.festina import (
    ConvictionComposite,
    ConvictionScore,
    FestinaConfig,
    SignalValue,
)
from sibyl.trading.festina.allocator import AllocatorConfig, ConvictionAllocator
from sibyl.trading.festina.sources._file_backed import FileBackedSource

_T = datetime(2026, 4, 18, tzinfo=UTC)


def _score(ticker: str, composite: float, uncertainty: float = 0.0) -> ConvictionScore:
    return ConvictionScore(
        ticker=ticker,
        composite=composite,
        by_source={},
        acceleration=0.0,
        missing_sources=(),
        n_sources=1,
        timestamp=_T,
        uncertainty=uncertainty,
    )


class TestSignalValueGuard:
    def test_default_uncertainty_is_zero(self):
        sv = SignalValue(magnitude=0.5, decay=1.0, acceleration=0.0, source="x", observed_at=_T)
        assert sv.uncertainty == 0.0

    def test_negative_uncertainty_rejected(self):
        with pytest.raises(ValueError, match="uncertainty must be >= 0"):
            SignalValue(
                magnitude=0.5,
                decay=1.0,
                acceleration=0.0,
                source="x",
                observed_at=_T,
                uncertainty=-0.1,
            )

    def test_nan_uncertainty_rejected(self):
        with pytest.raises(ValueError, match="uncertainty must be finite"):
            SignalValue(
                magnitude=0.5,
                decay=1.0,
                acceleration=0.0,
                source="x",
                observed_at=_T,
                uncertainty=float("nan"),
            )


class TestCompositeUncertaintyBlend:
    def test_uncertainty_blended_like_magnitude(self):
        # 3 equal-weight sources (min_sources=3), decay=1.0 so the blend is the
        # plain mean of the per-source uncertainties: mean(0.3, 0.6, 0.9) = 0.6.
        config = FestinaConfig(weights={"a": 1.0, "b": 1.0, "c": 1.0}, min_sources=3)
        composite = ConvictionComposite(config)
        signals = {
            src: {
                "X": SignalValue(
                    magnitude=0.5,
                    decay=1.0,
                    acceleration=0.0,
                    source=src,
                    observed_at=_T,
                    uncertainty=u,
                )
            }
            for src, u in (("a", 0.3), ("b", 0.6), ("c", 0.9))
        }
        scores = composite.score(signals, now=_T)
        assert "X" in scores
        assert scores["X"].uncertainty == pytest.approx(0.6)
        # composite still computed normally
        assert scores["X"].composite == pytest.approx(0.5)

    def test_decay_dampens_uncertainty(self):
        # A half-decayed source contributes half its uncertainty.
        config = FestinaConfig(weights={"a": 1.0, "b": 1.0, "c": 1.0}, min_sources=3)
        composite = ConvictionComposite(config)
        signals = {
            "a": {"X": SignalValue(0.5, 1.0, 0.0, "a", _T, uncertainty=0.6)},
            "b": {"X": SignalValue(0.5, 0.5, 0.0, "b", _T, uncertainty=0.6)},
            "c": {"X": SignalValue(0.5, 1.0, 0.0, "c", _T, uncertainty=0.6)},
        }
        scores = composite.score(signals, now=_T)
        # (1/3)(0.6·1.0) + (1/3)(0.6·0.5) + (1/3)(0.6·1.0) = 0.5
        assert scores["X"].uncertainty == pytest.approx(0.5)

    def test_to_dict_round_trips_uncertainty(self):
        s = _score("AAPL", 0.7, uncertainty=0.25)
        assert s.to_dict()["uncertainty"] == 0.25

    def test_uncertainty_defaults_zero_when_no_source_supplies(self):
        config = FestinaConfig(weights={"a": 1.0, "b": 1.0, "c": 1.0}, min_sources=3)
        composite = ConvictionComposite(config)
        signals = {src: {"X": SignalValue(0.5, 1.0, 0.0, src, _T)} for src in ("a", "b", "c")}
        scores = composite.score(signals, now=_T)
        assert scores["X"].uncertainty == 0.0


class TestEffectiveComposite:
    def test_lambda_zero_is_identity(self):
        alloc = ConvictionAllocator(AllocatorConfig(uncertainty_penalty_lambda=0.0))
        assert alloc._effective_composite(_score("X", 0.8, uncertainty=5.0)) == 0.8

    def test_shrinks_with_uncertainty(self):
        alloc = ConvictionAllocator(AllocatorConfig(uncertainty_penalty_lambda=2.0))
        # 0.8 / (1 + 2·0.5) = 0.8 / 2 = 0.4
        assert alloc._effective_composite(_score("X", 0.8, uncertainty=0.5)) == pytest.approx(0.4)

    def test_factor_never_grows(self):
        alloc = ConvictionAllocator(AllocatorConfig(uncertainty_penalty_lambda=3.0))
        s = _score("X", 0.6, uncertainty=1.0)
        assert alloc._effective_composite(s) <= 0.6

    def test_negative_lambda_rejected(self):
        with pytest.raises(ValueError, match="uncertainty_penalty_lambda must be >= 0"):
            AllocatorConfig(uncertainty_penalty_lambda=-1.0)


class TestAllocatorInvariant:
    def test_lambda_zero_byte_identical_to_uncertainty_free(self):
        # Same composites; one set carries uncertainty, the other does not.
        # At lambda=0 the allocations must match exactly.
        with_unc = {
            "AAPL": _score("AAPL", 0.8, uncertainty=3.0),
            "MSFT": _score("MSFT", 0.5, uncertainty=1.0),
            "XOM": _score("XOM", 0.35, uncertainty=0.0),
        }
        without = {
            "AAPL": _score("AAPL", 0.8),
            "MSFT": _score("MSFT", 0.5),
            "XOM": _score("XOM", 0.35),
        }
        cfg = AllocatorConfig(max_position=0.5, gross_exposure=1.0, uncertainty_penalty_lambda=0.0)
        a = ConvictionAllocator(cfg).allocate(with_unc)
        b = ConvictionAllocator(cfg).allocate(without)
        assert a.weights == b.weights

    def test_uncertain_name_never_sized_above_certain_twin(self):
        # Two names, identical composite, different uncertainty. With a binding
        # max_position cap (forces both in), the uncertain one gets <= the
        # certain one.
        scores = {
            "SURE": _score("SURE", 0.5, uncertainty=0.0),
            "IFFY": _score("IFFY", 0.5, uncertainty=1.0),
        }
        cfg = AllocatorConfig(
            max_position=0.6,
            gross_exposure=1.0,
            min_conviction=0.1,
            uncertainty_penalty_lambda=1.0,
        )
        result = ConvictionAllocator(cfg).allocate(scores)
        assert result.weights.get("SURE", 0.0) >= result.weights.get("IFFY", 0.0)
        # And the uncertain name is genuinely down-weighted, not merely tied.
        assert result.weights.get("IFFY", 0.0) < result.weights.get("SURE", 0.0)

    def test_high_uncertainty_can_drop_below_min_conviction(self):
        # composite 0.35 with uncertainty 2.0 at lambda=1 -> eff 0.35/3 ≈ 0.117,
        # below a 0.3 min_conviction floor → excluded.
        scores = {"X": _score("X", 0.35, uncertainty=2.0)}
        cfg = AllocatorConfig(min_conviction=0.3, uncertainty_penalty_lambda=1.0)
        result = ConvictionAllocator(cfg).allocate(scores)
        assert "X" not in result.weights
        assert result.excluded.get("X") == "below_min_conviction"


class _StubSource(FileBackedSource):
    name = "stub"
    halflife_days = 7.0


class TestFileBackedUncertainty:
    def _write(self, path: Path, payload: dict) -> None:
        path.write_text(json.dumps(payload))

    def test_reads_uncertainty_map(self, tmp_path):
        art = tmp_path / "scores.json"
        self._write(
            art,
            {
                "as_of": _T.isoformat(),
                "source": "stub",
                "scores": {"AAPL": 1.0, "MSFT": 0.5},
                "uncertainty": {"AAPL": 0.2, "MSFT": 0.4},
            },
        )
        out = _StubSource(art).fetch(["AAPL", "MSFT"], as_of=_T)
        assert out["AAPL"].uncertainty == pytest.approx(0.2)
        assert out["MSFT"].uncertainty == pytest.approx(0.4)

    def test_scores_only_artifact_unchanged(self, tmp_path):
        # An artifact with no `uncertainty` key keeps uncertainty=0.0 everywhere.
        art = tmp_path / "scores.json"
        self._write(
            art,
            {
                "as_of": _T.isoformat(),
                "source": "stub",
                "scores": {"AAPL": 1.0, "MSFT": 0.5},
            },
        )
        out = _StubSource(art).fetch(["AAPL", "MSFT"], as_of=_T)
        assert all(sv.uncertainty == 0.0 for sv in out.values())

    def test_partial_and_malformed_uncertainty_degrade_to_zero(self, tmp_path):
        art = tmp_path / "scores.json"
        self._write(
            art,
            {
                "as_of": _T.isoformat(),
                "source": "stub",
                "scores": {"AAPL": 1.0, "MSFT": 0.5, "XOM": 0.2},
                "uncertainty": {"AAPL": 0.2, "MSFT": "oops", "XOM": -3.0},
            },
        )
        out = _StubSource(art).fetch(["AAPL", "MSFT", "XOM"], as_of=_T)
        assert out["AAPL"].uncertainty == pytest.approx(0.2)
        assert out["MSFT"].uncertainty == 0.0  # non-numeric -> 0
        assert out["XOM"].uncertainty == 0.0  # negative -> 0
