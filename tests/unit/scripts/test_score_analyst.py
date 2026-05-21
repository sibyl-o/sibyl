"""Tests for the analyst revision-momentum producer (#53)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "score_analyst.py"


@pytest.fixture(scope="module")
def score_analyst():
    spec = importlib.util.spec_from_file_location("score_analyst", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["score_analyst"] = module
    spec.loader.exec_module(module)
    return module


class TestRevisionScore:
    def test_positive_revision(self, score_analyst):
        # Month avg $110 vs quarter avg $100 → +10% revision momentum
        s = score_analyst._revision_score(
            {"lastMonthAvgPriceTarget": 110.0, "lastQuarterAvgPriceTarget": 100.0}
        )
        assert s == pytest.approx(0.10)

    def test_negative_revision(self, score_analyst):
        # Targets falling = bearish
        s = score_analyst._revision_score(
            {"lastMonthAvgPriceTarget": 90.0, "lastQuarterAvgPriceTarget": 100.0}
        )
        assert s == pytest.approx(-0.10)

    def test_missing_field_returns_none(self, score_analyst):
        assert score_analyst._revision_score({"lastMonthAvgPriceTarget": 100.0}) is None
        assert score_analyst._revision_score({"lastQuarterAvgPriceTarget": 100.0}) is None
        assert score_analyst._revision_score({}) is None

    def test_zero_quarter_avoids_division_by_zero(self, score_analyst):
        s = score_analyst._revision_score(
            {"lastMonthAvgPriceTarget": 100.0, "lastQuarterAvgPriceTarget": 0.0}
        )
        assert s is None

    def test_extreme_outlier_dropped(self, score_analyst):
        # A 200% jump in a quarter is virtually always a data error
        # (split-adjustment, M&A) — guard rejects it.
        s = score_analyst._revision_score(
            {"lastMonthAvgPriceTarget": 300.0, "lastQuarterAvgPriceTarget": 100.0}
        )
        assert s is None

    def test_null_fields_return_none(self, score_analyst):
        # FMP returns null on thinly-covered names — must not crash.
        s = score_analyst._revision_score(
            {"lastMonthAvgPriceTarget": None, "lastQuarterAvgPriceTarget": 100.0}
        )
        assert s is None


class TestStubScores:
    def test_deterministic(self, score_analyst):
        a = score_analyst._stub_scores(["AAPL", "MSFT"])
        b = score_analyst._stub_scores(["AAPL", "MSFT"])
        assert a == b

    def test_range_bounded(self, score_analyst):
        scores = score_analyst._stub_scores(["AAPL", "MSFT", "NVDA", "GOOG"])
        for v in scores.values():
            assert -0.20 <= v <= 0.20


class TestWriteArtifact:
    def test_payload_shape(self, score_analyst, tmp_path):
        out = tmp_path / "analyst.json"
        score_analyst._write_artifact(out, {"AAPL": 0.05, "MSFT": -0.03})
        d = json.loads(out.read_text())
        assert d["source"] == "analyst"
        assert d["scores"] == {"AAPL": 0.05, "MSFT": -0.03}
        assert "as_of" in d
