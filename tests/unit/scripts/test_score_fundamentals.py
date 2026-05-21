"""Tests for the fundamentals value/quality producer (#54)."""

from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "score_fundamentals.py"


@pytest.fixture(scope="module")
def score_fundamentals():
    spec = importlib.util.spec_from_file_location("score_fundamentals", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["score_fundamentals"] = module
    spec.loader.exec_module(module)
    return module


class TestCompositeScore:
    def test_value_and_quality_combine(self, score_fundamentals):
        # FCF yield 5%, ROE 20% → 0.6*0.05 + 0.4*0.20 = 0.11
        s = score_fundamentals._composite_score({"fmp_fcf_yield_ttm": 0.05, "fmp_roe_ttm": 0.20})
        assert s == pytest.approx(0.11)

    def test_negative_fcf_yields_negative(self, score_fundamentals):
        # Cash-burning company with negative FCF yield → negative composite
        s = score_fundamentals._composite_score({"fmp_fcf_yield_ttm": -0.10, "fmp_roe_ttm": 0.05})
        assert s < 0

    def test_nan_fcf_returns_none(self, score_fundamentals):
        # The producer prefers coverage gaps to half-formed scores —
        # cross-sectional min-max in the adapter would be skewed by a
        # half-composite (e.g. all-ROE) value.
        assert (
            score_fundamentals._composite_score(
                {"fmp_fcf_yield_ttm": math.nan, "fmp_roe_ttm": 0.15}
            )
            is None
        )

    def test_nan_roe_returns_none(self, score_fundamentals):
        assert (
            score_fundamentals._composite_score(
                {"fmp_fcf_yield_ttm": 0.05, "fmp_roe_ttm": math.nan}
            )
            is None
        )

    def test_missing_field_returns_none(self, score_fundamentals):
        assert score_fundamentals._composite_score({"fmp_fcf_yield_ttm": 0.05}) is None
        assert score_fundamentals._composite_score({"fmp_roe_ttm": 0.15}) is None
        assert score_fundamentals._composite_score({}) is None

    def test_fallback_to_raw_metrics_ttm(self, score_fundamentals):
        """2026-05-21 gmk-deploy regression: FMP moved freeCashFlowYieldTTM
        and returnOnEquityTTM from /ratios-ttm to /key-metrics-ttm.
        compute_signals still looks in ratios so returns NaN; the
        producer's _resolve_field falls back to features['_raw_metrics_ttm'].
        """
        s = score_fundamentals._composite_score(
            {
                # compute_signals output (now NaN post-FMP-move)
                "fmp_fcf_yield_ttm": math.nan,
                "fmp_roe_ttm": math.nan,
                # Raw key-metrics-ttm dict — the post-move source
                "_raw_metrics_ttm": {
                    "freeCashFlowYieldTTM": 0.05,
                    "returnOnEquityTTM": 0.20,
                },
            }
        )
        assert s == pytest.approx(0.11)

    def test_compute_signals_wins_over_raw(self, score_fundamentals):
        """When compute_signals returns a valid number, that wins over
        the raw metrics dict — preserves the canonical source priority
        for callers that may pre-process the values."""
        s = score_fundamentals._composite_score(
            {
                "fmp_fcf_yield_ttm": 0.05,
                "fmp_roe_ttm": 0.20,
                "_raw_metrics_ttm": {
                    "freeCashFlowYieldTTM": 999.0,  # ignored
                    "returnOnEquityTTM": 999.0,
                },
            }
        )
        assert s == pytest.approx(0.11)

    def test_extreme_outlier_dropped(self, score_fundamentals):
        # Composite > 5.0 is a data-quality red flag (post-spinoff cap
        # structure quirks, etc.). Reject rather than poison the
        # cross-sectional normalization.
        s = score_fundamentals._composite_score({"fmp_fcf_yield_ttm": 10.0, "fmp_roe_ttm": 5.0})
        assert s is None


class TestStubScores:
    def test_deterministic(self, score_fundamentals):
        a = score_fundamentals._stub_scores(["AAPL", "MSFT"])
        b = score_fundamentals._stub_scores(["AAPL", "MSFT"])
        assert a == b

    def test_range_bounded(self, score_fundamentals):
        scores = score_fundamentals._stub_scores(["AAPL", "MSFT", "NVDA"])
        for v in scores.values():
            assert -0.05 <= v <= 0.25


class TestWriteArtifact:
    def test_payload_shape(self, score_fundamentals, tmp_path):
        out = tmp_path / "fundamentals.json"
        score_fundamentals._write_artifact(out, {"AAPL": 0.08, "MSFT": 0.12})
        d = json.loads(out.read_text())
        assert d["source"] == "fundamentals"
        assert d["scores"] == {"AAPL": 0.08, "MSFT": 0.12}
        assert "as_of" in d
