"""Tests for ``scripts/weekly_pm_letter.py``."""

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
def pm_letter_mod():
    path = _SCRIPTS_DIR / "weekly_pm_letter.py"
    spec = importlib.util.spec_from_file_location("weekly_pm_letter", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["weekly_pm_letter"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("weekly_pm_letter", None)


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


def test_build_digest_aggregates_paper_state(pm_letter_mod, tmp_path) -> None:
    now = datetime(2026, 4, 26, 12, 0, tzinfo=UTC)
    paper = tmp_path / "paper"
    paper.mkdir()
    reports = tmp_path / "reports"
    reports.mkdir()

    history = [
        {"ts": (now - timedelta(days=6, hours=2)).isoformat(), "equity_cents": 100_000},
        {"ts": (now - timedelta(hours=1)).isoformat(), "equity_cents": 105_500},
    ]
    (paper / "paper_mlb_state.json").write_text(
        json.dumps(
            {
                "realized_pnl_cents": 5_500,
                "unrealized_pnl_cents": 0,
                "trade_count": 3,
                "pnl_history": history,
            }
        )
    )

    digest = pm_letter_mod.build_digest(paper_dir=paper, reports_dir=reports, now=now, days=7)
    assert "mlb" in digest["pnl_by_domain"]
    assert digest["pnl_by_domain"]["mlb"]["realized_pnl_cents"] == 5_500
    assert digest["pnl_by_domain"]["mlb"]["weekly_equity_change_cents"] == 5_500


def test_run_weekly_letter_empty_writes_stub(pm_letter_mod, tmp_path) -> None:
    paper = tmp_path / "paper"
    paper.mkdir()
    reports = tmp_path / "reports"
    reports.mkdir()
    out_dir = tmp_path / "out"
    client = _FakeClient(response="should not be called")
    now = datetime(2026, 4, 26, 12, 0, tzinfo=UTC)

    out = pm_letter_mod.run_weekly_letter(
        paper_dir=paper,
        reports_dir=reports,
        output_dir=out_dir,
        days=7,
        client=client,
        now=now,
    )
    assert out.exists()
    body = out.read_text()
    assert "No trading activity" in body
    # LLM was never called — no digest to send.
    assert client.messages.calls == []


def test_run_weekly_letter_full_digest(pm_letter_mod, tmp_path) -> None:
    now = datetime(2026, 4, 26, 12, 0, tzinfo=UTC)
    paper = tmp_path / "paper"
    paper.mkdir()
    reports = tmp_path / "reports"
    reports.mkdir()

    # Paper state
    (paper / "paper_mlb_state.json").write_text(
        json.dumps(
            {
                "realized_pnl_cents": 1200,
                "unrealized_pnl_cents": 300,
                "trade_count": 5,
                "pnl_history": [
                    {"ts": (now - timedelta(days=5)).isoformat(), "equity_cents": 100_000},
                    {"ts": (now - timedelta(hours=1)).isoformat(), "equity_cents": 101_500},
                ],
            }
        )
    )

    # Fill rationale
    date_tag = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    (reports / f"fill_rationale_{date_tag}.jsonl").write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {"fill_id": "good", "decision_quality": 90, "rationale": "great"},
                {"fill_id": "bad", "decision_quality": 10, "rationale": "oof"},
            ]
        )
    )

    # Log review alert
    (reports / f"log_review_{date_tag}.jsonl").write_text(
        json.dumps(
            {
                "service": "sibyl-x",
                "anomaly_score": 85,
                "summary": "boom",
                "action_recommended": "page",
            }
        )
    )

    client = _FakeClient(
        response="Paragraph one about performance.\n\nParagraph two about regime.\n\nParagraph three about concerns."
    )
    out = pm_letter_mod.run_weekly_letter(
        paper_dir=paper,
        reports_dir=reports,
        output_dir=tmp_path / "out",
        days=7,
        client=client,
        now=now,
    )
    body = out.read_text()
    assert "Paragraph one" in body
    assert "Supporting digest" in body
    assert "sibyl-x" in body  # digest embedded
    assert len(client.messages.calls) == 1


def test_run_weekly_letter_ollama_preflight_failure_falls_back_to_cli(
    pm_letter_mod, tmp_path, monkeypatch
) -> None:
    """Conclusive Ollama preflight failure causes fallback to Claude CLI."""
    import sibyl.claude_cli as claude_cli_mod
    import sibyl.llm.factory as factory_mod
    from sibyl.llm.local_client import OllamaClient, PreflightFailure

    now = datetime(2026, 4, 26, 12, 0, tzinfo=UTC)
    paper = tmp_path / "paper"
    paper.mkdir()
    reports = tmp_path / "reports"
    reports.mkdir()
    (paper / "paper_nhl_state.json").write_text(
        json.dumps({"realized_pnl_cents": 100, "trade_count": 1, "pnl_history": []})
    )

    # get_llm_client() returns an OllamaClient whose preflight reports down.
    ollama_client = OllamaClient(base_url="http://localhost:19999")
    monkeypatch.setattr(
        ollama_client,
        "check_available",
        lambda model: PreflightFailure(reason="backend_down", message="connection refused"),
    )
    monkeypatch.setattr(factory_mod, "get_llm_client", lambda **kw: ollama_client)

    # The CLI fallback returns a working client.
    cli_client = _FakeClient(response="PM letter from CLI fallback.")
    monkeypatch.setattr(claude_cli_mod, "Anthropic", lambda **kw: cli_client)

    out = pm_letter_mod.run_weekly_letter(
        paper_dir=paper,
        reports_dir=reports,
        output_dir=tmp_path / "out",
        days=7,
        now=now,
    )
    body = out.read_text()
    assert "PM letter from CLI fallback." in body
    assert len(cli_client.messages.calls) == 1


def test_run_weekly_letter_empty_llm_response_still_writes(pm_letter_mod, tmp_path) -> None:
    now = datetime(2026, 4, 26, 12, 0, tzinfo=UTC)
    paper = tmp_path / "paper"
    paper.mkdir()
    reports = tmp_path / "reports"
    reports.mkdir()
    (paper / "paper_nhl_state.json").write_text(
        json.dumps({"realized_pnl_cents": 100, "trade_count": 1, "pnl_history": []})
    )
    client = _FakeClient(response="")
    out = pm_letter_mod.run_weekly_letter(
        paper_dir=paper,
        reports_dir=reports,
        output_dir=tmp_path / "out",
        client=client,
        now=now,
    )
    body = out.read_text()
    assert "LLM returned empty response" in body
