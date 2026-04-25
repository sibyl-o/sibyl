"""Tests for ``scripts/earnings_transcript_features.py``."""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture
def features_mod():
    path = _SCRIPTS_DIR / "earnings_transcript_features.py"
    spec = importlib.util.spec_from_file_location("earnings_transcript_features", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["earnings_transcript_features"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("earnings_transcript_features", None)


# ----------------------------------------------------------------------
# Fake LLM client (anthropic-shaped)
# ----------------------------------------------------------------------


@dataclass
class _FakeTextBlock:
    text: str
    type: str = "text"


@dataclass
class _FakeResponse:
    content: list[_FakeTextBlock]


@dataclass
class _FakeMessagesProxy:
    response: str
    calls: list[dict] = field(default_factory=list)

    def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs)
        return _FakeResponse(content=[_FakeTextBlock(text=self.response)])


class _FakeClient:
    def __init__(self, response: str) -> None:
        self.messages = _FakeMessagesProxy(response=response)


# ----------------------------------------------------------------------
# Fake transcript fetcher
# ----------------------------------------------------------------------


class _FakeFetcher:
    def __init__(self, transcripts: dict[str, list[Any]], has_creds: bool = True) -> None:
        self._transcripts = transcripts
        self.has_credentials = has_creds
        self.closed = False

    async def fetch_recent(self, ticker: str, since_days: int = 14) -> list[Any]:
        return list(self._transcripts.get(ticker, []))

    async def close(self) -> None:
        self.closed = True


def _make_transcript(features_mod, **overrides: Any) -> Any:
    """Build a Transcript via the module's import (avoids re-importing)."""
    from sibyl.domains.equities.earnings_transcripts import Transcript

    base = dict(
        ticker="AAPL",
        date="2026-04-22",
        quarter=1,
        year=2026,
        title="AAPL Q1 2026",
        text="The CEO said guidance is raised and outlook is rosy.",
        source="finnhub",
    )
    base.update(overrides)
    return Transcript(**base)


# ----------------------------------------------------------------------
# _load_watchlist
# ----------------------------------------------------------------------


class TestLoadWatchlist:
    def test_missing_file_uses_fallback(self, features_mod, tmp_path: Path) -> None:
        tickers, since = features_mod._load_watchlist(tmp_path / "missing.toml")
        assert len(tickers) >= 50
        assert "AAPL" in tickers
        assert since == 14

    def test_loads_from_toml(self, features_mod, tmp_path: Path) -> None:
        cfg = tmp_path / "wl.toml"
        cfg.write_text('since_days = 30\ntickers = ["NVDA", "MSFT"]\n', encoding="utf-8")
        tickers, since = features_mod._load_watchlist(cfg)
        assert tickers == ["NVDA", "MSFT"]
        assert since == 30

    def test_malformed_falls_back(self, features_mod, tmp_path: Path) -> None:
        cfg = tmp_path / "bad.toml"
        cfg.write_text("not = valid = toml = at all\n[[", encoding="utf-8")
        tickers, since = features_mod._load_watchlist(cfg)
        assert "AAPL" in tickers
        assert since == 14


# ----------------------------------------------------------------------
# _normalize_features
# ----------------------------------------------------------------------


class TestNormalizeFeatures:
    def test_full_valid(self, features_mod) -> None:
        out = features_mod._normalize_features(
            {
                "guidance_revision": "raised",
                "tone_shift": "more_optimistic",
                "key_risk_factors": ["fx", "demand"],
                "key_growth_drivers": ["AI", "buybacks"],
            }
        )
        assert out["guidance_revision"] == "raised"
        assert out["tone_shift"] == "more_optimistic"
        assert out["key_risk_factors"] == ["fx", "demand"]
        assert out["key_growth_drivers"] == ["AI", "buybacks"]

    def test_unknown_enum_normalized(self, features_mod) -> None:
        out = features_mod._normalize_features(
            {"guidance_revision": "skyrocketed", "tone_shift": "ecstatic"}
        )
        assert out["guidance_revision"] == "maintained"
        assert out["tone_shift"] == "neutral"

    def test_missing_keys(self, features_mod) -> None:
        out = features_mod._normalize_features({})
        assert out == {
            "guidance_revision": "maintained",
            "tone_shift": "neutral",
            "key_risk_factors": [],
            "key_growth_drivers": [],
        }

    def test_caps_list_at_5(self, features_mod) -> None:
        out = features_mod._normalize_features(
            {"key_risk_factors": ["a", "b", "c", "d", "e", "f", "g"]}
        )
        assert len(out["key_risk_factors"]) == 5

    def test_non_list_replaced_with_empty(self, features_mod) -> None:
        out = features_mod._normalize_features({"key_risk_factors": "not a list"})
        assert out["key_risk_factors"] == []

    def test_none_input(self, features_mod) -> None:
        out = features_mod._normalize_features(None)
        assert out["guidance_revision"] == "maintained"


# ----------------------------------------------------------------------
# run_earnings_features
# ----------------------------------------------------------------------


class TestRunEarningsFeatures:
    def test_no_credentials_writes_placeholder(
        self, features_mod, tmp_path: Path
    ) -> None:
        fetcher = _FakeFetcher({}, has_creds=False)
        paths = features_mod.run_earnings_features(
            output_dir=tmp_path,
            tickers=["AAPL"],
            since_days=14,
            fetcher=fetcher,
        )
        assert len(paths) == 1
        # Placeholder lives under __meta__/
        assert paths[0].parent.name == "__meta__"
        payload = json.loads(paths[0].read_text())
        assert payload["status"] == "empty"
        assert payload["reason"] == "no_api_keys"

    def test_no_transcripts_writes_placeholder(
        self, features_mod, tmp_path: Path
    ) -> None:
        fetcher = _FakeFetcher({"AAPL": [], "MSFT": []}, has_creds=True)
        paths = features_mod.run_earnings_features(
            output_dir=tmp_path,
            tickers=["AAPL", "MSFT"],
            since_days=14,
            fetcher=fetcher,
        )
        assert len(paths) == 1
        payload = json.loads(paths[0].read_text())
        assert payload["status"] == "empty"
        assert payload["reason"] == "no_transcripts_in_window"

    def test_extracts_features_from_transcript(
        self, features_mod, tmp_path: Path
    ) -> None:
        tr = _make_transcript(features_mod, ticker="AAPL", date="2026-04-22")
        fetcher = _FakeFetcher({"AAPL": [tr]}, has_creds=True)
        client = _FakeClient(
            json.dumps(
                {
                    "guidance_revision": "raised",
                    "tone_shift": "more_optimistic",
                    "key_risk_factors": ["fx headwinds", "China demand"],
                    "key_growth_drivers": ["AI services", "Vision Pro"],
                }
            )
        )
        paths = features_mod.run_earnings_features(
            output_dir=tmp_path,
            tickers=["AAPL"],
            since_days=14,
            fetcher=fetcher,
            client=client,
        )
        assert len(paths) == 1
        assert paths[0].name == "AAPL_2026-04-22.json"
        payload = json.loads(paths[0].read_text())
        assert payload["ticker"] == "AAPL"
        assert payload["status"] == "ok"
        assert payload["features"]["guidance_revision"] == "raised"
        assert payload["features"]["tone_shift"] == "more_optimistic"
        assert payload["features"]["key_risk_factors"] == ["fx headwinds", "China demand"]
        assert payload["features"]["key_growth_drivers"] == ["AI services", "Vision Pro"]
        assert payload["source"] == "finnhub"
        # LLM was called exactly once.
        assert len(client.messages.calls) == 1

    def test_metadata_only_transcript_writes_stub(
        self, features_mod, tmp_path: Path
    ) -> None:
        """Empty-text transcripts should still emit a record with default features."""
        tr = _make_transcript(features_mod, ticker="MSFT", date="2026-04-21", text="")
        fetcher = _FakeFetcher({"MSFT": [tr]}, has_creds=True)
        client = _FakeClient("{}")  # should never be called
        paths = features_mod.run_earnings_features(
            output_dir=tmp_path,
            tickers=["MSFT"],
            since_days=14,
            fetcher=fetcher,
            client=client,
        )
        assert len(paths) == 1
        payload = json.loads(paths[0].read_text())
        assert payload["status"] == "metadata_only"
        assert payload["features"]["guidance_revision"] == "maintained"
        # No LLM call for metadata-only.
        assert len(client.messages.calls) == 0

    def test_invalid_llm_response_normalizes(
        self, features_mod, tmp_path: Path
    ) -> None:
        tr = _make_transcript(features_mod, ticker="NVDA", date="2026-04-20")
        fetcher = _FakeFetcher({"NVDA": [tr]}, has_creds=True)
        # Garbage JSON — run_batch parses returns parsed=None.
        client = _FakeClient("not json at all")
        paths = features_mod.run_earnings_features(
            output_dir=tmp_path,
            tickers=["NVDA"],
            since_days=14,
            fetcher=fetcher,
            client=client,
        )
        assert len(paths) == 1
        payload = json.loads(paths[0].read_text())
        assert payload["status"] == "parse_error"
        # Defaults populated.
        assert payload["features"]["guidance_revision"] == "maintained"
        assert payload["features"]["tone_shift"] == "neutral"
        assert payload["features"]["key_risk_factors"] == []

    def test_unknown_enum_value_normalized(
        self, features_mod, tmp_path: Path
    ) -> None:
        tr = _make_transcript(features_mod, ticker="AMZN", date="2026-04-19")
        fetcher = _FakeFetcher({"AMZN": [tr]}, has_creds=True)
        client = _FakeClient(
            json.dumps(
                {
                    "guidance_revision": "going to the moon",
                    "tone_shift": "spicy",
                    "key_risk_factors": [],
                    "key_growth_drivers": [],
                }
            )
        )
        paths = features_mod.run_earnings_features(
            output_dir=tmp_path,
            tickers=["AMZN"],
            since_days=14,
            fetcher=fetcher,
            client=client,
        )
        payload = json.loads(paths[0].read_text())
        assert payload["features"]["guidance_revision"] == "maintained"
        assert payload["features"]["tone_shift"] == "neutral"

    def test_multiple_tickers(self, features_mod, tmp_path: Path) -> None:
        trs = {
            "AAPL": [_make_transcript(features_mod, ticker="AAPL", date="2026-04-22")],
            "MSFT": [_make_transcript(features_mod, ticker="MSFT", date="2026-04-23",
                                      text="Strong cloud demand drove the quarter.")],
        }
        fetcher = _FakeFetcher(trs, has_creds=True)
        client = _FakeClient(
            json.dumps(
                {
                    "guidance_revision": "maintained",
                    "tone_shift": "neutral",
                    "key_risk_factors": ["macro"],
                    "key_growth_drivers": ["cloud"],
                }
            )
        )
        paths = features_mod.run_earnings_features(
            output_dir=tmp_path,
            tickers=["AAPL", "MSFT"],
            since_days=30,
            fetcher=fetcher,
            client=client,
        )
        assert len(paths) == 2
        names = sorted(p.name for p in paths)
        assert names == ["AAPL_2026-04-22.json", "MSFT_2026-04-23.json"]

    def test_truncates_long_text(self, features_mod, tmp_path: Path) -> None:
        long_text = "x" * 50_000 + " RAISED outlook ENDING."
        tr = _make_transcript(features_mod, ticker="AAPL",
                              date="2026-04-22", text=long_text)
        fetcher = _FakeFetcher({"AAPL": [tr]}, has_creds=True)
        client = _FakeClient(
            json.dumps(
                {
                    "guidance_revision": "raised",
                    "tone_shift": "neutral",
                    "key_risk_factors": [],
                    "key_growth_drivers": [],
                }
            )
        )
        paths = features_mod.run_earnings_features(
            output_dir=tmp_path,
            tickers=["AAPL"],
            since_days=14,
            max_chars_per_transcript=1_000,
            fetcher=fetcher,
            client=client,
        )
        assert len(paths) == 1
        # The prompt that hit the LLM should have <= 1_000 chars of body.
        prompt = client.messages.calls[0]["messages"][0]["content"]
        assert "RAISED outlook ENDING." in prompt  # tail kept
        # Body section between "---\n" markers should be at most 1_000+
        # some prompt overhead — guard with a generous upper bound.
        assert len(prompt) < 5_000


# ----------------------------------------------------------------------
# _truncate / _write_record
# ----------------------------------------------------------------------


class TestTruncate:
    def test_short_unchanged(self, features_mod) -> None:
        assert features_mod._truncate("short", 100) == "short"

    def test_keeps_tail(self, features_mod) -> None:
        s = "abcdefghij"
        assert features_mod._truncate(s, 4) == "ghij"
