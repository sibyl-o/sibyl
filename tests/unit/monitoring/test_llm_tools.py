"""Tests for the four /sibyl ask tools (Phase D).

We mock httpx + the RAGIndex; tests never reach the network.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest


@pytest.fixture()
def llm_tools_module(tmp_path, monkeypatch):
    """Reload the module fresh per test so module-level state is clean."""
    monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
    if "sibyl.monitoring.llm_tools" in sys.modules:
        del sys.modules["sibyl.monitoring.llm_tools"]
    from sibyl.monitoring import llm_tools

    return llm_tools


def _cap_hit_text_len(module, n: int) -> int:
    return len(module._cap_hit_text("x" * n))


# ---------------------------------------------------------------------------
# PromQL whitelist
# ---------------------------------------------------------------------------


class TestPromQLWhitelist:
    def test_allows_sibyl_metric(self, llm_tools_module):
        assert llm_tools_module._whitelist_promql("sibyl_drawdown_pct") is None

    def test_allows_node_metric(self, llm_tools_module):
        assert llm_tools_module._whitelist_promql('node_load1{instance="x"}') is None

    def test_allows_aggregations_over_sibyl(self, llm_tools_module):
        expr = "sum by (strategy) (rate(sibyl_realized_pnl_usd_total[5m]))"
        assert llm_tools_module._whitelist_promql(expr) is None

    def test_rejects_non_sibyl_namespace(self, llm_tools_module):
        reason = llm_tools_module._whitelist_promql("up")
        assert reason is not None
        assert "namespace" in reason.lower() or "sibyl" in reason.lower()

    def test_rejects_label_replace(self, llm_tools_module):
        reason = llm_tools_module._whitelist_promql(
            'label_replace(sibyl_drawdown_pct, "x", "y", "strategy", ".*")'
        )
        assert reason is not None
        assert "label_replace" in reason

    def test_rejects_label_join(self, llm_tools_module):
        reason = llm_tools_module._whitelist_promql(
            'label_join(sibyl_open_positions, "z", ",", "domain")'
        )
        assert reason is not None
        assert "label_join" in reason

    def test_rejects_pathological_count(self, llm_tools_module):
        reason = llm_tools_module._whitelist_promql('count({job=~".+"})')
        assert reason is not None
        assert "cardinality" in reason.lower()

    def test_rejects_empty(self, llm_tools_module):
        assert llm_tools_module._whitelist_promql("") is not None
        assert llm_tools_module._whitelist_promql("   ") is not None


# ---------------------------------------------------------------------------
# prom_query
# ---------------------------------------------------------------------------


class _FakeResp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import httpx

            raise httpx.HTTPStatusError(
                "boom",
                request=None,
                response=None,  # type: ignore[arg-type]
            )

    def json(self) -> dict:
        return self._payload


class TestPromQuery:
    def test_instant_vector_response(self, llm_tools_module, monkeypatch):
        captured: dict = {}

        def fake_get(url, params, timeout):
            captured["url"] = url
            captured["params"] = params
            captured["timeout"] = timeout
            return _FakeResp(
                200,
                {
                    "status": "success",
                    "data": {
                        "resultType": "vector",
                        "result": [
                            {"metric": {"__name__": "sibyl_drawdown_pct"}, "value": [123, "0.05"]},
                        ],
                    },
                    "warnings": [],
                },
            )

        with patch("httpx.get", side_effect=fake_get):
            out = llm_tools_module.prom_query("sibyl_drawdown_pct", prom_url="http://prom:9090")

        assert out["status"] == "success"
        assert out["result_type"] == "vector"
        assert len(out["result"]) == 1
        assert captured["url"] == "http://prom:9090/api/v1/query"
        assert captured["params"] == {"query": "sibyl_drawdown_pct"}

    def test_range_matrix_response(self, llm_tools_module):
        def fake_get(url, params, timeout):
            return _FakeResp(
                200,
                {
                    "status": "success",
                    "data": {
                        "resultType": "matrix",
                        "result": [
                            {
                                "metric": {"strategy": "momo"},
                                "values": [[1, "1.0"], [2, "2.0"]],
                            }
                        ],
                    },
                },
            )

        with patch("httpx.get", side_effect=fake_get) as mock_get:
            out = llm_tools_module.prom_query(
                "sibyl_drawdown_pct", range_minutes=15, prom_url="http://p:9090"
            )

        assert out["status"] == "success"
        assert out["result_type"] == "matrix"
        # Range query hits /query_range not /query
        call = mock_get.call_args_list[0]
        assert call.args[0].endswith("/api/v1/query_range")
        params = call.kwargs["params"] if "params" in call.kwargs else call.args[1]
        assert "start" in params and "end" in params and params["step"] == "30s"

    def test_whitelist_rejection_short_circuits(self, llm_tools_module):
        with patch("httpx.get") as mock_get:
            out = llm_tools_module.prom_query("up")
        assert out["status"] == "error"
        assert "rejected by whitelist" in out["warning"]
        mock_get.assert_not_called()

    def test_whitelist_rejects_label_replace(self, llm_tools_module):
        with patch("httpx.get") as mock_get:
            out = llm_tools_module.prom_query(
                'label_replace(sibyl_drawdown_pct, "x", "y", "strategy", ".*")'
            )
        assert out["status"] == "error"
        assert "label_replace" in out["warning"]
        mock_get.assert_not_called()

    def test_uses_env_var_for_default_url(self, llm_tools_module, monkeypatch):
        monkeypatch.setenv("SIBYL_PROMETHEUS_URL", "http://override:1234")
        seen: dict = {}

        def fake_get(url, params, timeout):
            seen["url"] = url
            return _FakeResp(
                200, {"status": "success", "data": {"resultType": "vector", "result": []}}
            )

        with patch("httpx.get", side_effect=fake_get):
            llm_tools_module.prom_query("sibyl_drawdown_pct")
        assert seen["url"].startswith("http://override:1234")

    def test_prometheus_error_response(self, llm_tools_module):
        def fake_get(url, params, timeout):
            return _FakeResp(200, {"status": "error", "error": "bad query"})

        with patch("httpx.get", side_effect=fake_get):
            out = llm_tools_module.prom_query("sibyl_x")
        assert out["status"] == "error"
        assert "bad query" in out["warning"]


# ---------------------------------------------------------------------------
# rag_search
# ---------------------------------------------------------------------------


class TestRagSearch:
    def test_returns_list_of_dict_shape(self, llm_tools_module, tmp_path, monkeypatch):
        # Build a fake RAGIndex.load return value with a fake .search.
        from sibyl.research.rag_index import Document

        class _FakeIdx:
            def search(self, query, k):
                assert query == "kill switch"
                return [
                    (0.93, Document(id="abc", source_type="commit", text="fixed kill")),
                    (0.81, Document(id="def", source_type="research", text="research note")),
                ]

        # Point the resolver at a sentinel path that exists.
        idx_path = tmp_path / "idx.pkl"
        idx_path.write_bytes(b"")
        monkeypatch.setenv("SIBYL_RAG_INDEX_PATH", str(idx_path))

        with patch(
            "sibyl.research.rag_index.RAGIndex.load",
            return_value=_FakeIdx(),
        ):
            out = llm_tools_module.rag_search("kill switch", k=2)

        assert isinstance(out, list)
        assert len(out) == 2
        for hit in out:
            assert set(hit.keys()) == {"id", "source_type", "text", "score"}
        assert out[0]["id"] == "abc"
        assert out[0]["score"] == pytest.approx(0.93)

    def test_long_hit_text_is_capped_with_a_marker(self, llm_tools_module, tmp_path, monkeypatch):
        """The chunked index can return a 100k-char doc; the chat prompt gets a bounded slice."""
        from sibyl.research.rag_index import Document

        cap = llm_tools_module.RAG_HIT_MAX_CHARS
        at_cap = "a" * cap
        over = "b" * (cap + 1)

        class _FakeIdx:
            def search(self, query, k):
                return [
                    (0.9, Document(id="over", source_type="commit", text=over)),
                    (0.8, Document(id="at", source_type="report", text=at_cap)),
                ]

        idx_path = tmp_path / "idx.pkl"
        idx_path.write_bytes(b"")
        monkeypatch.setenv("SIBYL_RAG_INDEX_PATH", str(idx_path))
        with patch("sibyl.research.rag_index.RAGIndex.load", return_value=_FakeIdx()):
            out = llm_tools_module.rag_search("q", k=2)

        # 8,410 chars is the longest commit measured (2026-10-19, live Ollama
        # 0.40.4) that fit nomic's 2048 tokens and so was returnable before
        # chunking; 8,183 is the next. The cap must leave both whole.
        assert cap == 8500
        assert _cap_hit_text_len(llm_tools_module, 8410) == 8410
        assert _cap_hit_text_len(llm_tools_module, 8183) == 8183
        assert out[0]["text"].startswith("b" * cap)
        assert "b" * (cap + 1) not in out[0]["text"]
        assert out[0]["text"].endswith(f"[... truncated: first {cap} of {cap + 1} chars shown]")
        assert out[1]["text"] == at_cap  # exactly at the cap: untouched
        assert set(out[0].keys()) == {"id", "source_type", "text", "score"}

    def test_a_hit_with_no_text_does_not_raise(self, llm_tools_module, tmp_path, monkeypatch):
        """rag_search never raises: a stored doc whose text is None comes back as ""."""
        from sibyl.research.rag_index import Document

        class _FakeIdx:
            def search(self, query, k):
                return [(0.9, Document(id="none", source_type="commit", text=None))]

        idx_path = tmp_path / "idx.pkl"
        idx_path.write_bytes(b"")
        monkeypatch.setenv("SIBYL_RAG_INDEX_PATH", str(idx_path))
        with patch("sibyl.research.rag_index.RAGIndex.load", return_value=_FakeIdx()):
            out = llm_tools_module.rag_search("q", k=1)
        assert out == [{"id": "none", "source_type": "commit", "text": "", "score": 0.9}]

    def test_empty_query_returns_empty(self, llm_tools_module):
        assert llm_tools_module.rag_search("") == []
        assert llm_tools_module.rag_search("   ") == []

    def test_missing_index_returns_empty(self, llm_tools_module, tmp_path, monkeypatch):
        monkeypatch.setenv("SIBYL_RAG_INDEX_PATH", str(tmp_path / "missing.pkl"))
        out = llm_tools_module.rag_search("anything")
        assert out == []


# ---------------------------------------------------------------------------
# audit_trail_window
# ---------------------------------------------------------------------------


class TestAuditTrailWindow:
    def _write_audit(self, path: Path, rows: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r) + "\n")

    def test_window_filter(self, llm_tools_module, tmp_path):
        path = tmp_path / "audit_trail.jsonl"
        self._write_audit(
            path,
            [
                {"event_type": "kill_switch", "ts": "2026-04-23T10:00:00.000000Z"},
                {"event_type": "order_fill", "ts": "2026-04-24T10:00:00.000000Z"},
                {"event_type": "operator_override", "ts": "2026-04-25T10:00:00.000000Z"},
            ],
        )
        # Window covers only the middle row.
        out = llm_tools_module.audit_trail_window("2026-04-24T00:00:00Z", "2026-04-24T23:59:59Z")
        assert len(out) == 1
        assert out[0]["event_type"] == "order_fill"

    def test_event_type_filter(self, llm_tools_module, tmp_path):
        path = tmp_path / "audit_trail.jsonl"
        self._write_audit(
            path,
            [
                {"event_type": "kill_switch", "ts": "2026-04-25T01:00:00.000000Z"},
                {"event_type": "order_fill", "ts": "2026-04-25T02:00:00.000000Z"},
                {"event_type": "kill_switch", "ts": "2026-04-25T03:00:00.000000Z"},
            ],
        )
        out = llm_tools_module.audit_trail_window(
            "2026-04-25T00:00:00Z",
            "2026-04-25T23:59:59Z",
            event_type="kill_switch",
        )
        assert len(out) == 2
        for r in out:
            assert r["event_type"] == "kill_switch"

    def test_malformed_lines_skipped(self, llm_tools_module, tmp_path):
        path = tmp_path / "audit_trail.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            fh.write("not json\n")
            fh.write(json.dumps({"event_type": "x", "ts": "2026-04-25T05:00:00.000000Z"}) + "\n")
            fh.write("\n")
        out = llm_tools_module.audit_trail_window("2026-04-25T00:00:00Z", "2026-04-25T23:59:59Z")
        assert len(out) == 1

    def test_invalid_window_returns_empty(self, llm_tools_module):
        # end before start
        assert (
            llm_tools_module.audit_trail_window("2026-04-25T10:00:00Z", "2026-04-25T09:00:00Z")
            == []
        )


# ---------------------------------------------------------------------------
# list_active_strategies
# ---------------------------------------------------------------------------


class TestListActiveStrategies:
    def test_aggregates_paper_states(self, llm_tools_module, tmp_path, monkeypatch):
        # Book files: one with positions, one retired (B1: never listed), the rest
        # absent (listed with their state, never silently dropped).
        (tmp_path / "paper_futures_state.json").write_text(
            json.dumps(
                {
                    "cash_cents": 50_000,
                    "realized_pnl_cents": 2_000,
                    "unrealized_pnl_cents": 0,
                    "day_start_equity_cents": 50_000,
                    "positions": {
                        "GAME-A": {"quantity": 5},
                        "GAME-B": {"quantity": 0},
                    },
                }
            )
        )
        (tmp_path / "paper_crypto_state.json").write_text(
            json.dumps({"cash_cents": 100_000, "realized_pnl_cents": 0, "positions": {}})
        )

        out = llm_tools_module.list_active_strategies()

        names = {r["name"] for r in out}
        assert "futures" in names
        assert "crypto" not in names  # retired book
        assert "nhl" not in names and "mlb" not in names  # retired 2026-11-28
        nfl = next(r for r in out if r["name"] == "nfl")
        assert nfl["state"] == "no checkpoint configured"
        assert nfl["day_pnl_usd"] is None

        nhl = next(r for r in out if r["name"] == "futures")
        assert nhl["domain"] == "futures"
        # day_start=50000, equity_now=cash+realized+unrealized = 52000 → +20.0 USD
        assert nhl["day_pnl_usd"] == pytest.approx(20.0)
        # one position with quantity > 0
        assert nhl["open_positions"] == 1

    def test_armed_follows_the_books_own_kill_switch(self, llm_tools_module, tmp_path, monkeypatch):
        """B1 fold: "armed" is the book's OWN latch; the portal halt file has no effect
        on any book's trader, so it is reported as present, never as a halt."""
        (tmp_path / "paper_futures_state.json").write_text(
            json.dumps(
                {"cash_cents": 100, "realized_pnl_cents": 0, "positions": {},
                 "kill_switch": {"triggered": True}}
            )
        )  # fmt: skip
        (tmp_path / "paper_economics_state.json").write_text(
            json.dumps(
                {"cash_cents": 100, "realized_pnl_cents": 0, "positions": {},
                 "kill_switch": {"triggered": False}}
            )
        )  # fmt: skip
        with patch(
            "sibyl.monitoring.strategy_kill_switch.is_halted",
            side_effect=lambda name: name == "economics",
        ):
            out = llm_tools_module.list_active_strategies()

        rows = {r["name"]: r for r in out}
        assert rows["futures"]["armed"] is False  # its own latch
        assert rows["economics"]["armed"] is True  # a portal file, but its latch is clear
        assert rows["economics"]["portal_halt_file"] is True

    def test_includes_tournament_variants(self, llm_tools_module, tmp_path):
        (tmp_path / "tournament").mkdir()
        leaderboard = tmp_path / "tournament" / "leaderboard_latest.json"
        leaderboard.write_text(
            json.dumps(
                {
                    "variants": {
                        "momo_v3": {
                            "domain": "equities",
                            "n_filled": 4,
                            "realized_7d_cents": 1500,
                        }
                    }
                }
            )
        )
        out = llm_tools_module.list_active_strategies()
        names = {r["name"] for r in out}
        assert "momo_v3" in names
        v = next(r for r in out if r["name"] == "momo_v3")
        assert v["domain"] == "equities"
        assert v["open_positions"] == 4
        assert v["day_pnl_usd"] == pytest.approx(15.0)

    def test_every_book_listed_without_data(self, llm_tools_module, tmp_path):
        # No book files in tmp_path: every live book is still listed (B1), each
        # with the reason it has no numbers; no tournament rows.
        from sibyl.monitoring.books import enumerate_books

        out = llm_tools_module.list_active_strategies()
        assert [r["name"] for r in out] == [b.key for b in enumerate_books()]
        assert all(r["day_pnl_usd"] is None and r.get("state") for r in out)
