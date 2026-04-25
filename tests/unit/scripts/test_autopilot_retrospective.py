"""Tests for ``scripts/autopilot_retrospective.py``."""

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
def retro_mod():
    path = _SCRIPTS_DIR / "autopilot_retrospective.py"
    spec = importlib.util.spec_from_file_location("autopilot_retrospective", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["autopilot_retrospective"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("autopilot_retrospective", None)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


@dataclass
class _FakeTextBlock:
    text: str
    type: str = "text"


@dataclass
class _FakeResponse:
    content: list[_FakeTextBlock]


@dataclass
class _ScriptedMessages:
    responses: list[str]
    calls: list[dict[str, Any]] = field(default_factory=list)

    def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs)
        idx = min(len(self.calls) - 1, len(self.responses) - 1)
        return _FakeResponse(content=[_FakeTextBlock(text=self.responses[idx])])


class _FakeClient:
    def __init__(self, responses: list[str]) -> None:
        self.messages = _ScriptedMessages(responses=responses)


def _fake_mlflow_loader_factory(payload: dict[str, list[dict[str, Any]]]):
    def _loader(*, domains, since, tracking_uri=None):  # noqa: ANN001 - test stub
        return dict(payload)

    return _loader


def _fake_git_loader_factory(lines: list[str]):
    def _loader(*, repo_dir, since="7 days ago"):  # noqa: ANN001 - test stub
        return list(lines)

    return _loader


# ---------------------------------------------------------------------------
# Unit-level helpers
# ---------------------------------------------------------------------------


def test_load_audit_events_filters_window(retro_mod, tmp_path) -> None:
    now = datetime(2026, 4, 24, 12, 0, tzinfo=UTC)
    audit = tmp_path / "audit.jsonl"
    rows = [
        {
            "timestamp": (now - timedelta(days=1)).isoformat(),
            "domain": "crypto",
            "decision": "promoted_to_shadow",
        },
        {
            "timestamp": (now - timedelta(days=10)).isoformat(),
            "domain": "crypto",
            "decision": "rejected",
        },
        {
            # malformed line is skipped silently
            "timestamp": "not a date",
            "domain": "x",
            "decision": "rejected",
        },
    ]
    audit.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    events = retro_mod.load_audit_events(audit, since=now - timedelta(days=7))
    assert len(events) == 1
    assert events[0]["decision"] == "promoted_to_shadow"


def test_load_audit_events_empty_when_missing(retro_mod, tmp_path) -> None:
    out = retro_mod.load_audit_events(tmp_path / "missing.jsonl", since=datetime.now(UTC))
    assert out == []


def test_summarize_audit_groups_by_domain(retro_mod) -> None:
    events = [
        {"timestamp": "x", "domain": "crypto", "decision": "promoted_to_shadow"},
        {"timestamp": "y", "domain": "crypto", "decision": "rejected"},
        {"timestamp": "z", "domain": "equities", "decision": "promoted_to_shadow"},
    ]
    summary = retro_mod.summarize_audit(events)
    assert set(summary.keys()) == {"crypto", "equities"}
    assert summary["crypto"]["decisions"]["promoted_to_shadow"] == 1
    assert summary["crypto"]["decisions"]["rejected"] == 1
    assert summary["equities"]["decisions"]["promoted_to_shadow"] == 1


def test_build_digest_shape(retro_mod) -> None:
    digest = retro_mod.build_digest(
        audit_events=[
            {"timestamp": "x", "domain": "crypto", "decision": "promoted_to_shadow"}
        ],
        mlflow_runs={"crypto": [{"run_id": "abc", "metrics": {"ic": 0.12}}]},
        git_lines=["abc1234 fix: thing"],
        days=7,
        now=datetime(2026, 4, 24, 0, 0, tzinfo=UTC),
    )
    assert digest["window_days"] == 7
    assert digest["audit_events_count"] == 1
    assert "crypto" in digest["audit_summary"]
    assert digest["mlflow_runs"]["crypto"][0]["run_id"] == "abc"
    assert digest["git_commits"] == ["abc1234 fix: thing"]


# ---------------------------------------------------------------------------
# End-to-end (mocked LLM, mlflow, git)
# ---------------------------------------------------------------------------


def test_run_retrospective_no_data_writes_stub(retro_mod, tmp_path) -> None:
    out = retro_mod.run_retrospective(
        audit_path=tmp_path / "missing_audit.jsonl",
        repo_dir=tmp_path,
        output_dir=tmp_path / "reports",
        days=7,
        client=_FakeClient(["should not be called"]),
        mlflow_loader=_fake_mlflow_loader_factory({}),
        git_loader=_fake_git_loader_factory([]),
        now=datetime(2026, 4, 26, 4, 0, tzinfo=UTC),
    )
    assert out.exists()
    body = out.read_text(encoding="utf-8")
    assert "No retrain runs detected" in body
    assert "Sibyl Autopilot Retrospective" in body


def test_run_retrospective_happy_path(retro_mod, tmp_path) -> None:
    now = datetime(2026, 4, 26, 4, 0, tzinfo=UTC)
    audit = tmp_path / "audit.jsonl"
    audit.write_text(
        json.dumps(
            {
                "timestamp": (now - timedelta(days=1)).isoformat(),
                "domain": "equities",
                "decision": "promoted_to_shadow",
                "candidate_model_id": "equities-v9-20260425",
                "production_model_id": "equities-v7-20260301",
                "reason": "IC improved 0.139 -> 0.142",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    paragraph = (
        "This week the equities autopilot promoted v9 to shadow on a 0.142 IC "
        "vs v7's 0.139, while crypto and weather held steady. Recent commits "
        "look connected (factor refresh) and no train failures were logged. "
        "Concerns are limited; watch v9 for a 4-week shadow soak."
    )
    client = _FakeClient([paragraph])
    out = retro_mod.run_retrospective(
        audit_path=audit,
        repo_dir=tmp_path,
        output_dir=tmp_path / "reports",
        days=7,
        client=client,
        mlflow_loader=_fake_mlflow_loader_factory(
            {
                "equities": [
                    {"run_id": "r1", "metrics": {"ic": 0.142, "sharpe": 1.05}},
                ],
            }
        ),
        git_loader=_fake_git_loader_factory(
            ["abc1234 feat: refresh equities factors", "def5678 fix: drop stale ETF"]
        ),
        now=now,
    )
    assert out.exists()
    body = out.read_text(encoding="utf-8")
    assert "equities autopilot promoted v9" in body
    assert "Supporting digest" in body
    # Digest JSON includes the events, runs, and commits.
    assert "promoted_to_shadow" in body
    assert "ic" in body
    assert "abc1234" in body
    # LLM call shape: a single user message + the retro prompt template.
    assert len(client.messages.calls) == 1
    assert client.messages.calls[0]["messages"][0]["role"] == "user"


def test_run_retrospective_no_mlflow_only_audit(retro_mod, tmp_path) -> None:
    """If mlflow yields nothing but audit has data, still call the LLM."""
    now = datetime(2026, 4, 26, 4, 0, tzinfo=UTC)
    audit = tmp_path / "audit.jsonl"
    audit.write_text(
        json.dumps(
            {
                "timestamp": (now - timedelta(days=2)).isoformat(),
                "domain": "nhl",
                "decision": "rejected",
                "reason": "no improvement",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    client = _FakeClient(["NHL rejected; nothing promoted."])
    out = retro_mod.run_retrospective(
        audit_path=audit,
        repo_dir=tmp_path,
        output_dir=tmp_path / "reports",
        days=7,
        client=client,
        mlflow_loader=_fake_mlflow_loader_factory({}),
        git_loader=_fake_git_loader_factory([]),
        now=now,
    )
    body = out.read_text(encoding="utf-8")
    assert "NHL rejected" in body
    assert len(client.messages.calls) == 1


def test_run_retrospective_llm_failure_writes_fallback(retro_mod, tmp_path) -> None:
    now = datetime(2026, 4, 26, 4, 0, tzinfo=UTC)
    audit = tmp_path / "audit.jsonl"
    audit.write_text(
        json.dumps(
            {
                "timestamp": (now - timedelta(days=1)).isoformat(),
                "domain": "crypto",
                "decision": "rejected",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    class _BoomClient:
        class _Boomer:
            def create(self, **kwargs: Any) -> _FakeResponse:
                raise RuntimeError("ollama unreachable")

        def __init__(self) -> None:
            self.messages = _BoomClient._Boomer()

    out = retro_mod.run_retrospective(
        audit_path=audit,
        repo_dir=tmp_path,
        output_dir=tmp_path / "reports",
        days=7,
        client=_BoomClient(),
        mlflow_loader=_fake_mlflow_loader_factory({}),
        git_loader=_fake_git_loader_factory([]),
        now=now,
    )
    body = out.read_text(encoding="utf-8")
    # We still write a Markdown file with the failure message in the body.
    assert "LLM call failed" in body or "ollama unreachable" in body


def test_load_mlflow_runs_returns_empty_when_mlflow_missing(
    retro_mod, monkeypatch
) -> None:
    """When ``mlflow`` cannot be imported, the loader returns an empty dict."""
    import builtins

    real_import = builtins.__import__

    def _no_mlflow(name: str, *a: Any, **kw: Any) -> Any:
        if name == "mlflow":
            raise ImportError("mlflow not installed")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", _no_mlflow)
    out = retro_mod.load_mlflow_runs(
        domains=("crypto",),
        since=datetime.now(UTC) - timedelta(days=7),
    )
    assert out == {}


def test_load_git_log_handles_missing_repo(retro_mod, tmp_path) -> None:
    """Pointing at a non-git directory should yield ``[]``, not raise."""
    out = retro_mod.load_git_log(repo_dir=tmp_path, since="1 day ago")
    assert out == []
