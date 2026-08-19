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


# ---------------------------------------------------------------------------
# Ollama fallback tests (OPS #2911)
# ---------------------------------------------------------------------------


def _paper_with_data(tmp_path: Path) -> tuple[Path, Path]:
    """Return (paper_dir, reports_dir) with minimal data so no stub is written."""
    paper = tmp_path / "paper"
    paper.mkdir()
    reports = tmp_path / "reports"
    reports.mkdir()
    (paper / "paper_nfl_state.json").write_text(
        json.dumps({"realized_pnl_cents": 500, "trade_count": 2, "pnl_history": []})
    )
    return paper, reports


def test_ollama_preflight_failure_falls_back_to_cli(pm_letter_mod, tmp_path, monkeypatch) -> None:
    """Pre-flight backend_down → fall back to Claude CLI, write the letter."""
    from sibyl.llm.local_client import OllamaClient, PreflightFailure

    ollama_calls: list[dict] = []

    class _FakeOllamaDown(OllamaClient):
        def __init__(self) -> None:
            class _Proxy:
                def create(self, **kwargs: Any) -> Any:
                    ollama_calls.append(kwargs)
                    raise AssertionError("should not be called — pre-flight must short-circuit")

            self.messages = _Proxy()

        def check_available(self, model: str | None = None) -> PreflightFailure:
            return PreflightFailure(reason="backend_down", message="connection refused")

    cli_calls: list[dict] = []

    class _FakeCliMessages:
        def create(self, **kwargs: Any) -> _FakeResponse:
            cli_calls.append(kwargs)
            return _FakeResponse(content=[_FakeTextBlock(text="CLI fallback letter.")])

    class _FakeCli:
        messages = _FakeCliMessages()

    monkeypatch.setattr(pm_letter_mod, "_make_claude_cli_client", lambda: _FakeCli())

    paper, reports = _paper_with_data(tmp_path)
    now = datetime(2026, 4, 26, 12, 0, tzinfo=UTC)

    out = pm_letter_mod.run_weekly_letter(
        paper_dir=paper,
        reports_dir=reports,
        output_dir=tmp_path / "out",
        client=_FakeOllamaDown(),
        now=now,
    )

    body = out.read_text()
    assert "CLI fallback letter." in body
    assert not ollama_calls, "Ollama inference must not be called when pre-flight fails"
    assert cli_calls, "CLI fallback must have been called"


def test_ollama_inference_error_falls_back_to_cli(pm_letter_mod, tmp_path, monkeypatch) -> None:
    """Pre-flight passes (inconclusive) but inference raises OllamaError → fall back."""
    from sibyl.llm.local_client import OllamaClient, OllamaError

    ollama_calls: list[dict] = []

    class _FakeOllamaInferenceFails(OllamaClient):
        def __init__(self) -> None:
            class _Proxy:
                def create(self, **kwargs: Any) -> Any:
                    ollama_calls.append(kwargs)
                    raise OllamaError("read timeout after 300s")

            self.messages = _Proxy()

        def check_available(self, model: str | None = None) -> None:
            return None  # pre-flight inconclusive — proceed

    cli_calls: list[dict] = []

    class _FakeCliMessages:
        def create(self, **kwargs: Any) -> _FakeResponse:
            cli_calls.append(kwargs)
            return _FakeResponse(content=[_FakeTextBlock(text="CLI inference fallback.")])

    class _FakeCli:
        messages = _FakeCliMessages()

    monkeypatch.setattr(pm_letter_mod, "_make_claude_cli_client", lambda: _FakeCli())

    paper, reports = _paper_with_data(tmp_path)
    now = datetime(2026, 4, 26, 12, 0, tzinfo=UTC)

    out = pm_letter_mod.run_weekly_letter(
        paper_dir=paper,
        reports_dir=reports,
        output_dir=tmp_path / "out",
        client=_FakeOllamaInferenceFails(),
        now=now,
    )

    body = out.read_text()
    assert "CLI inference fallback." in body
    assert ollama_calls, "Ollama must have been attempted"
    assert cli_calls, "CLI fallback must have been called"
