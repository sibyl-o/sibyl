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


def test_run_weekly_letter_ollama_preflight_backend_down_raises(
    pm_letter_mod, tmp_path, monkeypatch
) -> None:
    # OPS_TICKET #2957: when SIBYL_LLM_BACKEND=ollama and Ollama is not
    # running, the service exits with code 1. The pre-flight check surfaces a
    # clear LLMBackendError in the journal rather than a raw httpx traceback.
    now = datetime(2026, 4, 26, 12, 0, tzinfo=UTC)
    paper = tmp_path / "paper"
    paper.mkdir()
    reports = tmp_path / "reports"
    reports.mkdir()
    # Add some data so we reach the LLM call path (not the stub branch).
    (paper / "paper_crypto_state.json").write_text(
        json.dumps({"realized_pnl_cents": 500, "trade_count": 2, "pnl_history": []})
    )

    from sibyl.llm.local_client import LLMBackendError, OllamaClient, PreflightFailure

    class _DownOllamaClient(OllamaClient):
        def check_available(self, model=None):
            return PreflightFailure(
                reason="backend_down",
                message="Ollama not reachable at http://localhost:11434 (connection refused)",
            )

    import pytest

    with pytest.raises(LLMBackendError, match="not reachable"):
        pm_letter_mod.run_weekly_letter(
            paper_dir=paper,
            reports_dir=reports,
            output_dir=tmp_path / "out",
            client=_DownOllamaClient(),
            now=now,
        )


def test_run_weekly_letter_ollama_preflight_model_missing_raises(pm_letter_mod, tmp_path) -> None:
    # Model-missing PreflightFailure also raises before the LLM call.
    now = datetime(2026, 4, 26, 12, 0, tzinfo=UTC)
    paper = tmp_path / "paper"
    paper.mkdir()
    reports = tmp_path / "reports"
    reports.mkdir()
    (paper / "paper_crypto_state.json").write_text(
        json.dumps({"realized_pnl_cents": 200, "trade_count": 1, "pnl_history": []})
    )

    from sibyl.llm.local_client import LLMBackendError, OllamaClient, PreflightFailure

    class _MissingModelClient(OllamaClient):
        def check_available(self, model=None):
            return PreflightFailure(
                reason="model_missing",
                message="model 'llama3.1:8b' not available in Ollama (run: ollama pull llama3.1:8b)",
            )

    import pytest

    with pytest.raises(LLMBackendError, match="llama3.1:8b"):
        pm_letter_mod.run_weekly_letter(
            paper_dir=paper,
            reports_dir=reports,
            output_dir=tmp_path / "out",
            client=_MissingModelClient(),
            now=now,
        )
