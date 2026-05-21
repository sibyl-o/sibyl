"""Tests for the accumulation A/D producer (#52)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "score_accumulation.py"


@pytest.fixture(scope="module")
def score_accumulation():
    spec = importlib.util.spec_from_file_location("score_accumulation", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["score_accumulation"] = module
    spec.loader.exec_module(module)
    return module


class TestLoadUniverse:
    def test_missing_file_returns_empty(self, score_accumulation, tmp_path):
        assert score_accumulation._load_universe(tmp_path / "nope.txt") == []

    def test_skips_blanks_and_comments(self, score_accumulation, tmp_path):
        f = tmp_path / "u.txt"
        f.write_text("# header\n\nAAPL\n  msft  \n# inline\nNVDA\n")
        assert score_accumulation._load_universe(f) == ["AAPL", "MSFT", "NVDA"]


class TestStubScores:
    def test_deterministic_per_ticker(self, score_accumulation):
        a = score_accumulation._stub_scores(["AAPL", "MSFT"])
        b = score_accumulation._stub_scores(["AAPL", "MSFT"])
        assert a == b, "same ticker list must produce identical scores"

    def test_score_per_ticker(self, score_accumulation):
        scores = score_accumulation._stub_scores(["AAPL", "MSFT", "NVDA"])
        assert set(scores.keys()) == {"AAPL", "MSFT", "NVDA"}
        for value in scores.values():
            # Range matches the ~$5B triangular distribution in _stub_scores
            assert -5e9 <= value <= 5e9


class TestWriteArtifact:
    def test_payload_shape_matches_filebackedsource(self, score_accumulation, tmp_path):
        # AccumulationSource (FileBackedSource subclass) expects exactly
        # these three keys; the adapter raises a KeyError on missing
        # `scores` and silently no-ops on missing `as_of`.
        out = tmp_path / "accumulation.json"
        scores = {"AAPL": 1.5e9, "MSFT": -2.3e9}
        score_accumulation._write_artifact(out, scores)
        payload = json.loads(out.read_text())
        assert payload["source"] == "accumulation"
        assert payload["scores"] == scores
        assert "as_of" in payload

    def test_creates_parent_directory(self, score_accumulation, tmp_path):
        out = tmp_path / "deep" / "festina" / "accumulation.json"
        score_accumulation._write_artifact(out, {"AAPL": 1.0})
        assert out.exists()
