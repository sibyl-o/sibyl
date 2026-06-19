"""Wiring tests for the advisory self-consistency guard on the equities analyst."""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock

from sibyl.domains.equities.analysis_cache import EquityAnalysisCacheConfig
from sibyl.domains.equities.llm_analyst import (
    ClaudeEquityAnalyst,
    ClaudeEquityAnalystConfig,
)
from sibyl.llm.self_consistency import SelfConsistencyConfig


def _composite_resp(conviction: float) -> MagicMock:
    block = MagicMock()
    block.text = json.dumps({"overall_conviction": conviction})
    r = MagicMock()
    r.content = [block]
    return r


def _analyst(tmp_path, consistency: SelfConsistencyConfig | None, client: MagicMock):
    config = ClaudeEquityAnalystConfig(
        api_key="test-key",
        enabled=True,
        cache_config=EquityAnalysisCacheConfig(cache_dir=str(tmp_path / "cache")),
    )
    a = ClaudeEquityAnalyst(config, consistency=consistency)
    a._use_llm = True
    a._client = client
    return a


def test_disabled_by_default_only_composite_call(tmp_path, monkeypatch):
    # Empty filing/news → steps 1+2 skipped → exactly one composite call when dark.
    monkeypatch.delenv("SIBYL_LLM_CONSISTENCY_K", raising=False)
    client = MagicMock()
    client.messages.create.return_value = _composite_resp(0.72)
    a = _analyst(tmp_path, None, client)

    result = a._run_claude_analysis("AAPL", "", "", None, "Apple Inc.")

    assert result.overall_conviction == 0.72
    assert client.messages.create.call_count == 1  # no resampling


def test_enabled_resamples_composite_but_returns_baseline(tmp_path):
    client = MagicMock()
    # baseline 0.72, then two divergent composite resamples.
    client.messages.create.side_effect = [
        _composite_resp(0.72),
        _composite_resp(0.30),
        _composite_resp(0.95),
    ]
    a = _analyst(tmp_path, SelfConsistencyConfig(k=3), client)

    result = a._run_claude_analysis("AAPL", "", "", None, "Apple Inc.")

    assert result.overall_conviction == 0.72  # baseline unchanged
    assert client.messages.create.call_count == 3  # 1 composite + 2 resamples


def test_divergent_convictions_log_low_confidence(tmp_path, caplog):
    client = MagicMock()
    client.messages.create.side_effect = [
        _composite_resp(0.72),
        _composite_resp(0.20),
        _composite_resp(0.95),
    ]
    a = _analyst(tmp_path, SelfConsistencyConfig(k=3), client)

    with caplog.at_level(logging.WARNING, logger="sibyl.llm.self_consistency"):
        a._run_claude_analysis("AAPL", "", "", None, "Apple Inc.")

    assert any(
        "self-consistency LOW" in rec.message and "equities:AAPL" in rec.message
        for rec in caplog.records
    )
