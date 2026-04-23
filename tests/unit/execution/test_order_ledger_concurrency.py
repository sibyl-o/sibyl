"""Multi-process concurrency test for OrderLedger.

Fork N processes, each writing M records to the same ledger file, then
reload a fresh OrderLedger from disk and assert:
 1. Total line count equals N*M (no writes lost to interleaving).
 2. Every line is parseable JSON (no mid-line byte corruption).
 3. All request_ids are recoverable via has_request().

This guards the fcntl-locked record() path at
`src/sibyl/execution/order_ledger.py:78-117`.  Two systemd timers firing
in overlap (e.g. festina-execute and alpaca-fill-reconciler) would
otherwise silently interleave bytes and corrupt JSONL.

Uses multiprocessing 'spawn' start method so test runners that fork
their worker pool don't cascade our test workers into their own state.
"""

from __future__ import annotations

import json
import multiprocessing as mp
from pathlib import Path

import pytest

from sibyl.execution.order_ledger import OrderLedger


def _writer_worker(ledger_path: str, proc_id: int, n_records: int) -> None:
    # Each subprocess creates its own OrderLedger instance pointed at
    # the same file — mirrors what happens when two systemd services
    # both write to the same ledger.
    ledger = OrderLedger(ledger_path)
    for i in range(n_records):
        rid = f"proc{proc_id}-req{i:04d}"
        payload = {
            "status": "filled",
            "order_id": f"ord-{proc_id}-{i}",
            # Large filler: forces a record well above PIPE_BUF (4KB) so
            # naive O_APPEND-without-flock would mid-line split between
            # procs.  The fcntl lock must serialize each write+fsync.
            "filler": "x" * 5000,
        }
        ledger.record(rid, payload)


class TestOrderLedgerCrossProcess:
    def test_no_corruption_under_parallel_writes(self, tmp_path: Path):
        ledger_path = str(tmp_path / "concurrent_ledger.jsonl")
        n_procs = 4
        n_records_per_proc = 25  # 100 total records

        ctx = mp.get_context("spawn")
        procs = [
            ctx.Process(
                target=_writer_worker,
                args=(ledger_path, pid, n_records_per_proc),
                daemon=False,
            )
            for pid in range(n_procs)
        ]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=60)
            assert p.exitcode == 0, f"worker exited with {p.exitcode}"

        lines = Path(ledger_path).read_text().splitlines()
        assert len(lines) == n_procs * n_records_per_proc, (
            f"expected {n_procs * n_records_per_proc} lines, got {len(lines)} — "
            "interleaving corrupted the ledger"
        )

        # Every line must be valid JSON with the expected fields.
        seen_rids: set[str] = set()
        for line in lines:
            entry = json.loads(line)  # raises JSONDecodeError on corruption
            assert "request_id" in entry
            assert "filler" in entry and len(entry["filler"]) == 5000
            seen_rids.add(entry["request_id"])

        # All request_ids must be recoverable by a fresh reader.
        fresh = OrderLedger(ledger_path)
        for pid in range(n_procs):
            for i in range(n_records_per_proc):
                rid = f"proc{pid}-req{i:04d}"
                assert fresh.has_request(rid), f"missing {rid} after reload"
                assert rid in seen_rids
