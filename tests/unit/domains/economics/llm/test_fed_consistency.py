"""Wiring tests for the advisory self-consistency guard on the Fed analyzer."""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock

from sibyl.domains.economics.llm.fed_statement_analyzer import (
    FedAnalyzerConfig,
    FedStatementAnalyzer,
)
from sibyl.llm.self_consistency import SelfConsistencyConfig


def _resp(hawkish: float) -> MagicMock:
    block = MagicMock()
    block.text = json.dumps(
        {
            "hawkish_score": hawkish,
            "confidence": 0.8,
            "dissent_count": 0,
            "data_dependent": 0.3,
            "stance_shift": 0.0,
            "risk_tilt": 0.0,
            "key_phrases": [],
        }
    )
    r = MagicMock()
    r.content = [block]
    return r


def _analyzer(consistency: SelfConsistencyConfig | None, client: MagicMock) -> FedStatementAnalyzer:
    a = FedStatementAnalyzer(FedAnalyzerConfig(api_key="sk-test"), consistency=consistency)
    a._use_llm = True
    a._client = client
    return a


def test_disabled_by_default_does_not_resample(monkeypatch):
    monkeypatch.delenv("SIBYL_LLM_CONSISTENCY_K", raising=False)
    client = MagicMock()
    client.messages.create.return_value = _resp(0.4)
    a = _analyzer(None, client)  # default config → dark

    s = a.analyze("The committee decided to hold rates.")

    assert s.hawkish_score == 0.4
    assert client.messages.create.call_count == 1  # baseline only, no resampling


def test_enabled_resamples_but_returns_baseline_unchanged():
    client = MagicMock()
    # baseline 0.4, then two divergent resamples — none must alter the result.
    client.messages.create.side_effect = [_resp(0.4), _resp(0.9), _resp(-0.2)]
    a = _analyzer(SelfConsistencyConfig(k=3), client)

    s = a.analyze("The committee decided to hold rates.")

    assert s.hawkish_score == 0.4  # baseline, despite divergent resamples
    assert client.messages.create.call_count == 3  # 1 baseline + 2 resamples


def test_divergent_samples_log_low_confidence(caplog):
    client = MagicMock()
    client.messages.create.side_effect = [_resp(0.4), _resp(0.95), _resp(-0.4)]
    a = _analyzer(SelfConsistencyConfig(k=3), client)

    with caplog.at_level(logging.WARNING, logger="sibyl.llm.self_consistency"):
        a.analyze("The committee decided to hold rates.")

    assert any("self-consistency LOW" in rec.message for rec in caplog.records)
