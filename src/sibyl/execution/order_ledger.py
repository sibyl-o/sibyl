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
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


class OrderLedger:
    """Persistent JSON order ledger for idempotency + crash recovery."""

    def __init__(self, path: str = "data/options_order_ledger.json") -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._cache: dict[str, dict] = {}
        self._load()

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

    def record(self, request_id: str, response_dict: dict) -> None:
        """Append an order result to the ledger (atomic append)."""
        entry = {
            "request_id": request_id,
            "recorded_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            **response_dict,
        }
        self._cache[request_id] = entry

        # Atomic append: write to file
        try:
            with open(self._path, "a") as f:
                f.write(json.dumps(entry, separators=(",", ":")) + "\n")
                f.flush()
        except Exception:
            logger.error("Failed to write ledger entry for %s", request_id, exc_info=True)

    def get_pending(self) -> list[dict]:
        """Get all entries with status='pending' (need reconciliation on startup)."""
        return [
            entry for entry in self._cache.values()
            if entry.get("status") == "pending"
        ]

    def update_status(self, request_id: str, new_status: str, **extra) -> None:
        """Update the status of an existing entry (e.g., pending → filled)."""
        if request_id not in self._cache:
            return

        self._cache[request_id]["status"] = new_status
        self._cache[request_id]["updated_at"] = datetime.now(UTC).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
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
