"""Tests for ``scripts/overnight_log_review.py``."""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture
def log_review_mod():
    path = _SCRIPTS_DIR / "overnight_log_review.py"
    spec = importlib.util.spec_from_file_location("overnight_log_review", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["overnight_log_review"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("overnight_log_review", None)


@dataclass
class _FakeTextBlock:
    text: str
    type: str = "text"


@dataclass
class _FakeResponse:
    content: list[_FakeTextBlock]


@dataclass
class _FakeMessagesProxy:
    scripted: dict[str, str]  # keyed by service name substring
    calls: list[dict[str, Any]] = field(default_factory=list)

    def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs)
        content = kwargs["messages"][0]["content"]
        for key, resp in self.scripted.items():
            if key in content:
                return _FakeResponse(content=[_FakeTextBlock(text=resp)])
        return _FakeResponse(content=[_FakeTextBlock(text='{"anomaly_score": 0}')])


class _FakeClient:
    def __init__(self, scripted: dict[str, str]) -> None:
        self.messages = _FakeMessagesProxy(scripted=scripted)


def _sample_journal() -> str:
    return (
        "2026-04-24T05:00:01+00:00 gmk sibyl-alpha[101]: startup ok\n"
        "2026-04-24T05:00:02+00:00 gmk sibyl-alpha[101]: tick\n"
        "2026-04-24T05:00:03+00:00 gmk sibyl-beta[201]: OOM killer invoked\n"
        "2026-04-24T05:00:04+00:00 gmk sibyl-beta[201]: process died\n"
    )


def test_chunk_by_service_splits_units(log_review_mod) -> None:
    chunks = log_review_mod._chunk_by_service(_sample_journal())
    assert set(chunks) == {"sibyl-alpha", "sibyl-beta"}
    assert "startup ok" in chunks["sibyl-alpha"]
    assert "OOM killer invoked" in chunks["sibyl-beta"]


def test_chunk_by_service_truncates_to_tail(log_review_mod) -> None:
    # Build 30k chars of lines for one unit.
    lines = [f"2026-04-24T05:00:{i:02d}+00:00 gmk sibyl-alpha[1]: {'x' * 200}" for i in range(200)]
    raw = "\n".join(lines)
    chunks = log_review_mod._chunk_by_service(raw, max_chars=5_000)
    assert len(chunks["sibyl-alpha"]) <= 5_000
    # Tail-preserving: the last line should still be there.
    assert "sibyl-alpha[1]" in chunks["sibyl-alpha"]


def test_run_log_review_no_data_writes_placeholder(log_review_mod, tmp_path) -> None:
    out = log_review_mod.run_log_review(
        since="24 hours ago",
        output_dir=tmp_path,
        journalctl_impl=lambda *a, **kw: "",
        client=_FakeClient({}),
    )
    assert out.exists()
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert rows[0]["service"] == "__meta__"


def test_run_log_review_anomaly_detected_triggers_webhook(log_review_mod, tmp_path) -> None:
    scripted = {
        "sibyl-alpha": '{"service": "sibyl-alpha", "anomaly_score": 5, "summary": "fine", "action_recommended": "none"}',
        "sibyl-beta": '{"service": "sibyl-beta", "anomaly_score": 92, "summary": "OOM", "action_recommended": "investigate"}',
    }
    webhook_calls: list[dict] = []

    def _fake_post(url: str, payload: dict) -> bool:
        webhook_calls.append({"url": url, "payload": payload})
        return True

    with patch.object(log_review_mod, "_post_webhook", _fake_post):
        out = log_review_mod.run_log_review(
            since="24 hours ago",
            output_dir=tmp_path,
            webhook_url="https://example.test/hook",
            alert_threshold=70,
            journalctl_impl=lambda *a, **kw: _sample_journal(),
            client=_FakeClient(scripted),
        )

    assert out.exists()
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    by_svc = {r["service"]: r for r in rows}
    assert by_svc["sibyl-alpha"]["anomaly_score"] == 5
    assert by_svc["sibyl-beta"]["anomaly_score"] == 92
    # Webhook fired once with both services' full info + alert subset.
    assert len(webhook_calls) == 1
    payload = webhook_calls[0]["payload"]
    assert payload["alert_count"] == 1
    assert payload["alerts"][0]["service"] == "sibyl-beta"


def test_run_log_review_no_alerts_skips_webhook(log_review_mod, tmp_path) -> None:
    scripted = {
        "sibyl-alpha": '{"service": "sibyl-alpha", "anomaly_score": 5, "summary": "fine", "action_recommended": "none"}',
        "sibyl-beta": '{"service": "sibyl-beta", "anomaly_score": 20, "summary": "fine", "action_recommended": "none"}',
    }
    webhook_calls: list[dict] = []
    with patch.object(
        log_review_mod, "_post_webhook", lambda u, p: webhook_calls.append({"u": u, "p": p}) or True
    ):
        log_review_mod.run_log_review(
            since="24 hours ago",
            output_dir=tmp_path,
            webhook_url="https://example.test/hook",
            alert_threshold=70,
            journalctl_impl=lambda *a, **kw: _sample_journal(),
            client=_FakeClient(scripted),
        )
    assert webhook_calls == []


def test_review_chunks_time_budget_marks_unreviewed_units(log_review_mod) -> None:
    # A zero budget aborts before any LLM call. Un-reviewed units must be flagged
    # honestly, NOT rendered as clean (score 0) reviews — otherwise a real
    # anomaly in a skipped unit hides behind an all-clear.
    chunks = {"sibyl-alpha": "log a", "sibyl-beta": "log b"}
    rows = log_review_mod._review_chunks(
        chunks, model="m", client=_FakeClient({}), time_budget_s=0.0
    )
    assert len(rows) == 2
    for row in rows:
        assert row["aborted"] is True
        assert row["aborted_reason"] == "time_budget"
        assert "not reviewed" in row["summary"]
        assert not row.get("parse_error")
        assert row["anomaly_score"] == 0


def test_run_log_review_time_budget_writes_partial_and_no_false_alert(
    log_review_mod, tmp_path
) -> None:
    # A blown budget must still write a file (partial output beats a SIGTERM's
    # zero output) and must NOT fire the anomaly webhook off un-reviewed units.
    webhook_calls: list[dict] = []
    with patch.object(
        log_review_mod, "_post_webhook", lambda u, p: webhook_calls.append({"u": u, "p": p}) or True
    ):
        out = log_review_mod.run_log_review(
            since="24 hours ago",
            output_dir=tmp_path,
            webhook_url="https://example.test/hook",
            alert_threshold=70,
            journalctl_impl=lambda *a, **kw: _sample_journal(),
            client=_FakeClient({}),
            time_budget_s=0.0,
        )
    assert out.exists()
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    assert rows
    assert all(r.get("aborted") for r in rows)
    assert webhook_calls == []


def test_run_log_review_non_sibyl_lines_filtered(log_review_mod, tmp_path) -> None:
    mixed = _sample_journal() + "2026-04-24T05:00:10+00:00 gmk sshd[999]: login\n"
    out = log_review_mod.run_log_review(
        since="24 hours ago",
        output_dir=tmp_path,
        journalctl_impl=lambda *a, **kw: mixed,
        client=_FakeClient(
            {
                "sibyl-": '{"service": "x", "anomaly_score": 0, "summary": "s", "action_recommended": "n"}'
            }
        ),
    )
    rows = [json.loads(line) for line in out.read_text().splitlines() if line]
    services = {r["service"] for r in rows}
    assert "sshd" not in services
