"""Tests for audit trail — append-only JSONL compliance logging."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sibyl.monitoring.audit_trail import AuditTrail

# ============================================================
# Helpers
# ============================================================


@dataclass
class FakeSignal:
    contract_id: str = "KXNFL-26-AFC-KC"
    side: str = "yes"
    quantity: int = 10
    price_cents: int = 62
    edge_cents: int = 7
    model_prob: float = 0.69
    confidence: float = 0.82
    strategy: str = "directional"
    domain: str = "nfl"
    kelly_fraction: float = 0.05
    metadata: dict = field(default_factory=dict)


@dataclass
class FakeOrder:
    order_id: str = "ord-abc123"
    contract_id: str = "KXNFL-26-AFC-KC"
    side: str = "yes"
    price_cents: int = 62
    quantity: int = 10
    order_type: str = "limit"
    exchange_order_id: str = "exch-xyz"
    filled_quantity: int = 10
    avg_fill_price_cents: int = 63


@dataclass
class FakeRiskResult:
    approved: bool = True
    reason: str = ""
    layer: str = ""
    reduced: bool = False
    original_quantity: int = 10
    signal: Any = None


# ============================================================
# Initialization
# ============================================================


class TestInit:
    def test_creates_directory(self, tmp_path):
        log_path = tmp_path / "sub" / "deep" / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        assert log_path.parent.exists()
        audit.close()

    def test_creates_empty_file(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        assert log_path.exists()
        audit.close()


# ============================================================
# Singleton
# ============================================================


class TestSingleton:
    def test_get_instance_returns_same_object(self, tmp_path):
        path = str(tmp_path / "audit.jsonl")
        AuditTrail.reset_instance()
        a = AuditTrail.get_instance(log_path=path)
        b = AuditTrail.get_instance(log_path=path)
        assert a is b
        AuditTrail.reset_instance()

    def test_reset_instance(self, tmp_path):
        path = str(tmp_path / "audit.jsonl")
        AuditTrail.reset_instance()
        a = AuditTrail.get_instance(log_path=path)
        AuditTrail.reset_instance()
        b = AuditTrail.get_instance(log_path=path)
        assert a is not b
        AuditTrail.reset_instance()


# ============================================================
# Signal logging
# ============================================================


class TestLogSignal:
    def test_writes_signal_line(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        sig = FakeSignal()
        audit.log_signal(sig, model_prob=0.69, market_price=62, edge_cents=7)
        audit.close()

        lines = log_path.read_text().strip().split("\n")
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["event_type"] == "SIGNAL"
        assert entry["contract_id"] == "KXNFL-26-AFC-KC"
        assert entry["model_prob"] == 0.69
        assert entry["market_price"] == 62
        assert entry["edge_cents"] == 7
        assert entry["strategy"] == "directional"
        assert entry["domain"] == "nfl"

    def test_timestamp_is_utc_iso(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        audit.log_signal(FakeSignal(), model_prob=0.5, market_price=50, edge_cents=0)
        audit.close()

        entry = json.loads(log_path.read_text().strip())
        ts = entry["timestamp"]
        # Should parse as valid ISO 8601 and contain microseconds
        dt = datetime.fromisoformat(ts)
        assert dt.tzinfo is not None or ts.endswith("+00:00") or "." in ts


# ============================================================
# Risk check logging
# ============================================================


class TestLogRiskCheck:
    def test_approved(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        sig = FakeSignal()
        result = FakeRiskResult(approved=True)
        audit.log_risk_check(sig, result, layer_details={"layer": ""})
        audit.close()

        entry = json.loads(log_path.read_text().strip())
        assert entry["event_type"] == "RISK_CHECK"
        assert entry["approved"] is True

    def test_blocked(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        sig = FakeSignal()
        result = FakeRiskResult(approved=False, reason="max drawdown", layer="KillSwitch")
        audit.log_risk_check(sig, result)
        audit.close()

        entry = json.loads(log_path.read_text().strip())
        assert entry["approved"] is False
        assert entry["reason"] == "max drawdown"
        assert entry["layer"] == "KillSwitch"


# ============================================================
# Order logging
# ============================================================


class TestLogOrderSent:
    def test_order_fields(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        order = FakeOrder()
        sig = FakeSignal()
        audit.log_order_sent(order, sig)
        audit.close()

        entry = json.loads(log_path.read_text().strip())
        assert entry["event_type"] == "ORDER_SENT"
        assert entry["order_id"] == "ord-abc123"
        assert entry["exchange_order_id"] == "exch-xyz"
        assert entry["price_cents"] == 62
        assert entry["quantity"] == 10


class TestLogOrderFill:
    def test_fill_fields(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        order = FakeOrder()
        sig = FakeSignal()
        audit.log_order_fill(order, sig, fill_price=63, fill_qty=10)
        audit.close()

        entry = json.loads(log_path.read_text().strip())
        assert entry["event_type"] == "ORDER_FILL"
        assert entry["fill_price"] == 63
        assert entry["fill_qty"] == 10
        assert entry["slippage_cents"] == 1  # 63 - 62

    def test_zero_slippage(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        order = FakeOrder(price_cents=50)
        sig = FakeSignal()
        audit.log_order_fill(order, sig, fill_price=50, fill_qty=5)
        audit.close()

        entry = json.loads(log_path.read_text().strip())
        assert entry["slippage_cents"] == 0


class TestLogOrderRejected:
    def test_rejection_reason(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        order = FakeOrder()
        sig = FakeSignal()
        audit.log_order_rejected(order, sig, reason="insufficient balance")
        audit.close()

        entry = json.loads(log_path.read_text().strip())
        assert entry["event_type"] == "ORDER_REJECTED"
        assert entry["reason"] == "insufficient balance"


# ============================================================
# Settlement logging
# ============================================================


class TestLogSettlement:
    def test_win(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        audit.log_settlement("KXNFL-26-AFC-KC", outcome=True, pnl_cents=380, model_prob=0.69)
        audit.close()

        entry = json.loads(log_path.read_text().strip())
        assert entry["event_type"] == "SETTLEMENT"
        assert entry["outcome"] == "WIN"
        assert entry["outcome_yes"] is True
        assert entry["pnl_cents"] == 380

    def test_loss(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        audit.log_settlement("KXNFL-26-NFC-SF", outcome=False, pnl_cents=-620, model_prob=0.42)
        audit.close()

        entry = json.loads(log_path.read_text().strip())
        assert entry["outcome"] == "LOSS"
        assert entry["pnl_cents"] == -620

    def test_none_model_prob(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        audit.log_settlement("KXFOO", outcome=True, pnl_cents=100, model_prob=None)
        audit.close()

        entry = json.loads(log_path.read_text().strip())
        assert entry["model_prob"] is None


# ============================================================
# Kill switch logging
# ============================================================


class TestLogKillSwitch:
    def test_kill_switch_fields(self, tmp_path):
        """log_kill_switch writes TWO records: KILL_SWITCH (forensic detail)
        plus a companion RISK_CHECK with layer="KillSwitch", approved=False
        so the Live-page risk-gates panel surfaces the trip (audit R-P0-1)."""
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        audit.log_kill_switch(
            reason="max drawdown 15%",
            equity_cents=8500,
            trigger_value=0.15,
            threshold=0.10,
            domain="crypto",
        )
        audit.close()

        lines = log_path.read_text().strip().split("\n")
        assert len(lines) == 2

        kill_entry = json.loads(lines[0])
        assert kill_entry["event_type"] == "KILL_SWITCH"
        assert kill_entry["contract_id"] == ""
        assert kill_entry["reason"] == "max drawdown 15%"
        assert kill_entry["equity_cents"] == 8500
        assert kill_entry["trigger_value"] == 0.15
        assert kill_entry["threshold"] == 0.10
        assert kill_entry["domain"] == "crypto"

        risk_entry = json.loads(lines[1])
        assert risk_entry["event_type"] == "RISK_CHECK"
        assert risk_entry["layer"] == "KillSwitch"
        assert risk_entry["approved"] is False
        assert risk_entry["reason"] == "max drawdown 15%"
        assert risk_entry["domain"] == "crypto"

    def test_kill_switch_optional_threshold_domain(self, tmp_path):
        """threshold + domain are optional; companion RISK_CHECK still emits."""
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        audit.log_kill_switch(reason="test", equity_cents=1000, trigger_value=0.1)
        audit.close()

        lines = log_path.read_text().strip().split("\n")
        assert len(lines) == 2
        kill = json.loads(lines[0])
        assert "threshold" not in kill
        assert "domain" not in kill
        risk = json.loads(lines[1])
        assert risk["layer"] == "KillSwitch"
        assert risk["approved"] is False


# ============================================================
# Market snapshot logging
# ============================================================


class TestLogMarketSnapshot:
    def test_snapshot_fields(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        audit.log_market_snapshot("KXBTC-50K", bid=48, ask=52, mid=50.0, volume=1234)
        audit.close()

        entry = json.loads(log_path.read_text().strip())
        assert entry["event_type"] == "MARKET_SNAPSHOT"
        assert entry["contract_id"] == "KXBTC-50K"
        assert entry["bid"] == 48
        assert entry["ask"] == 52
        assert entry["mid"] == 50.0
        assert entry["spread"] == 4
        assert entry["volume"] == 1234


# ============================================================
# Append-only behavior
# ============================================================


class TestAppendOnly:
    def test_multiple_writes_append(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        audit.log_signal(FakeSignal(), model_prob=0.5, market_price=50, edge_cents=0)
        audit.log_signal(FakeSignal(), model_prob=0.6, market_price=55, edge_cents=5)
        audit.log_settlement("X", outcome=True, pnl_cents=100, model_prob=0.7)
        audit.close()

        lines = log_path.read_text().strip().split("\n")
        assert len(lines) == 3
        assert json.loads(lines[0])["event_type"] == "SIGNAL"
        assert json.loads(lines[1])["event_type"] == "SIGNAL"
        assert json.loads(lines[2])["event_type"] == "SETTLEMENT"

    def test_reopen_appends(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit1 = AuditTrail(log_path=str(log_path))
        audit1.log_signal(FakeSignal(), model_prob=0.5, market_price=50, edge_cents=0)
        audit1.close()

        audit2 = AuditTrail(log_path=str(log_path))
        audit2.log_signal(FakeSignal(), model_prob=0.6, market_price=55, edge_cents=5)
        audit2.close()

        lines = log_path.read_text().strip().split("\n")
        assert len(lines) == 2


# ============================================================
# Thread safety
# ============================================================


class TestThreadSafety:
    def test_concurrent_writes_no_interleaving(self, tmp_path):
        """Multiple threads writing concurrently should not corrupt the log."""
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        n_threads = 8
        n_writes = 50

        def writer(thread_id: int):
            for i in range(n_writes):
                audit.log_signal(
                    FakeSignal(contract_id=f"T{thread_id}-{i}"),
                    model_prob=0.5,
                    market_price=50,
                    edge_cents=0,
                )

        threads = [threading.Thread(target=writer, args=(t,)) for t in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        audit.close()

        lines = log_path.read_text().strip().split("\n")
        assert len(lines) == n_threads * n_writes

        # Every line should be valid JSON
        for line in lines:
            entry = json.loads(line)
            assert entry["event_type"] == "SIGNAL"
            assert "contract_id" in entry


# ============================================================
# Self-contained entries
# ============================================================


class TestSelfContained:
    def test_every_entry_has_required_fields(self, tmp_path):
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))

        sig = FakeSignal()
        order = FakeOrder()
        result = FakeRiskResult()

        audit.log_signal(sig, model_prob=0.5, market_price=50, edge_cents=0)
        audit.log_risk_check(sig, result)
        audit.log_order_sent(order, sig)
        audit.log_order_fill(order, sig, fill_price=50, fill_qty=10)
        audit.log_order_rejected(order, sig, reason="test")
        audit.log_settlement("X", outcome=True, pnl_cents=100, model_prob=0.5)
        audit.log_kill_switch(reason="test", equity_cents=1000, trigger_value=0.1)
        audit.log_market_snapshot("X", bid=48, ask=52, mid=50.0, volume=100)
        audit.close()

        # log_kill_switch writes 2 records (KILL_SWITCH + companion RISK_CHECK),
        # so the 8 method calls produce 9 lines. See TestLogKillSwitch.
        lines = log_path.read_text().strip().split("\n")
        assert len(lines) == 9

        for line in lines:
            entry = json.loads(line)
            # Every entry must have these three fields
            assert "timestamp" in entry
            assert "event_type" in entry
            assert "contract_id" in entry
            # Timestamp must be parseable
            datetime.fromisoformat(entry["timestamp"])


# ============================================================
# Error resilience
# ============================================================


class TestErrorResilience:
    def test_write_after_close_no_crash(self, tmp_path):
        """Writing after close should not raise — just log a warning."""
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        audit.close()
        # Should not raise
        audit.log_signal(FakeSignal(), model_prob=0.5, market_price=50, edge_cents=0)

    def test_handles_non_serializable_gracefully(self, tmp_path):
        """Objects in metadata that aren't JSON-serializable use str fallback."""
        log_path = tmp_path / "audit.jsonl"
        audit = AuditTrail(log_path=str(log_path))
        sig = FakeSignal()
        sig.metadata = {"dt": datetime.now(UTC)}
        audit.log_signal(sig, model_prob=0.5, market_price=50, edge_cents=0)
        audit.close()

        # Should have written 1 valid line (datetime serialized via default=str)
        lines = log_path.read_text().strip().split("\n")
        assert len(lines) == 1
        json.loads(lines[0])  # Must be valid JSON
