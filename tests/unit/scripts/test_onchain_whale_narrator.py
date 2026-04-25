"""Tests for ``scripts/onchain_whale_narrator.py``."""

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
def narrator_mod():
    path = _SCRIPTS_DIR / "onchain_whale_narrator.py"
    spec = importlib.util.spec_from_file_location("onchain_whale_narrator", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["onchain_whale_narrator"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("onchain_whale_narrator", None)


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
    responses: list[str]
    calls: list[dict] = field(default_factory=list)
    _idx: int = 0

    def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs)
        if self._idx < len(self.responses):
            text = self.responses[self._idx]
        else:
            text = self.responses[-1] if self.responses else "{}"
        self._idx += 1
        return _FakeResponse(content=[_FakeTextBlock(text=text)])


class _FakeClient:
    def __init__(self, responses: list[str]) -> None:
        self.messages = _FakeMessagesProxy(responses=responses)


# ----------------------------------------------------------------------
# Helpers — sample IPC payloads
# ----------------------------------------------------------------------


def _make_signal(
    *,
    leader_size: int = 100_000,
    leader_price_cents: int = 50,
    leader_confidence: float = 0.5,
    leader_name: str = "Whale1",
    leader_rank: int = 5,
    convergence_count: int = 1,
    side: str = "BUY",
    market_title: str = "Will X happen?",
    domain: str = "crypto",
) -> dict[str, Any]:
    return {
        "leader_wallet": "0xabc",
        "leader_name": leader_name,
        "leader_rank": leader_rank,
        "leader_roi": 0.20,
        "leader_bucket": "specialist",
        "token_id": "tok-1",
        "market_title": market_title,
        "side": side,
        "leader_price_cents": leader_price_cents,
        "leader_size": leader_size,
        "current_yes_bid": leader_price_cents - 1,
        "current_yes_ask": leader_price_cents + 1,
        "leader_confidence": leader_confidence,
        "convergence_count": convergence_count,
        "time_to_resolution_hours": 24.0,
        "detected_at": "2026-04-24T00:00:00+00:00",
        "domain": domain,
        "source_exchange": "polymarket",
    }


# ----------------------------------------------------------------------
# helpers under test
# ----------------------------------------------------------------------


class TestMovementUSD:
    def test_basic(self, narrator_mod) -> None:
        sig = _make_signal(leader_size=100_000, leader_price_cents=50)
        # 100k shares * $0.50 = $50k
        assert narrator_mod._movement_usd(sig) == pytest.approx(50_000.0)

    def test_zero(self, narrator_mod) -> None:
        sig = _make_signal(leader_size=0, leader_price_cents=50)
        assert narrator_mod._movement_usd(sig) == 0.0

    def test_missing_keys(self, narrator_mod) -> None:
        assert narrator_mod._movement_usd({}) == 0.0


class TestWalletPct:
    def test_explicit(self, narrator_mod) -> None:
        sig = _make_signal()
        sig["position_pct_of_wallet"] = 0.25
        assert narrator_mod._wallet_pct(sig) == 0.25

    def test_falls_back_to_confidence(self, narrator_mod) -> None:
        sig = _make_signal(leader_confidence=0.7)
        # No explicit pct set
        assert narrator_mod._wallet_pct(sig) == 0.7

    def test_missing(self, narrator_mod) -> None:
        assert narrator_mod._wallet_pct({}) == 0.0


# ----------------------------------------------------------------------
# filter_significant
# ----------------------------------------------------------------------


class TestFilterSignificant:
    def test_filters_below_thresholds(self, narrator_mod) -> None:
        # 10k shares * $0.10 = $1k, well below $1M and 5%.
        small = _make_signal(leader_size=10_000, leader_price_cents=10,
                             leader_confidence=0.01)
        out = narrator_mod.filter_significant({"signals": [small]})
        assert out == []

    def test_keeps_high_usd(self, narrator_mod) -> None:
        big = _make_signal(leader_size=2_000_000, leader_price_cents=60,
                           leader_confidence=0.01)
        out = narrator_mod.filter_significant({"signals": [big]})
        assert len(out) == 1
        assert out[0]["_usd_value"] == pytest.approx(1_200_000.0)

    def test_keeps_high_pct(self, narrator_mod) -> None:
        # Small dollar amount but >5% of wallet.
        sig = _make_signal(leader_size=1_000, leader_price_cents=10,
                           leader_confidence=0.10)
        out = narrator_mod.filter_significant({"signals": [sig]})
        assert len(out) == 1
        assert out[0]["_wallet_pct"] == 0.10

    def test_top_n_truncation(self, narrator_mod) -> None:
        sigs = [
            _make_signal(leader_size=1_500_000, leader_price_cents=70,
                         leader_name=f"W{i}")
            for i in range(15)
        ]
        out = narrator_mod.filter_significant({"signals": sigs}, top_n=5)
        assert len(out) == 5

    def test_sorts_by_usd_desc(self, narrator_mod) -> None:
        a = _make_signal(leader_size=1_500_000, leader_price_cents=50,
                         leader_name="A")
        b = _make_signal(leader_size=3_000_000, leader_price_cents=80,
                         leader_name="B")
        c = _make_signal(leader_size=2_000_000, leader_price_cents=60,
                         leader_name="C")
        out = narrator_mod.filter_significant({"signals": [a, b, c]})
        names = [s["leader_name"] for s in out]
        assert names == ["B", "C", "A"]

    def test_empty_signals(self, narrator_mod) -> None:
        assert narrator_mod.filter_significant({}) == []
        assert narrator_mod.filter_significant({"signals": []}) == []
        assert narrator_mod.filter_significant({"signals": "not a list"}) == []

    def test_skips_non_dict_signals(self, narrator_mod) -> None:
        out = narrator_mod.filter_significant({"signals": [None, "string", 42]})
        assert out == []


# ----------------------------------------------------------------------
# _normalize_narrative
# ----------------------------------------------------------------------


class TestNormalizeNarrative:
    def test_valid(self, narrator_mod) -> None:
        n = narrator_mod._normalize_narrative(
            {"narrative": "Big buy.", "significance": 80, "sentiment": "bullish"}
        )
        assert n == {"narrative": "Big buy.", "significance": 80, "sentiment": "bullish"}

    def test_clamps_significance(self, narrator_mod) -> None:
        assert narrator_mod._normalize_narrative({"significance": 200})["significance"] == 100
        assert narrator_mod._normalize_narrative({"significance": -5})["significance"] == 0

    def test_unknown_sentiment(self, narrator_mod) -> None:
        n = narrator_mod._normalize_narrative({"sentiment": "moony"})
        assert n["sentiment"] == "neutral"

    def test_missing_narrative(self, narrator_mod) -> None:
        n = narrator_mod._normalize_narrative({})
        assert n["narrative"] == "no narrative"
        assert n["significance"] == 0
        assert n["sentiment"] == "neutral"

    def test_none_input(self, narrator_mod) -> None:
        n = narrator_mod._normalize_narrative(None)
        assert n["sentiment"] == "neutral"


# ----------------------------------------------------------------------
# IPC loading
# ----------------------------------------------------------------------


class TestLoadSignals:
    def test_missing_file(self, narrator_mod, tmp_path: Path) -> None:
        out = narrator_mod._load_signals(tmp_path / "nope.json")
        assert out == {"signals": [], "exits": []}

    def test_valid_file(self, narrator_mod, tmp_path: Path) -> None:
        ipc = tmp_path / "leader_signals.json"
        ipc.write_text(json.dumps({"signals": [{"a": 1}]}), encoding="utf-8")
        out = narrator_mod._load_signals(ipc)
        assert out == {"signals": [{"a": 1}]}

    def test_malformed_file(self, narrator_mod, tmp_path: Path) -> None:
        ipc = tmp_path / "leader_signals.json"
        ipc.write_text("not json {", encoding="utf-8")
        out = narrator_mod._load_signals(ipc)
        assert out == {"signals": [], "exits": []}


# ----------------------------------------------------------------------
# run_whale_narrator
# ----------------------------------------------------------------------


class TestRunWhaleNarrator:
    def test_no_movements_writes_placeholder(self, narrator_mod, tmp_path: Path) -> None:
        jsonl, md = narrator_mod.run_whale_narrator(
            ipc_path=tmp_path / "missing.json",
            output_dir=tmp_path,
            payload={"signals": []},
        )
        assert jsonl.exists()
        assert md.exists()
        records = [json.loads(line) for line in jsonl.read_text().splitlines() if line]
        assert records[0]["status"] == "empty"
        assert "No significant movements" in md.read_text()

    def test_below_threshold_writes_placeholder(
        self, narrator_mod, tmp_path: Path
    ) -> None:
        small = _make_signal(leader_size=1_000, leader_price_cents=10,
                             leader_confidence=0.001)
        jsonl, _ = narrator_mod.run_whale_narrator(
            ipc_path=tmp_path / "x",
            output_dir=tmp_path,
            payload={"signals": [small]},
        )
        records = [json.loads(line) for line in jsonl.read_text().splitlines() if line]
        assert records[0]["status"] == "empty"

    def test_narrates_significant_movement(self, narrator_mod, tmp_path: Path) -> None:
        big = _make_signal(
            leader_size=2_000_000,
            leader_price_cents=60,
            leader_name="WhaleZ",
            convergence_count=3,
        )
        client = _FakeClient(
            [
                json.dumps(
                    {
                        "narrative": "WhaleZ is loading up — bullish positioning.",
                        "significance": 78,
                        "sentiment": "bullish",
                    }
                )
            ]
        )
        jsonl, md = narrator_mod.run_whale_narrator(
            ipc_path=tmp_path / "x",
            output_dir=tmp_path,
            payload={"signals": [big]},
            client=client,
        )
        records = [json.loads(line) for line in jsonl.read_text().splitlines() if line]
        assert len(records) == 1
        rec = records[0]
        assert rec["leader_name"] == "WhaleZ"
        assert rec["narrative"].startswith("WhaleZ is loading up")
        assert rec["significance"] == 78
        assert rec["sentiment"] == "bullish"
        assert rec["usd_value"] == pytest.approx(1_200_000.0)
        assert rec["convergence_count"] == 3
        # Markdown summary mentions the leader.
        body = md.read_text()
        assert "WhaleZ" in body
        assert "78/100" in body
        # LLM hit exactly once.
        assert len(client.messages.calls) == 1

    def test_top_n_caps_llm_calls(self, narrator_mod, tmp_path: Path) -> None:
        sigs = [
            _make_signal(
                leader_size=2_000_000,
                leader_price_cents=60,
                leader_name=f"Whale{i}",
            )
            for i in range(20)
        ]
        responses = [
            json.dumps(
                {"narrative": f"narr {i}", "significance": 50 + i,
                 "sentiment": "neutral"}
            )
            for i in range(20)
        ]
        client = _FakeClient(responses)
        jsonl, _ = narrator_mod.run_whale_narrator(
            ipc_path=tmp_path / "x",
            output_dir=tmp_path,
            payload={"signals": sigs},
            top_n=4,
            client=client,
        )
        records = [json.loads(line) for line in jsonl.read_text().splitlines() if line]
        assert len(records) == 4
        assert len(client.messages.calls) == 4

    def test_invalid_llm_response_records_parse_error(
        self, narrator_mod, tmp_path: Path
    ) -> None:
        big = _make_signal(leader_size=2_000_000, leader_price_cents=60)
        client = _FakeClient(["not json"])
        jsonl, _ = narrator_mod.run_whale_narrator(
            ipc_path=tmp_path / "x",
            output_dir=tmp_path,
            payload={"signals": [big]},
            client=client,
        )
        records = [json.loads(line) for line in jsonl.read_text().splitlines() if line]
        assert len(records) == 1
        rec = records[0]
        assert rec["parse_error"] is True
        assert rec["narrative"] == "no narrative"
        assert rec["significance"] == 0
        assert rec["sentiment"] == "neutral"

    def test_records_sorted_by_significance_desc(
        self, narrator_mod, tmp_path: Path
    ) -> None:
        sigs = [
            _make_signal(leader_size=2_000_000, leader_price_cents=60,
                         leader_name=f"W{i}")
            for i in range(3)
        ]
        responses = [
            json.dumps({"narrative": "n0", "significance": 30, "sentiment": "neutral"}),
            json.dumps({"narrative": "n1", "significance": 90, "sentiment": "bullish"}),
            json.dumps({"narrative": "n2", "significance": 60, "sentiment": "neutral"}),
        ]
        client = _FakeClient(responses)
        jsonl, _ = narrator_mod.run_whale_narrator(
            ipc_path=tmp_path / "x",
            output_dir=tmp_path,
            payload={"signals": sigs},
            client=client,
        )
        records = [json.loads(line) for line in jsonl.read_text().splitlines() if line]
        scores = [r["significance"] for r in records]
        assert scores == [90, 60, 30]

    def test_writes_both_files(self, narrator_mod, tmp_path: Path) -> None:
        big = _make_signal(leader_size=2_000_000, leader_price_cents=60)
        client = _FakeClient(
            [json.dumps(
                {"narrative": "x", "significance": 50, "sentiment": "neutral"}
            )]
        )
        jsonl, md = narrator_mod.run_whale_narrator(
            ipc_path=tmp_path / "x",
            output_dir=tmp_path,
            payload={"signals": [big]},
            client=client,
        )
        assert jsonl.suffix == ".jsonl"
        assert md.suffix == ".md"
        assert jsonl.exists() and md.exists()


# ----------------------------------------------------------------------
# _build_context — sanity
# ----------------------------------------------------------------------


class TestBuildContext:
    def test_includes_key_fields(self, narrator_mod) -> None:
        sig = _make_signal(leader_name="Bob", leader_size=2_000_000,
                           leader_price_cents=60, market_title="Will Y happen?")
        sig["_usd_value"] = 1_200_000.0
        sig["_wallet_pct"] = 0.10
        ctx = narrator_mod._build_context(sig)
        assert "Bob" in ctx
        assert "Will Y happen?" in ctx
        assert "60¢" in ctx
        assert "$1,200,000" in ctx
        assert "10.0%" in ctx
