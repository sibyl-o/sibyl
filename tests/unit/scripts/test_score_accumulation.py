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


def _ohlcv(rising: bool = True, n: int = 120):
    """Synthetic OHLCV frame; closes near the high when rising."""
    import numpy as np
    import pandas as pd

    idx = pd.date_range("2026-01-01", periods=n, freq="D")
    base = np.linspace(100.0, 120.0, n) if rising else np.linspace(120.0, 100.0, n)
    return pd.DataFrame(
        {
            "Open": base,
            "High": base + 1.0,
            "Low": base - 1.0,
            # Close near High on accumulation days → positive money-flow multiplier.
            "Close": base + (0.9 if rising else -0.9),
            "Volume": np.full(n, 1_000_000.0),
            "Adj Close": base,
        },
        index=idx,
    )


def _batched(tickers, rising_map=None):
    """Build a group_by='ticker' MultiIndex frame like yf.download returns."""
    import pandas as pd

    rising_map = rising_map or {}
    return pd.concat({t: _ohlcv(rising=rising_map.get(t, True)) for t in tickers}, axis=1)


class TestComputeAdFromFrame:
    def test_rising_close_is_positive(self, score_accumulation):
        ad = score_accumulation._compute_ad_from_frame(_ohlcv(rising=True))
        assert ad is not None and ad > 0

    def test_falling_close_is_negative(self, score_accumulation):
        ad = score_accumulation._compute_ad_from_frame(_ohlcv(rising=False))
        assert ad is not None and ad < 0

    def test_too_few_rows_returns_none(self, score_accumulation):
        assert score_accumulation._compute_ad_from_frame(_ohlcv(n=3)) is None

    def test_none_frame_returns_none(self, score_accumulation):
        assert score_accumulation._compute_ad_from_frame(None) is None


class TestExtractFrame:
    def test_pulls_one_ticker_from_multiindex(self, score_accumulation):
        raw = _batched(["AAPL", "MSFT"])
        sub = score_accumulation._extract_frame(raw, "AAPL")
        assert sub is not None and {"High", "Low", "Close", "Volume"}.issubset(sub.columns)

    def test_missing_ticker_returns_none(self, score_accumulation):
        raw = _batched(["AAPL", "MSFT"])
        assert score_accumulation._extract_frame(raw, "ZZZZ") is None


class TestDownloadBatch:
    def test_downloads_in_one_call_not_per_ticker(self, score_accumulation, monkeypatch):
        """The whole point of the fix: N tickers, not N HTTP calls."""
        import sys
        import types

        calls = {"n": 0, "ticker_args": []}

        def fake_download(tickers, **kw):
            calls["n"] += 1
            calls["ticker_args"].append(tickers)
            return _batched(list(tickers))

        fake_yf = types.ModuleType("yfinance")
        fake_yf.download = fake_download  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "yfinance", fake_yf)

        tickers = ["AAPL", "MSFT", "NVDA"]  # < _CHUNK_SIZE → exactly one batch
        frames = score_accumulation._download_batch(tickers, window_days=90)

        assert calls["n"] == 1, "must batch, not call yf.download per ticker"
        assert calls["ticker_args"][0] == tickers  # passed as a list
        assert set(frames) == set(tickers)
        for t in tickers:
            assert score_accumulation._compute_ad_from_frame(frames[t]) is not None
