"""Tests for DuckDB-based JSONL log querying."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

try:
    import duckdb  # noqa: F401

    HAS_DUCKDB = True
except ImportError:
    HAS_DUCKDB = False

pytestmark = pytest.mark.skipif(not HAS_DUCKDB, reason="duckdb not installed")


def _write_jsonl(path: Path, events: list[dict]) -> None:
    """Write events to a JSONL file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        for event in events:
            f.write(json.dumps(event, default=str) + "\n")


def _ts(offset_seconds: int = 0) -> str:
    """Generate an ISO timestamp with offset."""
    dt = datetime(2026, 2, 20, 12, 0, 0, tzinfo=UTC) + timedelta(seconds=offset_seconds)
    return dt.isoformat()


@pytest.fixture()
def log_dir(tmp_path: Path) -> Path:
    """Create a temp dir with sample trade log data."""
    events = [
        {
            "timestamp": _ts(0),
            "event": "signal",
            "data": {
                "contract_id": "KXBTC-260220-T100000",
                "side": "yes",
                "price_cents": 55,
                "edge_cents": 5,
                "model_prob": 0.62,
                "risk_approved": True,
                "risk_layer": "all_passed",
                "trace_id": "abc123def456",
                "cycle": 1,
                "strategy": "directional",
            },
        },
        {
            "timestamp": _ts(1),
            "event": "order",
            "data": {
                "order_id": "ord-001",
                "contract_id": "KXBTC-260220-T100000",
                "side": "yes",
                "price_cents": 55,
                "quantity": 10,
                "strategy": "directional",
                "trace_id": "abc123def456",
                "cycle": 1,
            },
        },
        {
            "timestamp": _ts(2),
            "event": "fill",
            "data": {
                "contract_id": "KXBTC-260220-T100000",
                "side": "yes",
                "price_cents": 55,
                "quantity": 10,
                "pnl_cents": 0,
                "trace_id": "abc123def456",
            },
        },
        {
            "timestamp": _ts(10),
            "event": "signal",
            "data": {
                "contract_id": "KXETH-260220-T5000",
                "side": "no",
                "price_cents": 40,
                "edge_cents": 3,
                "model_prob": 0.45,
                "risk_approved": False,
                "risk_layer": "liquidity_gate",
                "trace_id": "def789ghi012",
                "cycle": 2,
                "strategy": "directional",
            },
        },
        {
            "timestamp": _ts(60),
            "event": "signal",
            "data": {
                "contract_id": "KXBTC-260221-T105000",
                "side": "yes",
                "price_cents": 62,
                "edge_cents": 7,
                "model_prob": 0.70,
                "risk_approved": True,
                "risk_layer": "all_passed",
                "trace_id": "ghi345jkl678",
                "cycle": 3,
                "strategy": "directional",
            },
        },
        {
            "timestamp": _ts(61),
            "event": "fill",
            "data": {
                "contract_id": "KXBTC-260221-T105000",
                "side": "yes",
                "price_cents": 62,
                "quantity": 5,
                "pnl_cents": 50,
                "trace_id": "ghi345jkl678",
            },
        },
        {
            "timestamp": _ts(120),
            "event": "equity_snapshot",
            "data": {
                "equity_cents": 10500,
                "realized_pnl_cents": 50,
                "unrealized_pnl_cents": 200,
                "trade_count": 2,
            },
        },
    ]

    _write_jsonl(tmp_path / "trades.jsonl", events)
    return tmp_path


