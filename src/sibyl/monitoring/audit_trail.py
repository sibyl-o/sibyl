"""Append-only structured audit log for every material trading event.

Every signal, risk check, order, fill, and settlement is logged as
a single JSONL line with microsecond timestamps.  The log file is
append-only -- no reads, no modifications, no deletions.

Designed for compliance (SEC Rule 17a-4 style) and forensic analysis.

Usage:
    from sibyl.monitoring.audit_trail import AuditTrail

    audit = AuditTrail()
    audit.log_signal(signal, model_prob=0.72, market_price=65, edge_cents=7)
    audit.log_risk_check(signal, result, layer_details={"layer": "CVaRGate"})
"""

from __future__ import annotations

import logging
import os
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

try:
    import orjson

    def _dumps(obj: dict) -> bytes:
        return cast(bytes, orjson.dumps(obj, default=str))

except ImportError:
    import json as _json

    def _dumps(obj: dict) -> bytes:  # type: ignore[misc]
        return _json.dumps(obj, default=str, separators=(",", ":")).encode("utf-8")


_logger = logging.getLogger(__name__)

# Singleton instance
_instance: AuditTrail | None = None
_instance_lock = threading.Lock()


class AuditTrail:
    """Append-only structured audit log for every material trading event.

    Every signal, risk check, order, fill, and settlement is logged as
    a single JSONL line with microsecond timestamps.  The log file is
    append-only -- no reads, no modifications, no deletions.

    Designed for compliance (SEC Rule 17a-4 style) and forensic analysis.

    Thread-safe: all writes go through a lock so concurrent fills and
    signal callbacks never interleave partial lines.
    """

    def __init__(self, log_path: str = "data/audit/trading_audit.jsonl") -> None:
        self._log_path = Path(log_path)
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        # Open in append-only mode; line-buffered for durability.
        self._fd = open(  # noqa: SIM115
            self._log_path, "ab"
        )
        # The ``--config`` of the trader that owns this process (K1+K2 fold-2): every
        # book writes the one audit file, and a strategy CLASS ("directional") is
        # shared by several books, so each row names its book's config.
        self._book_config: str | None = None
        _logger.info("AuditTrail initialized: %s", self._log_path)

    # ------------------------------------------------------------------
    # Singleton access
    # ------------------------------------------------------------------

    @classmethod
    def get_instance(cls, log_path: str = "data/audit/trading_audit.jsonl") -> AuditTrail:
        """Return the singleton AuditTrail, creating it on first call."""
        global _instance
        if _instance is None:
            with _instance_lock:
                if _instance is None:
                    _instance = cls(log_path=log_path)
        return _instance

    @classmethod
    def reset_instance(cls) -> None:
        """Reset the singleton (for testing only)."""
        global _instance
        with _instance_lock:
            if _instance is not None:
                _instance.close()
                _instance = None

    def set_book(self, book_config: str | None) -> None:
        """Stamp every later row with the owning trader's ``--config`` (``book_config``),
        the key the dashboard maps to a book (``books.book_for_config``)."""
        self._book_config = book_config

    # ------------------------------------------------------------------
    # Core writer
    # ------------------------------------------------------------------

    def _write(self, event_type: str, contract_id: str, fields: dict[str, Any]) -> None:
        """Append a single JSONL line atomically.

        Each entry is self-contained: timestamp + event_type + contract_id +
        event-specific fields.  The write is flushed and fsync'd to guarantee
        the line survives a crash.
        """
        entry: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(timespec="microseconds"),
            "event_type": event_type,
            "contract_id": contract_id,
        }
        entry.update(fields)
        if self._book_config is not None:
            entry["book_config"] = self._book_config

        line = _dumps(entry) + b"\n"

        with self._lock:
            try:
                self._fd.write(line)
                self._fd.flush()
                os.fsync(self._fd.fileno())
            except Exception:
                _logger.warning("AuditTrail write failed", exc_info=True)

    # ------------------------------------------------------------------
    # Public logging methods
    # ------------------------------------------------------------------

    def log_signal(
        self,
        signal: Any,
        model_prob: float,
        market_price: int,
        edge_cents: int,
    ) -> None:
        """Log signal generation."""
        self._write(
            "SIGNAL",
            getattr(signal, "contract_id", ""),
            {
                "side": str(getattr(signal, "side", "")),
                "quantity": getattr(signal, "quantity", 0),
                "price_cents": getattr(signal, "price_cents", 0),
                "model_prob": model_prob,
                "market_price": market_price,
                "edge_cents": edge_cents,
                "confidence": getattr(signal, "confidence", 0.0),
                "strategy": getattr(signal, "strategy", ""),
                "domain": getattr(signal, "domain", ""),
                "kelly_fraction": getattr(signal, "kelly_fraction", 0.0),
            },
        )

    def log_risk_check(
        self,
        signal: Any,
        result: Any,
        layer_details: dict[str, Any] | None = None,
    ) -> None:
        """Log risk check result (approved/blocked, which layer, reason)."""
        self._write(
            "RISK_CHECK",
            getattr(signal, "contract_id", ""),
            {
                "approved": getattr(result, "approved", False),
                "reason": getattr(result, "reason", ""),
                "layer": getattr(result, "layer", ""),
                "reduced": getattr(result, "reduced", False),
                "original_quantity": getattr(result, "original_quantity", 0),
                "side": str(getattr(signal, "side", "")),
                "quantity": getattr(signal, "quantity", 0),
                "strategy": getattr(signal, "strategy", ""),
                "layer_details": layer_details or {},
            },
        )

    def log_order_sent(self, order: Any, signal: Any) -> None:
        """Log order submission to exchange."""
        self._write(
            "ORDER_SENT",
            getattr(order, "contract_id", ""),
            {
                "order_id": getattr(order, "order_id", ""),
                "exchange_order_id": getattr(order, "exchange_order_id", ""),
                "side": str(getattr(order, "side", "")),
                "price_cents": getattr(order, "price_cents", 0),
                "quantity": getattr(order, "quantity", 0),
                "order_type": str(getattr(order, "order_type", "")),
                "strategy": getattr(signal, "strategy", ""),
                "model_prob": getattr(signal, "model_prob", 0.0),
                "edge_cents": getattr(signal, "edge_cents", 0),
            },
        )

    def log_order_fill(
        self,
        order: Any,
        signal: Any,
        fill_price: int,
        fill_qty: int,
    ) -> None:
        """Log fill received from exchange."""
        self._write(
            "ORDER_FILL",
            getattr(order, "contract_id", ""),
            {
                "order_id": getattr(order, "order_id", ""),
                "side": str(getattr(order, "side", "")),
                "fill_price": fill_price,
                "fill_qty": fill_qty,
                "original_price_cents": getattr(order, "price_cents", 0),
                "original_quantity": getattr(order, "quantity", 0),
                "strategy": getattr(signal, "strategy", ""),
                "model_prob": getattr(signal, "model_prob", 0.0),
                "slippage_cents": fill_price - getattr(order, "price_cents", fill_price),
            },
        )

    def log_order_rejected(self, order: Any, signal: Any, reason: str) -> None:
        """Log order rejection."""
        self._write(
            "ORDER_REJECTED",
            getattr(order, "contract_id", ""),
            {
                "order_id": getattr(order, "order_id", ""),
                "side": str(getattr(order, "side", "")),
                "price_cents": getattr(order, "price_cents", 0),
                "quantity": getattr(order, "quantity", 0),
                "strategy": getattr(signal, "strategy", ""),
                "reason": reason,
            },
        )

    def log_settlement(
        self,
        contract_id: str,
        outcome: bool,
        pnl_cents: int,
        model_prob: float | None,
    ) -> None:
        """Log contract settlement."""
        self._write(
            "SETTLEMENT",
            contract_id,
            {
                "outcome": "WIN" if outcome else "LOSS",
                "outcome_yes": outcome,
                "pnl_cents": pnl_cents,
                "model_prob": model_prob,
            },
        )

    def log_kill_switch(
        self,
        reason: str,
        equity_cents: int,
        trigger_value: float,
        *,
        threshold: float | None = None,
        domain: str | None = None,
    ) -> None:
        """Log kill switch activation.

        Writes TWO records to the audit JSONL:

        1. The dedicated ``KILL_SWITCH`` event (forensic detail — reason,
           equity, trigger value, threshold, domain).
        2. A companion ``RISK_CHECK`` event with ``layer="KillSwitch"`` and
           ``approved=False`` so the Live-page risk-gates panel surfaces
           the trip. The panel filters audit-trail rows for
           ``event_type=RISK_CHECK`` (see
           ``portal_routes.api_portal_risk_gates``) — without the companion
           record, an automatic trip is invisible on the operator dashboard.
           This is the dashboard half of audit R-P0-1 / postmortem P1 §7
           (the PG ``sibyl_events`` half is in
           ``PgEventBus.publish_kill_switch``).
        """
        common = {
            "reason": reason,
            "equity_cents": equity_cents,
            "trigger_value": trigger_value,
        }
        if threshold is not None:
            common["threshold"] = threshold
        if domain is not None:
            common["domain"] = domain
        self._write("KILL_SWITCH", "", common)
        self._write(
            "RISK_CHECK",
            "",
            {
                "layer": "KillSwitch",
                "approved": False,
                "reason": reason,
                "trigger_value": trigger_value,
                "threshold": threshold,
                "domain": domain,
            },
        )

    def log_operator_override(
        self,
        override_type: str,
        reason: str,
        *,
        run_id: int | str | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Log an operator-initiated policy override.

        Use for any code path where a human explicitly bypasses a safety
        gate that would otherwise block execution — the audit trail must
        record who/when/why so the override is reconstructable after an
        incident.

        Canonical override_type values:
          - "festina_skip_gate"   — `sibyl festina execute --skip-gate`
          - "risk_layer_disable"  — config-disabled risk layer + SIBYL_RISK_OVERRIDE
          - "kill_switch_manual"  — operator manually cleared a kill switch
          - "predmkt_live_allow"  — SIBYL_ALLOW_PREDMKT_LIVE=1 set
        """
        self._write(
            "OPERATOR_OVERRIDE",
            str(run_id) if run_id is not None else "",
            {
                "override_type": override_type,
                "reason": reason,
                "context": context or {},
            },
        )

    def log_market_snapshot(
        self,
        contract_id: str,
        bid: int,
        ask: int,
        mid: float,
        volume: int,
    ) -> None:
        """Log L1 market data at decision time (best execution proof)."""
        self._write(
            "MARKET_SNAPSHOT",
            contract_id,
            {
                "bid": bid,
                "ask": ask,
                "mid": mid,
                "spread": ask - bid,
                "volume": volume,
            },
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Flush and close the underlying file descriptor."""
        with self._lock:
            try:
                self._fd.flush()
                os.fsync(self._fd.fileno())
                self._fd.close()
            except Exception:
                _logger.warning("AuditTrail close failed", exc_info=True)
