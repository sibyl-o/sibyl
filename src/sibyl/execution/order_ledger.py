"""Persistent order ledger for idempotency and crash recovery.

Append-only JSON file that records every order request + response.
Prevents duplicate execution on crash/restart by checking request_id
before submitting to the exchange.

File format: one JSON object per line (JSONL).
    {"request_id": "...", "status": "...", "order_id": "...", ...}

Usage:
    ledger = OrderLedger("data/options_order_ledger.json")
    if ledger.has_request("req-001"):
        return ledger.get_response("req-001")
    # ... execute order ...
    ledger.record("req-001", response)
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


class OrderLedger:
    """Persistent JSON order ledger for idempotency + crash recovery.

    Concurrency safety (added 2026-04-19):
      * In-process — `threading.Lock` serializes record() and update_status().
      * Cross-process — `fcntl.flock(LOCK_EX)` on the file handle for the
        write+fsync window. Two systemd timers firing in parallel (e.g.
        sibyl-festina-execute overlap) will serialize on the lock instead of
        interleaving partial JSON lines, which would corrupt the JSONL
        format and break idempotency lookups (and could enable duplicate
        order placement).
    """

    def __init__(self, path: str = "data/options_order_ledger.json") -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._cache: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._fd: int | None = None  # Lazily opened on first record()
        self._load()

    def close(self) -> None:
        """Release the long-lived append fd. Idempotent."""
        import os as _os

        with self._lock:
            if self._fd is not None and self._fd >= 0:
                try:
                    _os.close(self._fd)
                finally:
                    self._fd = None

    def __del__(self) -> None:
        # Best-effort cleanup; may be called during interpreter shutdown
        # so guard against _lock being unavailable.
        try:
            self.close()
        except Exception:  # noqa: BLE001 — swallow during shutdown
            pass

    def _load(self) -> None:
        """Load existing ledger entries into memory cache."""
        if not self._path.exists():
            return
        try:
            with open(self._path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        rid = entry.get("request_id", "")
                        if rid:
                            self._cache[rid] = entry
                    except json.JSONDecodeError:
                        logger.warning("Corrupt ledger line: %s", line[:100])
            logger.info("Loaded %d ledger entries from %s", len(self._cache), self._path)
        except Exception:
            logger.warning("Failed to load order ledger", exc_info=True)

    def has_request(self, request_id: str) -> bool:
        """Check if a request_id has already been processed."""
        return request_id in self._cache

    def get_response(self, request_id: str) -> dict | None:
        """Get the cached response for a previously processed request."""
        return self._cache.get(request_id)

    def all_records(self) -> list[dict]:
        """All recorded order entries (a snapshot copy).

        Used by the festina sleeve-NAV reconciler as the membership filter —
        which broker order_ids are festina's own (vs the commingled account).
        """
        with self._lock:
            return list(self._cache.values())

    def record(self, request_id: str, response_dict: dict) -> None:
        """Append an order result to the ledger (in-proc + cross-proc locked).

        POSIX append on a single small write is atomic only for sub-PIPE_BUF
        payloads (~4KB). Real-world responses can be longer (large stack
        traces, full Public.com order JSON), and two processes appending
        concurrently can interleave bytes mid-line — corrupting the JSONL.
        We serialize via threading.Lock (in-process) plus fcntl.flock for
        cross-process safety.

        Keeps a long-lived O_APPEND fd across calls so we avoid the
        ~2-10ms open+close syscall churn per record — for a 50-order
        Festina run that's up to 500ms saved. fsync stays (durability
        matters for idempotency) but we only pay for one open() per
        process lifetime.
        """
        import fcntl
        import os as _os

        entry = {
            "request_id": request_id,
            "recorded_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            **response_dict,
        }
        line = json.dumps(entry, separators=(",", ":")) + "\n"
        with self._lock:
            self._cache[request_id] = entry
            try:
                # Lazy-open the long-lived append fd on first write.
                # O_APPEND guarantees kernel seek-to-end before each
                # write() even when multiple processes share the file.
                if self._fd is None or self._fd < 0:
                    self._fd = _os.open(
                        str(self._path),
                        _os.O_WRONLY | _os.O_CREAT | _os.O_APPEND,
                        0o644,
                    )
                fd = self._fd
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    _os.write(fd, line.encode("utf-8"))
                    _os.fsync(fd)
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except Exception:
                logger.error("Failed to write ledger entry for %s", request_id, exc_info=True)
                # Reset fd on error so next call reopens cleanly — avoids
                # getting stuck on a stale fd after e.g. disk-full recovery.
                if self._fd is not None and self._fd >= 0:
                    try:
                        _os.close(self._fd)
                    except OSError:
                        pass
                    self._fd = None

    def get_pending(self) -> list[dict]:
        """Get all entries with status='pending' (need reconciliation on startup)."""
        return [entry for entry in self._cache.values() if entry.get("status") == "pending"]

    def update_status(self, request_id: str, new_status: str, **extra) -> None:
        """Update the status of an existing entry (e.g., pending → filled)."""
        if request_id not in self._cache:
            return

        self._cache[request_id]["status"] = new_status
        self._cache[request_id]["updated_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        for k, v in extra.items():
            self._cache[request_id][k] = v

        # Append update line
        self.record(request_id, self._cache[request_id])

    @property
    def total_entries(self) -> int:
        return len(self._cache)

    @property
    def pending_count(self) -> int:
        return len(self.get_pending())
