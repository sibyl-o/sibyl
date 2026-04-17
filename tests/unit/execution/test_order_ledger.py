"""Tests for OrderLedger - idempotency and crash recovery for live orders.

The OrderLedger is a safety-critical component: it prevents duplicate
order execution on crash/restart by tracking every order request + response
in an append-only JSONL file.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.execution.order_ledger import OrderLedger


@pytest.fixture
def tmp_ledger_path(tmp_path: Path) -> str:
    """Fresh ledger path for each test."""
    return str(tmp_path / "test_ledger.json")


@pytest.fixture
def ledger(tmp_ledger_path: str) -> OrderLedger:
    return OrderLedger(tmp_ledger_path)


class TestInit:
    def test_creates_parent_directory(self, tmp_path: Path) -> None:
        """Ledger creates parent dirs if missing."""
        nested = tmp_path / "deep" / "nested" / "ledger.json"
        OrderLedger(str(nested))
        assert nested.parent.exists()

    def test_empty_ledger_has_no_entries(self, ledger: OrderLedger) -> None:
        assert ledger.total_entries == 0
        assert ledger.pending_count == 0

    def test_loads_existing_entries(self, tmp_path: Path) -> None:
        """Existing JSONL is loaded on init."""
        path = tmp_path / "existing.json"
        path.write_text(
            '{"request_id":"req-1","status":"filled"}\n'
            '{"request_id":"req-2","status":"pending"}\n'
        )
        ledger = OrderLedger(str(path))
        assert ledger.total_entries == 2
        assert ledger.has_request("req-1")
        assert ledger.has_request("req-2")


class TestHasRequest:
    def test_returns_false_for_missing(self, ledger: OrderLedger) -> None:
        assert ledger.has_request("nonexistent") is False

    def test_returns_true_after_record(self, ledger: OrderLedger) -> None:
        ledger.record("req-001", {"status": "filled"})
        assert ledger.has_request("req-001") is True


class TestGetResponse:
    def test_returns_none_for_missing(self, ledger: OrderLedger) -> None:
        assert ledger.get_response("nonexistent") is None

    def test_returns_recorded_response(self, ledger: OrderLedger) -> None:
        ledger.record("req-001", {"status": "filled", "order_id": "abc"})
        resp = ledger.get_response("req-001")
        assert resp is not None
        assert resp["status"] == "filled"
        assert resp["order_id"] == "abc"

    def test_includes_request_id_and_recorded_at(self, ledger: OrderLedger) -> None:
        """Recorded entries include bookkeeping fields."""
        ledger.record("req-001", {"status": "filled"})
        resp = ledger.get_response("req-001")
        assert resp["request_id"] == "req-001"
        assert "recorded_at" in resp


class TestRecord:
    def test_record_appends_to_file(self, tmp_ledger_path: str) -> None:
        """File is written immediately (atomic append)."""
        ledger = OrderLedger(tmp_ledger_path)
        ledger.record("req-001", {"status": "filled"})

        content = Path(tmp_ledger_path).read_text()
        assert "req-001" in content
        assert "filled" in content

    def test_multiple_records_append(self, tmp_ledger_path: str) -> None:
        """Each record is a new line."""
        ledger = OrderLedger(tmp_ledger_path)
        ledger.record("req-001", {"status": "filled"})
        ledger.record("req-002", {"status": "pending"})

        lines = Path(tmp_ledger_path).read_text().strip().split("\n")
        assert len(lines) == 2

    def test_record_survives_restart(self, tmp_ledger_path: str) -> None:
        """Ledger persisted across instances — critical for crash recovery."""
        ledger1 = OrderLedger(tmp_ledger_path)
        ledger1.record("req-001", {"status": "filled", "order_id": "abc"})

        # New instance loads from disk
        ledger2 = OrderLedger(tmp_ledger_path)
        assert ledger2.has_request("req-001")
        assert ledger2.get_response("req-001")["order_id"] == "abc"


class TestCorruption:
    def test_ignores_malformed_lines(self, tmp_path: Path) -> None:
        """Corrupt JSONL lines don't crash the loader."""
        path = tmp_path / "corrupt.json"
        path.write_text(
            '{"request_id":"req-1","status":"filled"}\n'
            "not valid json at all\n"
            '{"request_id":"req-2","status":"pending"}\n'
            '{"malformed":\n'  # incomplete
        )
        ledger = OrderLedger(str(path))
        assert ledger.total_entries == 2  # only valid ones loaded

    def test_skips_entries_without_request_id(self, tmp_path: Path) -> None:
        """Entries missing request_id are silently skipped."""
        path = tmp_path / "partial.json"
        path.write_text(
            '{"request_id":"req-1","status":"filled"}\n'
            '{"status":"orphan"}\n'  # no request_id
        )
        ledger = OrderLedger(str(path))
        assert ledger.total_entries == 1
        assert ledger.has_request("req-1")

    def test_handles_empty_lines(self, tmp_path: Path) -> None:
        """Empty lines don't cause errors."""
        path = tmp_path / "empty_lines.json"
        path.write_text(
            '{"request_id":"req-1","status":"filled"}\n'
            "\n"
            "   \n"
            '{"request_id":"req-2","status":"pending"}\n'
        )
        ledger = OrderLedger(str(path))
        assert ledger.total_entries == 2


