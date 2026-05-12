"""Tests for the Ollama tool-calling dispatcher (Phase D).

We mock the httpx.AsyncClient so the tests never reach the network. The
dispatcher exercise covers: 0/1/3 tool calls, whitelist rejection,
Grafana link generation, metric emission, session JSONL.
"""

from __future__ import annotations

import json
import sys
import urllib.parse
from typing import Any
from unittest.mock import patch

import pytest


@pytest.fixture()
def llm_nlq(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SIBYL_GRAFANA_URL", "https://grafana.test")
    # Ensure tools module is fresh so SIBYL_DATA_DIR sticks
    for mod in ("sibyl.monitoring.llm_tools", "sibyl.monitoring.llm_nlq"):
        if mod in sys.modules:
            del sys.modules[mod]
    from sibyl.monitoring import llm_nlq

    return llm_nlq


def _fake_resp(payload: dict) -> Any:
    """Build an object that quacks like httpx.Response with JSON payload."""

    class _R:
        def __init__(self, p):
            self._p = p

        def raise_for_status(self):
            return None

        def json(self):
            return self._p

    return _R(payload)


class _FakeClient:
    """Capture calls to .post and return scripted responses."""

    def __init__(self, scripted: list[dict]):
        self.scripted = list(scripted)
        self.calls: list[dict[str, Any]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def post(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        if not self.scripted:
            raise RuntimeError("scripted responses exhausted")
        return _fake_resp(self.scripted.pop(0))


# ---------------------------------------------------------------------------
# Loop behavior
# ---------------------------------------------------------------------------


class TestAnswerLoop:
    @pytest.mark.asyncio
    async def test_ssh_key_upload_request_short_circuits(self, llm_nlq):
        with patch("httpx.AsyncClient") as async_client:
            ans = await llm_nlq.answer("can you upload my SSH key for me?")

        async_client.assert_not_called()
        assert "can’t upload SSH keys" in ans.text
        assert ans.tool_call_count == 0
        assert ans.citations == []

    @pytest.mark.asyncio
    async def test_pr_request_without_repo_short_circuits(self, llm_nlq):
        with patch("httpx.AsyncClient") as async_client:
            ans = await llm_nlq.answer("please open a pull request for this")

        async_client.assert_not_called()
        assert "target repository" in ans.text
        assert ans.tool_call_count == 0
        assert ans.citations == []

    @pytest.mark.asyncio
    async def test_ssh_non_upload_question_does_not_short_circuit(self, llm_nlq):
        client = _FakeClient([{"message": {"role": "assistant", "content": "ok"}}])
        with patch("httpx.AsyncClient", return_value=client) as async_client:
            ans = await llm_nlq.answer("how do I configure SSH key-based authentication?")

        async_client.assert_called_once()
        assert ans.text == "ok"

    @pytest.mark.asyncio
    async def test_non_pr_phrase_does_not_short_circuit(self, llm_nlq):
        client = _FakeClient([{"message": {"role": "assistant", "content": "ok"}}])
        with patch("httpx.AsyncClient", return_value=client) as async_client:
            ans = await llm_nlq.answer("I need to create progress reports for ops")

        async_client.assert_called_once()
        assert ans.text == "ok"

    @pytest.mark.asyncio
    async def test_open_progress_phrase_does_not_short_circuit(self, llm_nlq):
        client = _FakeClient([{"message": {"role": "assistant", "content": "ok"}}])
        with patch("httpx.AsyncClient", return_value=client) as async_client:
            ans = await llm_nlq.answer("please open progress reports for this week")

        async_client.assert_called_once()
        assert ans.text == "ok"

    @pytest.mark.asyncio
    async def test_pr_request_with_path_like_token_still_requires_repo(self, llm_nlq):
        with patch("httpx.AsyncClient") as async_client:
            ans = await llm_nlq.answer("please open pr for path/to/repo")

        async_client.assert_not_called()
        assert "target repository" in ans.text

    @pytest.mark.asyncio
    async def test_pr_request_with_owner_repo_does_not_short_circuit(self, llm_nlq):
        client = _FakeClient([{"message": {"role": "assistant", "content": "ok"}}])
        with patch("httpx.AsyncClient", return_value=client) as async_client:
            ans = await llm_nlq.answer("please open pr for raold/sibyl")

        async_client.assert_called_once()
        assert ans.text == "ok"

    @pytest.mark.asyncio
    async def test_zero_tool_calls_returns_text(self, llm_nlq):
        client = _FakeClient(
            [
                {"message": {"role": "assistant", "content": "Hello, world."}},
            ]
        )
        with patch.object(llm_nlq, "httpx", create=True) as _:
            with patch("httpx.AsyncClient", return_value=client):
                ans = await llm_nlq.answer("hi", max_tool_calls=2)

        assert ans.text == "Hello, world."
        assert ans.tool_call_count == 0
        assert ans.citations == []
        assert ans.grafana_link is None
        assert ans.error is None

    @pytest.mark.asyncio
    async def test_one_tool_call_then_text(self, llm_nlq):
        scripted = [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "list_active_strategies",
                                "arguments": {},
                            }
                        }
                    ],
                }
            },
            {"message": {"role": "assistant", "content": "All armed."}},
        ]
        client = _FakeClient(scripted)
        with patch("httpx.AsyncClient", return_value=client):
            with patch(
                "sibyl.monitoring.llm_tools.list_active_strategies",
                return_value=[{"name": "nhl", "armed": True}],
            ):
                ans = await llm_nlq.answer("what's running?", max_tool_calls=2)

        assert ans.tool_call_count == 1
        assert ans.text == "All armed."
        assert ans.citations[0]["tool"] == "list_active_strategies"
        # Tool result should be present in the second request's messages.
        assert len(client.calls) == 2
        msgs2 = client.calls[1]["json"]["messages"]
        tool_msgs = [m for m in msgs2 if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        assert tool_msgs[0]["name"] == "list_active_strategies"

    @pytest.mark.asyncio
    async def test_caps_at_max_tool_calls(self, llm_nlq):
        # Always emit a tool call — model wants to keep going.
        loop_response = {
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "list_active_strategies",
                            "arguments": {},
                        }
                    }
                ],
            }
        }
        # 3 tool-emitting iterations + 1 forced-text iteration on the cap pass.
        scripted = [
            loop_response,
            loop_response,
            loop_response,
            {"message": {"content": "Forced final text."}},
        ]
        client = _FakeClient(scripted)
        with patch("httpx.AsyncClient", return_value=client):
            with patch(
                "sibyl.monitoring.llm_tools.list_active_strategies",
                return_value=[],
            ):
                ans = await llm_nlq.answer("loop?", max_tool_calls=3)

        # 3 dispatched tool calls
        assert ans.tool_call_count == 3
        # Final iteration was forced no-tools.
        last_call = client.calls[-1]
        assert "tools" not in last_call["json"]
        assert ans.text == "Forced final text."

    @pytest.mark.asyncio
    async def test_promql_whitelist_rejection_path(self, llm_nlq):
        scripted = [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "prom_query",
                                "arguments": {"expr": "up"},  # not sibyl_*
                            }
                        }
                    ],
                }
            },
            {"message": {"role": "assistant", "content": "rejected!"}},
        ]
        client = _FakeClient(scripted)
        with patch("httpx.AsyncClient", return_value=client):
            ans = await llm_nlq.answer("?", max_tool_calls=2)

        # Tool was dispatched but returned a whitelist error.
        assert ans.tool_call_count == 1
        cite = ans.citations[0]
        assert cite["tool"] == "prom_query"
        assert "error" in cite["result_summary"]

    @pytest.mark.asyncio
    async def test_grafana_link_generation(self, llm_nlq):
        expr = "sum(rate(sibyl_realized_pnl_usd_total[5m]))"
        scripted = [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "prom_query",
                                "arguments": {"expr": expr},
                            }
                        }
                    ],
                }
            },
            {"message": {"role": "assistant", "content": "ok"}},
        ]
        client = _FakeClient(scripted)
        with patch("httpx.AsyncClient", return_value=client):
            with patch(
                "sibyl.monitoring.llm_tools.prom_query",
                return_value={
                    "status": "success",
                    "result_type": "vector",
                    "result": [],
                    "warning": None,
                },
            ):
                ans = await llm_nlq.answer("pnl?", max_tool_calls=2)

        assert ans.grafana_link is not None
        assert ans.grafana_link.startswith("https://grafana.test/explore")
        # The URL-encoded "left" param should contain our expression
        parsed = urllib.parse.urlparse(ans.grafana_link)
        qs = urllib.parse.parse_qs(parsed.query)
        left = json.loads(qs["left"][0])
        assert left["queries"][0]["expr"] == expr

    @pytest.mark.asyncio
    async def test_session_jsonl_written(self, llm_nlq, tmp_path):
        scripted = [{"message": {"content": "hi"}}]
        client = _FakeClient(scripted)
        with patch("httpx.AsyncClient", return_value=client):
            await llm_nlq.answer("hello?", max_tool_calls=1)

        sessions_dir = tmp_path / "llm_nlq"
        files = list(sessions_dir.glob("sessions_*.jsonl"))
        assert len(files) == 1
        rows = [json.loads(line) for line in files[0].read_text().splitlines() if line]
        assert len(rows) == 1
        assert rows[0]["question"] == "hello?"
        assert rows[0]["final_text"] == "hi"

    @pytest.mark.asyncio
    async def test_metrics_emitted_per_tool_call(self, llm_nlq):
        from prometheus_client import REGISTRY

        # snapshot tool counter for "list_active_strategies" before
        def _value() -> float:
            metric = REGISTRY._names_to_collectors.get("sibyl_llm_tool_calls_total")
            if metric is None:
                return 0.0
            for sample_family in metric.collect():
                for sample in sample_family.samples:
                    if (
                        sample.name == "sibyl_llm_tool_calls_total"
                        and sample.labels.get("tool") == "list_active_strategies"
                    ):
                        return float(sample.value)
            return 0.0

        before = _value()

        scripted = [
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "list_active_strategies", "arguments": {}}}
                    ],
                }
            },
            {"message": {"content": "ok"}},
        ]
        client = _FakeClient(scripted)
        with patch("httpx.AsyncClient", return_value=client):
            with patch(
                "sibyl.monitoring.llm_tools.list_active_strategies",
                return_value=[],
            ):
                await llm_nlq.answer("q?", max_tool_calls=2)

        after = _value()
        assert after == before + 1.0


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestExtractToolCalls:
    def test_extracts_tool_calls(self, llm_nlq):
        message = {
            "tool_calls": [{"function": {"name": "rag_search", "arguments": {"query": "x"}}}]
        }
        out = llm_nlq._extract_tool_calls(message)
        assert out == [{"name": "rag_search", "arguments": {"query": "x"}}]

    def test_handles_string_arguments(self, llm_nlq):
        # Some Ollama versions return arguments as a JSON string.
        message = {
            "tool_calls": [{"function": {"name": "rag_search", "arguments": '{"query": "y"}'}}]
        }
        out = llm_nlq._extract_tool_calls(message)
        assert out == [{"name": "rag_search", "arguments": {"query": "y"}}]

    def test_no_tool_calls_returns_empty(self, llm_nlq):
        assert llm_nlq._extract_tool_calls({}) == []
        assert llm_nlq._extract_tool_calls({"tool_calls": "not a list"}) == []


class TestBuildGrafanaLink:
    def test_includes_expr_url_encoded(self, llm_nlq, monkeypatch):
        monkeypatch.setenv("SIBYL_GRAFANA_URL", "https://grafana.test")
        url = llm_nlq._build_grafana_link("sibyl_drawdown_pct")
        parsed = urllib.parse.urlparse(url)
        assert parsed.netloc == "grafana.test"
        assert parsed.path == "/explore"
        qs = urllib.parse.parse_qs(parsed.query)
        left = json.loads(qs["left"][0])
        assert left["queries"][0]["expr"] == "sibyl_drawdown_pct"
        assert left["datasource"] == "prometheus"


class TestDispatchTool:
    def test_unknown_tool_returns_error(self, llm_nlq):
        out = llm_nlq._dispatch_tool("does_not_exist", {})
        assert out == {"error": "unknown tool: does_not_exist"}

    def test_bad_arguments_returns_error(self, llm_nlq):
        # list_active_strategies takes no args
        with patch(
            "sibyl.monitoring.llm_tools.list_active_strategies",
            side_effect=TypeError("unexpected kwarg"),
        ):
            out = llm_nlq._dispatch_tool("list_active_strategies", {"oops": 1})
        assert "error" in out
