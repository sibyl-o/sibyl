"""Tests for ``scripts/overnight_fill_review.py``."""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture
def fill_review_mod():
    path = _SCRIPTS_DIR / "overnight_fill_review.py"
    spec = importlib.util.spec_from_file_location("overnight_fill_review", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["overnight_fill_review"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("overnight_fill_review", None)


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

    def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs)
        idx = min(len(self.calls) - 1, len(self.responses) - 1)
        return _FakeResponse(content=[_FakeTextBlock(text=self.responses[idx])])


class _FakeClient:
    def __init__(self, responses: list[str]) -> None:
        self.messages = _FakeMessagesProxy(responses=responses)


def _write_paper_state(dir_: Path, domain: str, state: dict) -> Path:
    path = dir_ / f"paper_{domain}_state.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def test_extract_fills_windowing(fill_review_mod, tmp_path) -> None:
    now = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)
    within = (now - timedelta(hours=5)).isoformat()
    outside = (now - timedelta(hours=30)).isoformat()
    state = {
        "fills": [
            {"order_id": "a", "ts": within, "side": "buy", "qty": 1},
            {"order_id": "b", "ts": outside, "side": "sell", "qty": 1},
        ],
    }
    fills = fill_review_mod._extract_fills_from_state(
        state, domain="mlb", since=now - timedelta(hours=24)
    )
    assert len(fills) == 1
    assert fills[0]["order_id"] == "a"


def test_run_fill_review_no_fills_writes_placeholder(fill_review_mod, tmp_path) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()
    # Empty paper state — trade_count 0, no fills list.
    _write_paper_state(paper, "mlb", {"positions": {}, "pnl_history": []})
    out = fill_review_mod.run_fill_review(
        paper_dir=paper,
        output_dir=tmp_path / "reports",
        client=_FakeClient(['{"decision_quality": 99}']),
    )
    assert out.exists()
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert rows[0].get("_meta") is True
    # The LLM should NOT have been called (no fills → early return).


def test_run_fill_review_happy_path(fill_review_mod, tmp_path) -> None:
    now = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)
    paper = tmp_path / "paper"
    paper.mkdir()
    recent_ts = (now - timedelta(hours=2)).isoformat()
    _write_paper_state(
        paper,
        "mlb",
        {
            "fills": [
                {"order_id": "abc123", "ts": recent_ts, "side": "buy", "qty": 5, "price_cents": 42},
            ]
        },
    )
    _write_paper_state(
        paper,
        "nhl",
        {
            "trade_log": [
                {"fill_id": "nhl-1", "timestamp": recent_ts, "note": "won"},
            ]
        },
    )
    responses = [
        '{"fill_id": "abc123", "decision_quality": 85, "rationale": "good", "anomalies": []}',
        '{"fill_id": "nhl-1", "decision_quality": 40, "rationale": "chased", "anomalies": ["late entry"]}',
    ]
    client = _FakeClient(responses)
    out = fill_review_mod.run_fill_review(
        paper_dir=paper,
        output_dir=tmp_path / "reports",
        client=client,
        now=now,
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert len(rows) == 2
    domains = {r["domain"] for r in rows}
    assert domains == {"mlb", "nhl"}
    # Each produced a decision_quality score.
    assert all(isinstance(r.get("decision_quality"), int) for r in rows)
    # LLM was called twice.
    assert len(client.messages.calls) == 2


def test_run_fill_review_parse_error_row(fill_review_mod, tmp_path) -> None:
    now = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)
    paper = tmp_path / "paper"
    paper.mkdir()
    _write_paper_state(
        paper,
        "x",
        {
            "fills": [
                {"order_id": "1", "ts": (now - timedelta(hours=1)).isoformat()},
            ]
        },
    )
    client = _FakeClient(["this is not JSON"])
    out = fill_review_mod.run_fill_review(
        paper_dir=paper,
        output_dir=tmp_path / "reports",
        client=client,
        now=now,
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert len(rows) == 1
    assert rows[0].get("parse_error") is True
    assert rows[0]["decision_quality"] == 0


def test_tracked_orders_filled_extracted(fill_review_mod, tmp_path) -> None:
    now = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)
    state = {
        "tracked_orders": [
            {
                "order_id": "f1",
                "status": "filled",
                "filled_at": (now - timedelta(hours=1)).isoformat(),
            },
            {
                "order_id": "p1",
                "status": "placed",
                "filled_at": (now - timedelta(hours=1)).isoformat(),
            },
        ]
    }
    fills = fill_review_mod._extract_fills_from_state(
        state, domain="mlb", since=now - timedelta(hours=24)
    )
    assert len(fills) == 1
    assert fills[0]["order_id"] == "f1"
