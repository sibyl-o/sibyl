"""Tests for ``scripts/kalshi_reindex.py``."""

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
def reindex_mod():
    path = _SCRIPTS_DIR / "kalshi_reindex.py"
    spec = importlib.util.spec_from_file_location("kalshi_reindex", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["kalshi_reindex"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("kalshi_reindex", None)


@dataclass
class _FakeTextBlock:
    text: str
    type: str = "text"


@dataclass
class _FakeResponse:
    content: list[_FakeTextBlock]


@dataclass
class _FakeMessagesProxy:
    responses_by_event: dict[str, str]
    calls: list[dict] = field(default_factory=list)

    def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs)
        content = kwargs["messages"][0]["content"]
        for ev, resp in self.responses_by_event.items():
            if ev in content:
                return _FakeResponse(content=[_FakeTextBlock(text=resp)])
        return _FakeResponse(content=[_FakeTextBlock(text="no match")])


class _FakeClient:
    def __init__(self, responses_by_event: dict[str, str]) -> None:
        self.messages = _FakeMessagesProxy(responses_by_event=responses_by_event)


def _market(event: str, ticker: str | None = None, title: str = "T", subtitle: str = "") -> dict:
    return {
        "event_ticker": event,
        "ticker": ticker or f"{event}-A",
        "title": title,
        "subtitle": subtitle,
        "category": "X",
    }


def test_no_active_markets_writes_sentinel(reindex_mod, tmp_path) -> None:
    counts = reindex_mod.run_kalshi_reindex(
        output_dir=tmp_path,
        markets_override=[],
        llm_client=_FakeClient({}),
    )
    assert counts == {"processed": 0, "skipped": 0, "errors": 0}
    meta_path = tmp_path / "_meta.json"
    assert meta_path.exists()
    meta = json.loads(meta_path.read_text())
    assert "last_run_utc" in meta
    assert meta["processed"] == 0


def test_fresh_reindex_writes_per_event_files(reindex_mod, tmp_path) -> None:
    markets = [
        _market("KXFOO", title="Foo > 50?"),
        _market("KXFOO", ticker="KXFOO-B"),  # dup event — should dedupe
        _market("KXBAR", title="Bar Index Settles Above 3000"),
    ]
    responses = {
        "KXFOO": '{"event_ticker": "KXFOO", "side": "Foo settles >50", "thresholds": ["50"], "resolution_criteria": "spot close", "settlement_source": "exchange"}',
        "KXBAR": '{"event_ticker": "KXBAR", "side": "Bar > 3000", "thresholds": ["3000"], "resolution_criteria": "index close", "settlement_source": "BLS"}',
    }
    counts = reindex_mod.run_kalshi_reindex(
        output_dir=tmp_path,
        markets_override=markets,
        llm_client=_FakeClient(responses),
    )
    assert counts["processed"] == 2
    assert counts["skipped"] == 0
    assert counts["errors"] == 0
    foo = json.loads((tmp_path / "KXFOO.json").read_text())
    assert foo["event_ticker"] == "KXFOO"
    assert foo["parsed"]["side"] == "Foo settles >50"
    assert "content_hash" in foo


def test_idempotent_skip_on_unchanged_hash(reindex_mod, tmp_path) -> None:
    markets = [_market("KXFOO", title="unchanged")]
    responses = {
        "KXFOO": '{"event_ticker": "KXFOO", "side": "x", "resolution_criteria": "y", "settlement_source": "z"}'
    }
    # First run: writes file, processed=1.
    first = reindex_mod.run_kalshi_reindex(
        output_dir=tmp_path,
        markets_override=markets,
        llm_client=_FakeClient(responses),
    )
    assert first == {"processed": 1, "skipped": 0, "errors": 0}

    # Second run: identical input → skipped, LLM not invoked.
    client2 = _FakeClient(responses)
    second = reindex_mod.run_kalshi_reindex(
        output_dir=tmp_path,
        markets_override=markets,
        llm_client=client2,
    )
    assert second == {"processed": 0, "skipped": 1, "errors": 0}
    assert client2.messages.calls == []


def test_changed_content_reruns(reindex_mod, tmp_path) -> None:
    markets_v1 = [_market("KXFOO", title="Foo v1")]
    markets_v2 = [_market("KXFOO", title="Foo v2 (rules updated)")]
    responses = {
        "KXFOO": '{"event_ticker": "KXFOO", "resolution_criteria": "updated", "settlement_source": "X"}'
    }
    reindex_mod.run_kalshi_reindex(
        output_dir=tmp_path, markets_override=markets_v1, llm_client=_FakeClient(responses)
    )
    second = reindex_mod.run_kalshi_reindex(
        output_dir=tmp_path, markets_override=markets_v2, llm_client=_FakeClient(responses)
    )
    assert second["processed"] == 1
    assert second["skipped"] == 0


def test_force_flag_reprocesses(reindex_mod, tmp_path) -> None:
    markets = [_market("KXFOO", title="Foo")]
    responses = {
        "KXFOO": '{"event_ticker": "KXFOO", "resolution_criteria": "x", "settlement_source": "y"}'
    }
    reindex_mod.run_kalshi_reindex(
        output_dir=tmp_path, markets_override=markets, llm_client=_FakeClient(responses)
    )
    forced = reindex_mod.run_kalshi_reindex(
        output_dir=tmp_path,
        markets_override=markets,
        llm_client=_FakeClient(responses),
        force=True,
    )
    assert forced["processed"] == 1


def test_parse_error_recorded(reindex_mod, tmp_path) -> None:
    markets = [_market("KXBROKE", title="garbage in")]
    counts = reindex_mod.run_kalshi_reindex(
        output_dir=tmp_path,
        markets_override=markets,
        llm_client=_FakeClient({"KXBROKE": "not JSON at all"}),
    )
    assert counts["processed"] == 1
    assert counts["errors"] == 1
    rec = json.loads((tmp_path / "KXBROKE.json").read_text())
    assert rec.get("parse_error") is True
    assert "raw" in rec


def test_limit_caps_markets(reindex_mod, tmp_path) -> None:
    markets = [_market(f"KX{i:03d}") for i in range(10)]
    responses = {
        f"KX{i:03d}": f'{{"event_ticker": "KX{i:03d}", "resolution_criteria": "r", "settlement_source": "s"}}'
        for i in range(10)
    }
    counts = reindex_mod.run_kalshi_reindex(
        output_dir=tmp_path,
        markets_override=markets,
        limit=3,
        llm_client=_FakeClient(responses),
    )
    assert counts["processed"] == 3


def test_safe_filename_strips_bad_chars(reindex_mod) -> None:
    # No slashes, dots, or path separators remain — everything non-alnum/-/_
    # becomes an underscore.
    safe = reindex_mod._safe_filename("../../etc/passwd")
    assert "/" not in safe and ".." not in safe
    assert safe.endswith("etc_passwd")
    assert reindex_mod._safe_filename("KX-OK_123") == "KX-OK_123"