class TestGetPending:
    def test_empty_when_no_pending(self, ledger: OrderLedger) -> None:
        ledger.record("req-001", {"status": "filled"})
        ledger.record("req-002", {"status": "cancelled"})
        assert ledger.get_pending() == []

    def test_returns_only_pending(self, ledger: OrderLedger) -> None:
        ledger.record("req-001", {"status": "filled"})
        ledger.record("req-002", {"status": "pending"})
        ledger.record("req-003", {"status": "pending"})

        pending = ledger.get_pending()
        assert len(pending) == 2
        pending_ids = {e["request_id"] for e in pending}
        assert pending_ids == {"req-002", "req-003"}

    def test_pending_count_property(self, ledger: OrderLedger) -> None:
        ledger.record("req-001", {"status": "pending"})
        ledger.record("req-002", {"status": "filled"})
        ledger.record("req-003", {"status": "pending"})
        assert ledger.pending_count == 2


class TestUpdateStatus:
    def test_updates_existing_entry(self, ledger: OrderLedger) -> None:
        ledger.record("req-001", {"status": "pending"})
        ledger.update_status("req-001", "filled", fill_price=150, filled_qty=10)

        resp = ledger.get_response("req-001")
        assert resp["status"] == "filled"
        assert resp["fill_price"] == 150
        assert resp["filled_qty"] == 10
        assert "updated_at" in resp

    def test_noop_for_unknown_request(self, ledger: OrderLedger) -> None:
        """Updating a nonexistent request is silently ignored."""
        ledger.update_status("nonexistent", "filled")
        assert not ledger.has_request("nonexistent")

    def test_status_transition_pending_to_filled(self, ledger: OrderLedger) -> None:
        """Typical flow: pending order becomes filled."""
        ledger.record("req-001", {"status": "pending", "order_id": "abc"})
        assert ledger.pending_count == 1

        ledger.update_status("req-001", "filled")
        assert ledger.pending_count == 0
        assert ledger.get_response("req-001")["status"] == "filled"


class TestIdempotency:
    """Core safety tests: duplicate request_ids must not execute twice."""

    def test_has_request_prevents_duplicate(self, ledger: OrderLedger) -> None:
        """The main safety pattern: check before execute."""
        ledger.record("req-001", {"status": "filled", "order_id": "abc"})

        # Simulate retry: check-then-skip
        if ledger.has_request("req-001"):
            return  # this is the guard that prevents duplicate execution

        pytest.fail("has_request guard should have prevented duplicate")

    def test_crash_recovery_preserves_idempotency(self, tmp_ledger_path: str) -> None:
        """After restart, ledger still prevents double-execution."""
        # Original run
        ledger1 = OrderLedger(tmp_ledger_path)
        ledger1.record("req-001", {"status": "filled", "order_id": "abc"})

        # Simulate crash — new instance from disk
        ledger2 = OrderLedger(tmp_ledger_path)
        assert ledger2.has_request("req-001")
        # Guard works across restart


class TestAtomicity:
    def test_write_is_immediately_flushed(self, tmp_ledger_path: str) -> None:
        """Written entries are on disk immediately (not buffered)."""
        ledger = OrderLedger(tmp_ledger_path)
        ledger.record("req-001", {"status": "filled"})

        # Read raw file without closing ledger
        content = Path(tmp_ledger_path).read_text()
        assert "req-001" in content

    def test_json_on_single_line(self, tmp_ledger_path: str) -> None:
        """JSONL format — each entry exactly one line."""
        ledger = OrderLedger(tmp_ledger_path)
        ledger.record("req-001", {"status": "filled", "nested": {"key": "value"}})

        content = Path(tmp_ledger_path).read_text()
        lines = content.strip().split("\n")
        assert len(lines) == 1
        # Line must be parseable as JSON
        entry = json.loads(lines[0])
        assert entry["request_id"] == "req-001"
