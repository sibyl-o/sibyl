"""Tests for :mod:`sibyl.autopilot.feature_autopilot`."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from sibyl.autopilot.feature_autopilot import (
    CandidateFeature,
    FeatureAutopilotConfig,
    _build_prompt,
    _extract_json_object,
    _load_scout_digest,
    _parse_candidates,
    run_once,
)
from sibyl.learning.feature_store import FeatureStore, FeatureStoreConfig

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


@dataclass
class _TextBlock:
    text: str
    type: str = "text"


@dataclass
class _FakeResponse:
    content: list[_TextBlock]


class _FakeMessages:
    def __init__(self, payload: str) -> None:
        self._payload = payload

    def create(self, **_kwargs: object) -> _FakeResponse:
        return _FakeResponse(content=[_TextBlock(text=self._payload)])


class _FakeLLM:
    def __init__(self, payload: str) -> None:
        self.messages = _FakeMessages(payload)


def _build_historical_df(rng: np.random.Generator, n: int = 300) -> pd.DataFrame:
    target = rng.normal(0, 1, size=n)
    # Keep feature correlated with target so the candidate feature we
    # build from it passes validation easily.
    volume_30d = rng.uniform(50, 150, size=n)
    volume_90d = rng.uniform(80, 120, size=n)
    close_return_5d = target + rng.normal(0, 0.5, size=n)
    return pd.DataFrame(
        {
            "target": target,
            "volume_30d": volume_30d,
            "volume_90d": volume_90d,
            "close_return_5d": close_return_5d,
        },
    )


@pytest.fixture
def store(tmp_path: Path) -> FeatureStore:
    cfg = FeatureStoreConfig(store_dir=str(tmp_path / "fstore"))
    return FeatureStore(cfg)


@pytest.fixture
def hist_path(tmp_path: Path) -> Path:
    rng = np.random.default_rng(7)
    df = _build_historical_df(rng)
    path = tmp_path / "hist.parquet"
    df.to_parquet(path, index=False)
    return path


# ---------------------------------------------------------------------------
# JSON parsing utilities
# ---------------------------------------------------------------------------


def test_extract_json_object_from_code_fence() -> None:
    raw = """```json
{"features": []}
```"""
    snippet = _extract_json_object(raw)
    assert json.loads(snippet) == {"features": []}


def test_parse_candidates_caps_at_max() -> None:
    raw = json.dumps(
        {
            "features": [
                {"name": "a", "formula": "volume_30d"},
                {"name": "b", "formula": "volume_90d"},
                {"name": "c", "formula": "open"},
                {"name": "d", "formula": "close"},
            ],
        },
    )
    cands = _parse_candidates(raw, max_candidates=2)
    assert len(cands) == 2
    assert all(isinstance(c, CandidateFeature) for c in cands)


def test_parse_candidates_rejects_non_object() -> None:
    with pytest.raises(ValueError, match="JSON object"):
        _parse_candidates("not json", max_candidates=3)


# ---------------------------------------------------------------------------
# run_once happy path
# ---------------------------------------------------------------------------


def test_run_once_accepts_valid_candidate(
    tmp_path: Path,
    hist_path: Path,
    store: FeatureStore,
) -> None:
    payload = json.dumps(
        {
            "features": [
                {
                    "name": "vol_ratio_signed",
                    "formula": "ratio(volume_30d, volume_90d) * sign(close_return_5d)",
                    "rationale": "Volume-weighted direction.",
                    "expected_sign": 1,
                    "horizon_days": 1,
                },
            ],
        },
    )
    llm = _FakeLLM(payload)
    cfg = FeatureAutopilotConfig(
        max_candidates=1,
        historical_data_path=str(hist_path),
        log_path=str(tmp_path / "log.jsonl"),
    )
    reports = run_once("crypto", config=cfg, llm_client=llm, feature_store=store)
    assert len(reports) == 1
    assert reports[0].passed is True
    metas = store.list_features(tags=["candidate", "llm", "crypto"])
    assert [m.name for m in metas] == ["vol_ratio_signed"]


def test_run_once_invalid_json_skips(
    tmp_path: Path,
    hist_path: Path,
    store: FeatureStore,
) -> None:
    llm = _FakeLLM("this is not json at all")
    cfg = FeatureAutopilotConfig(
        historical_data_path=str(hist_path),
        log_path=str(tmp_path / "log.jsonl"),
    )
    reports = run_once("crypto", config=cfg, llm_client=llm, feature_store=store)
    assert reports == []
    # No features should have been registered.
    assert store.list_features(tags=["candidate", "llm"]) == []


def test_run_once_duplicate_name_rejected(
    tmp_path: Path,
    hist_path: Path,
    store: FeatureStore,
) -> None:
    # Pre-register a feature with the same name.
    store.register(
        name="vol_ratio",
        df=pd.DataFrame({"vol_ratio": [0.1, 0.2]}),
        domain="crypto",
        description="pre-existing",
        tags=["candidate", "llm", "crypto"],
    )
    payload = json.dumps(
        {
            "features": [
                {
                    "name": "vol_ratio",
                    "formula": "ratio(volume_30d, volume_90d)",
                    "rationale": "Duplicate name.",
                    "expected_sign": 1,
                    "horizon_days": 1,
                },
            ],
        },
    )
    cfg = FeatureAutopilotConfig(
        max_candidates=1,
        historical_data_path=str(hist_path),
        log_path=str(tmp_path / "log.jsonl"),
    )
    reports = run_once("crypto", config=cfg, llm_client=_FakeLLM(payload), feature_store=store)
    assert len(reports) == 1
    assert reports[0].passed is False
    # Still just one registration in the store.
    assert len(store.list_features(tags=["candidate", "llm"])) == 1


def test_run_once_constant_feature_fails_validator(
    tmp_path: Path,
    hist_path: Path,
    store: FeatureStore,
) -> None:
    payload = json.dumps(
        {
            "features": [
                {
                    "name": "constant_feat",
                    # ratio(X, X) = 1.0 everywhere → fails variance check.
                    "formula": "ratio(volume_90d, volume_90d)",
                    "rationale": "Constant feature.",
                    "expected_sign": 0,
                    "horizon_days": 1,
                },
            ],
        },
    )
    cfg = FeatureAutopilotConfig(
        max_candidates=1,
        historical_data_path=str(hist_path),
        log_path=str(tmp_path / "log.jsonl"),
    )
    reports = run_once("crypto", config=cfg, llm_client=_FakeLLM(payload), feature_store=store)
    assert len(reports) == 1
    assert reports[0].passed is False
    assert reports[0].checks["variance"] is False
    # Nothing persisted.
    assert store.list_features(tags=["candidate", "llm"]) == []


def test_run_once_writes_log_entries(
    tmp_path: Path,
    hist_path: Path,
    store: FeatureStore,
) -> None:
    log_path = tmp_path / "autopilot_log.jsonl"
    payload = json.dumps(
        {
            "features": [
                {
                    "name": "good_feat",
                    "formula": "ratio(volume_30d, volume_90d) * sign(close_return_5d)",
                    "rationale": "Signed volume ratio.",
                    "expected_sign": 1,
                    "horizon_days": 1,
                },
                {
                    "name": "bad_feat",
                    "formula": "ratio(volume_90d, volume_90d)",
                    "rationale": "Constant.",
                    "expected_sign": 0,
                    "horizon_days": 1,
                },
            ],
        },
    )
    cfg = FeatureAutopilotConfig(
        max_candidates=2,
        historical_data_path=str(hist_path),
        log_path=str(log_path),
    )
    reports = run_once("crypto", config=cfg, llm_client=_FakeLLM(payload), feature_store=store)
    assert len(reports) == 2
    events = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
    event_kinds = {e["event"] for e in events}
    assert "accept" in event_kinds
    assert "reject" in event_kinds


def test_run_once_bad_formula_rejected(
    tmp_path: Path,
    hist_path: Path,
    store: FeatureStore,
) -> None:
    payload = json.dumps(
        {
            "features": [
                {
                    "name": "unsafe_feat",
                    # References a column that doesn't exist.
                    "formula": "ratio(does_not_exist, volume_90d)",
                    "rationale": "Bad column.",
                    "expected_sign": 1,
                    "horizon_days": 1,
                },
            ],
        },
    )
    cfg = FeatureAutopilotConfig(
        max_candidates=1,
        historical_data_path=str(hist_path),
        log_path=str(tmp_path / "log.jsonl"),
    )
    reports = run_once("crypto", config=cfg, llm_client=_FakeLLM(payload), feature_store=store)
    assert len(reports) == 1
    assert reports[0].passed is False
    assert any("formula error" in r for r in reports[0].reasons)
    assert store.list_features(tags=["candidate", "llm"]) == []


# ---------------------------------------------------------------------------
# Scout digest enrichment (Wedge 3B)
# ---------------------------------------------------------------------------


class TestLoadScoutDigest:
    def test_returns_empty_when_path_unset(self, tmp_path: Path) -> None:
        cfg = FeatureAutopilotConfig(scout_digest_path=None)
        assert _load_scout_digest(cfg) == ""

    def test_returns_empty_when_file_missing(self, tmp_path: Path) -> None:
        cfg = FeatureAutopilotConfig(
            scout_digest_path=str(tmp_path / "does-not-exist.md"),
        )
        assert _load_scout_digest(cfg) == ""

    def test_reads_digest_when_present(self, tmp_path: Path) -> None:
        path = tmp_path / "scout-pending.md"
        path.write_text("- [Paper](https://arxiv.org/abs/1234)\n")
        cfg = FeatureAutopilotConfig(scout_digest_path=str(path))
        text = _load_scout_digest(cfg)
        assert "arxiv.org" in text

    def test_caps_at_max_chars(self, tmp_path: Path) -> None:
        path = tmp_path / "scout-pending.md"
        path.write_text("X" * 50_000)
        cfg = FeatureAutopilotConfig(
            scout_digest_path=str(path),
            scout_digest_max_chars=1_000,
        )
        assert len(_load_scout_digest(cfg)) == 1_000


class TestBuildPromptWithScout:
    def _df(self) -> pd.DataFrame:
        return pd.DataFrame({"target": [0.0], "volume_30d": [1.0]})

    def test_prompt_omits_scout_block_when_empty(self) -> None:
        cfg = FeatureAutopilotConfig()
        prompt = _build_prompt("crypto", self._df(), "news context", "", cfg)
        assert "Recent research scout digest" not in prompt

    def test_prompt_includes_scout_block_when_present(self) -> None:
        cfg = FeatureAutopilotConfig()
        digest = "- [Hawkes processes for crypto](https://arxiv.org/abs/9999)"
        prompt = _build_prompt("crypto", self._df(), "news", digest, cfg)
        assert "Recent research scout digest" in prompt
        assert "arxiv.org" in prompt

    def test_prompt_keeps_dsl_spec_block(self) -> None:
        """Scout block must not displace the DSL or task instructions."""
        cfg = FeatureAutopilotConfig()
        prompt = _build_prompt("crypto", self._df(), "news", "- [a](https://x.com)\n", cfg)
        assert "Allowed DSL" in prompt
        assert "snake_case_feature_name" in prompt

    def test_whitespace_only_digest_treated_as_empty(self) -> None:
        cfg = FeatureAutopilotConfig()
        prompt = _build_prompt("crypto", self._df(), "news", "  \n\n  ", cfg)
        assert "Recent research scout digest" not in prompt