class TestLogQueryEngine:
    """Tests for LogQueryEngine."""

    def test_signals_returns_all(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        df = engine.signals(last_n=100)
        assert len(df) == 3  # 3 signal events
        # Should be ordered by timestamp DESC
        assert df.iloc[0]["contract_id"] == "KXBTC-260221-T105000"

    def test_signals_limit(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        df = engine.signals(last_n=2)
        assert len(df) == 2

    def test_signals_filter_by_contract(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        df = engine.signals(contract_id="KXETH")
        assert len(df) == 1
        assert "KXETH" in df.iloc[0]["contract_id"]

    def test_fills_returns_all(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        df = engine.fills()
        assert len(df) == 2  # 2 fill events

    def test_fills_filter_by_contract(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        df = engine.fills(contract_id="T105000")
        assert len(df) == 1
        assert "T105000" in df.iloc[0]["contract_id"]

    def test_fills_filter_by_since(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        # Since just before the second fill
        df = engine.fills(since="2026-02-20T12:00:30")
        assert len(df) == 1
        assert "T105000" in df.iloc[0]["contract_id"]

    def test_trace_returns_full_lifecycle(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        df = engine.trace("abc123def456")
        # Should find signal + order + fill for this trace_id
        assert len(df) == 3
        events = df["event"].tolist()
        assert "signal" in events
        assert "order" in events
        assert "fill" in events
        # Should be ordered by timestamp ASC
        assert df.iloc[0]["event"] == "signal"
        assert df.iloc[-1]["event"] == "fill"

    def test_trace_not_found(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        df = engine.trace("nonexistent123")
        assert df.empty

    def test_latency_stats(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        df = engine.latency_stats()
        assert len(df) == 1  # Single summary row
        assert df.iloc[0]["n_pairs"] == 2  # 2 matched signal-fill pairs

    def test_raw_query(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        sql = "SELECT event, COUNT(*) as cnt FROM logs GROUP BY event ORDER BY cnt DESC"
        df = engine.query(sql)
        assert len(df) > 0
        # Should have counts for signal, fill, order, equity_snapshot
        events = df["event"].tolist()
        assert "signal" in events

    def test_empty_log_dir(self, tmp_path: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(tmp_path))
        df = engine.signals()
        assert df.empty

    def test_escape_sql_injection(self):
        from sibyl.monitoring.log_query import _escape

        assert _escape("test'value") == "test''value"
        assert _escape("normal") == "normal"

    def test_escape_like_sql_injection(self):
        from sibyl.monitoring.log_query import _escape_like

        assert _escape_like("test'value") == "test''value"
        assert _escape_like("normal") == "normal"
        assert _escape_like("100%") == "100\\%"
        assert _escape_like("col_name") == "col\\_name"
        assert _escape_like("a%b_c'd") == "a\\%b\\_c''d"


class TestCheckpointNonblocking:
    """Tests for non-blocking checkpoint."""

    def test_checkpoint_succeeds(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        # Should not raise on in-memory DB
        engine.checkpoint_nonblocking()

    def test_checkpoint_graceful_fallback(self, tmp_path: Path):
        """Checkpoint should not error even on empty/memory DBs."""
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(tmp_path))
        engine.checkpoint_nonblocking()  # no crash


class TestQueryVariant:
    """Tests for VARIANT / json_extract querying."""

    def test_extract_strategy_field(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        df = engine.query_variant("data", "$.strategy")
        # Only signal events have strategy field
        assert len(df) >= 1
        # Values should be non-null strings
        for val in df["value"].tolist():
            assert val is not None

    def test_extract_price_cents(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        df = engine.query_variant("data", "$.price_cents")
        # All signal + order + fill events have price_cents
        assert len(df) >= 3

    def test_extract_missing_path_returns_empty(self, log_dir: Path):
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        df = engine.query_variant("data", "$.nonexistent_field_xyz")
        assert df.empty

    def test_concurrent_reads(self, log_dir: Path):
        """Two read queries should work without blocking each other."""
        from sibyl.monitoring.log_query import LogQueryEngine

        engine = LogQueryEngine(log_dir=str(log_dir))
        df1 = engine.signals(last_n=10)
        df2 = engine.fills()
        # Both should succeed
        assert len(df1) >= 1
        assert len(df2) >= 1


class TestLogQueryEngineEdgeCases:
    """Edge cases for log querying."""

    def test_rotated_logs(self, tmp_path: Path):
        """Should read from rotated log files (trades.jsonl.1, etc.)."""
        from sibyl.monitoring.log_query import LogQueryEngine

        # Main file
        _write_jsonl(
            tmp_path / "trades.jsonl",
            [
                {
                    "timestamp": _ts(0),
                    "event": "signal",
                    "data": {
                        "contract_id": "KXBTC-MAIN",
                        "side": "yes",
                        "price_cents": 50,
                        "risk_approved": True,
                        "trace_id": "main000",
                        "cycle": 1,
                    },
                },
            ],
        )
        # Rotated file (Python RotatingFileHandler style)
        _write_jsonl(
            tmp_path / "trades.jsonl.1",
            [
                {
                    "timestamp": _ts(-3600),
                    "event": "signal",
                    "data": {
                        "contract_id": "KXBTC-ROTATED",
                        "side": "yes",
                        "price_cents": 45,
                        "risk_approved": True,
                        "trace_id": "rot000",
                        "cycle": 1,
                    },
                },
            ],
        )

        engine = LogQueryEngine(log_dir=str(tmp_path))
        df = engine.signals(last_n=100)
        contracts = df["contract_id"].tolist()
        # Should find both main and rotated
        assert "KXBTC-MAIN" in contracts
        assert "KXBTC-ROTATED" in contracts

    def test_malformed_json_line_skipped(self, tmp_path: Path):
        """Lines with malformed JSON should be skipped (ignore_errors=true)."""
        from sibyl.monitoring.log_query import LogQueryEngine

        path = tmp_path / "trades.jsonl"
        with open(path, "w") as f:
            f.write(
                json.dumps(
                    {
                        "timestamp": _ts(0),
                        "event": "signal",
                        "data": {
                            "contract_id": "KXBTC-GOOD",
                            "side": "yes",
                            "price_cents": 50,
                            "risk_approved": True,
                            "trace_id": "good",
                            "cycle": 1,
                        },
                    }
                )
                + "\n"
            )
            f.write("THIS IS NOT JSON\n")
            f.write(
                json.dumps(
                    {
                        "timestamp": _ts(1),
                        "event": "signal",
                        "data": {
                            "contract_id": "KXBTC-ALSO-GOOD",
                            "side": "no",
                            "price_cents": 60,
                            "risk_approved": True,
                            "trace_id": "also",
                            "cycle": 2,
                        },
                    }
                )
                + "\n"
            )

        engine = LogQueryEngine(log_dir=str(tmp_path))
        df = engine.signals(last_n=100)
        assert len(df) >= 1  # At least the valid lines should be readable
