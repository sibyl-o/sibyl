"""
Structured JSON trade logging with automatic rotation.

Produces one JSON object per line (JSONL format) for each trading event:
signals, orders, fills, risk breaches, kill switch activations, and
equity snapshots.

Uses Python's RotatingFileHandler for automatic log rotation when files
exceed max_file_size_mb.

Usage:
    from sibyl.monitoring.trade_logger import TradeLogger, TradeLoggerConfig

    logger = TradeLogger()
    logger.log_signal(signal, risk_result)
    logger.log_fill("KXNFL-KC", Side.YES, 62, 10, pnl_cents=80)
"""

from __future__ import annotations

import json
import logging
import logging.handlers
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.risk.kill_switch import KillSwitchEvent
from sibyl.risk.risk_manager import RiskCheckResult
from sibyl.trading.signal import Signal

_logger = logging.getLogger(__name__)


@dataclass
class TradeLoggerConfig:
    """Configuration for trade logging."""

    log_dir: str = "logs/trading"
    max_file_size_mb: int = 50
    rotate_count: int = 10
    #: The writing book's domain, stamped into every record's ``data`` so a reader of a
    #: shared log (logs/trading, the default log_dir many books share) can attribute a row.
    #: None, or a multi-domain "a,b" book, stamps nothing.
    domain: str | None = None


class _JsonFormatter(logging.Formatter):
    """Format log records as JSON objects (one per line)."""

    def format(self, record: logging.LogRecord) -> str:
        data = {
            "timestamp": datetime.now(UTC).isoformat(),
            "event": getattr(record, "event", record.getMessage()),
            "data": getattr(record, "event_data", {}),
        }
        level = record.levelname
        if level != "INFO":
            data["level"] = level
        return json.dumps(data, default=str)


class _MonitoredRotatingHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that counts I/O failures for health monitoring."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.failed_writes: int = 0

    def handleError(self, record: logging.LogRecord) -> None:
        self.failed_writes += 1
        super().handleError(record)


class TradeLogger:
    """Structured JSON logger for all trading events.

    Writes JSONL to a rotating log file. Each method produces a
    structured log entry with event type and relevant data fields.

    Pass log_dir="" to skip filesystem setup (for testing).
    """

    def __init__(self, config: TradeLoggerConfig | None = None):
        self.config = config or TradeLoggerConfig()

        # Create a dedicated logger (not root)
        self._logger = logging.getLogger(f"trade_logger.{id(self)}")
        # id() is reused once an instance is collected, and loggers are never freed:
        # drop whatever a dead TradeLogger left on this one.
        for stale in list(self._logger.handlers):
            self._logger.removeHandler(stale)
            stale.close()
        self._logger.setLevel(logging.DEBUG)
        self._logger.propagate = False
        self._handler: _MonitoredRotatingHandler | None = None

        if self.config.log_dir:
            log_path = Path(self.config.log_dir)
            log_path.mkdir(parents=True, exist_ok=True)

            self._handler = _MonitoredRotatingHandler(
                log_path / "trades.jsonl",
                maxBytes=self.config.max_file_size_mb * 1024 * 1024,
                backupCount=self.config.rotate_count,
            )
            self._handler.setFormatter(_JsonFormatter())
            self._logger.addHandler(self._handler)

    def is_healthy(self) -> bool:
        """Check if the trade logger is operating without I/O errors."""
        if self._handler is None:
            return True  # No file handler = in-memory only (testing)
        return self._handler.failed_writes == 0

    @property
    def failed_writes(self) -> int:
        """Number of I/O failures since startup."""
        if self._handler is None:
            return 0
        return self._handler.failed_writes

    def _log(self, level: int, event: str, data: dict) -> None:
        """Emit a structured log entry.

        Auto-injects trace_id and cycle from structlog contextvars when present,
        so fill/signal events are linked to their originating pipeline trace.
        """
        # Inject trace context from structlog contextvars (additive — no schema change)
        try:
            import structlog.contextvars

            ctx = structlog.contextvars.get_contextvars()
            for key in ("trace_id", "cycle"):
                if key in ctx and key not in data:
                    data[key] = ctx[key]
        except Exception:
            pass  # structlog not configured or unavailable

        book_domain = self.config.domain
        if book_domain and "," not in book_domain and "domain" not in data:
            data["domain"] = book_domain

        record = self._logger.makeRecord(
            name=self._logger.name,
            level=level,
            fn="",
            lno=0,
            msg=event,
            args=(),
            exc_info=None,
        )
        record.event = event  # type: ignore[attr-defined]
        record.event_data = data  # type: ignore[attr-defined]
        self._logger.handle(record)

    # ------------------------------------------------------------------
    # Event methods
    # ------------------------------------------------------------------

    def log_signal(
        self,
        signal: Signal,
        risk_result: RiskCheckResult | None = None,
    ) -> None:
        """Log a strategy signal and optional risk check result."""
        data: dict = {
            "contract_id": signal.contract_id,
            "side": signal.side.value,
            "quantity": signal.quantity,
            "price_cents": signal.price_cents,
            "edge_cents": signal.edge_cents,
            "model_prob": signal.model_prob,
            "confidence": signal.confidence,
            "strategy": signal.strategy,
        }
        if risk_result is not None:
            data["risk_approved"] = risk_result.approved
            data["risk_layer"] = risk_result.layer
            if not risk_result.approved:
                data["risk_reason"] = risk_result.reason
        if signal.metadata:
            data["metadata"] = signal.metadata
        self._log(logging.INFO, "signal", data)

    def log_order(
        self,
        order_id: str,
        contract_id: str,
        side: str,
        price_cents: int,
        quantity: int,
        strategy: str,
    ) -> None:
        """Log an order submission."""
        self._log(
            logging.INFO,
            "order",
            {
                "order_id": order_id,
                "contract_id": contract_id,
                "side": side,
                "price_cents": price_cents,
                "quantity": quantity,
                "strategy": strategy,
            },
        )

    def log_fill(
        self,
        contract_id: str,
        side: str,
        price_cents: int,
        quantity: int,
        pnl_cents: int = 0,
        *,
        # ── Phase 2.2 attribution kwargs (all optional; callers can adopt
        # incrementally without touching call sites that already work) ──
        account: str | None = None,
        domain: str | None = None,
        broker: str = "paper",
        strategy: str | None = None,
        order_id: str | None = None,
        feature_snapshot: dict | None = None,
        model_version_id: str | None = None,
        active_lesson_ids: list[int] | None = None,
        regime_tag: str | None = None,
        decision_path: str | None = None,
        record_to_trades: bool = True,
    ) -> int | None:
        """Log a fill (executed trade).

        Always writes the JSONL line. When ``account`` and ``domain`` are
        provided AND ``record_to_trades`` is True, ALSO inserts a row in
        the ``trades`` table via :class:`TradeRecorder` so Phase 2/3
        attribution + conditioning eval have data to analyze.

        Returns the trade_id if a row was written to the trades table,
        else None. Failures in the trades-table write never break the
        JSONL path or raise — observability over correctness here.
        """
        data: dict = {
            "contract_id": contract_id,
            "side": side,
            "price_cents": price_cents,
            "quantity": quantity,
        }
        if pnl_cents:
            data["pnl_cents"] = pnl_cents
        if strategy:
            data["strategy"] = strategy
        if order_id:
            data["order_id"] = order_id
        self._log(logging.INFO, "fill", data)

        # ── Trades table side-effect (best-effort) ──────────────────────
        if not record_to_trades or account is None or domain is None:
            return None
        # Side normalization: callers pass lowercase ("yes", "buy") via
        # Side enum value; the trades CHECK constraint expects upper.
        try:
            side_upper = side.upper() if isinstance(side, str) else str(side).upper()
            from sibyl.positions.trade_recorder import TradeRecorder

            return TradeRecorder().record_fill(
                account=account,
                domain=domain,
                broker=broker,
                contract_id=contract_id,
                side=side_upper,
                qty=quantity,
                price_cents=price_cents,
                order_id=order_id,
                strategy=strategy,
                feature_snapshot=feature_snapshot,
                model_version_id=model_version_id,
                active_lesson_ids=active_lesson_ids,
                regime_tag=regime_tag,
                decision_path=decision_path,
            )
        except Exception as exc:  # noqa: BLE001
            # Best-effort: never let a DB failure abort the JSONL emit.
            self._logger.warning("trades table insert failed: %s", exc)
            return None

    def log_execution(
        self,
        order_id: str,
        contract_id: str,
        side: str,
        fill_price_cents: int,
        fill_quantity: int,
        benchmark_price_cents: int,
        slippage_cents: int,
        execution_time_ms: float,
    ) -> None:
        """Log execution quality metrics (slippage, latency)."""
        self._log(
            logging.INFO,
            "execution",
            {
                "order_id": order_id,
                "contract_id": contract_id,
                "side": side,
                "fill_price_cents": fill_price_cents,
                "fill_quantity": fill_quantity,
                "benchmark_price_cents": benchmark_price_cents,
                "slippage_cents": slippage_cents,
                "execution_time_ms": execution_time_ms,
            },
        )

    def log_risk_breach(self, result: RiskCheckResult) -> None:
        """Log a risk layer blocking a signal."""
        self._log(
            logging.WARNING,
            "risk_breach",
            {
                "layer": result.layer,
                "reason": result.reason,
                "contract_id": result.signal.contract_id,
                "side": result.signal.side.value,
                "quantity": result.signal.quantity,
                "original_quantity": result.original_quantity,
            },
        )

    def log_kill_switch(self, event: KillSwitchEvent) -> None:
        """Log a kill switch activation at CRITICAL level."""
        self._log(
            logging.CRITICAL,
            "kill_switch",
            {
                "reason": event.reason,
                "trigger_value": event.trigger_value,
                "threshold": event.threshold,
                "equity_at_trigger_cents": event.equity_at_trigger_cents,
                "peak_equity_cents": event.peak_equity_cents,
                "positions_open": event.positions_open,
                "orders_open": event.orders_open,
            },
        )

    def log_settlement(
        self,
        contract_id: str,
        outcome_yes: bool,
        realized_pnl_cents: int,
        predicted_prob: float | None = None,
        side: str = "",
        entry_price_cents: int = 0,
        settlement_price_cents: int = 0,
        metadata: dict | None = None,
    ) -> None:
        """Log a contract settlement with paired prediction data."""
        data: dict = {
            "contract_id": contract_id,
            "outcome_yes": outcome_yes,
            "realized_pnl_cents": realized_pnl_cents,
            "settlement_price_cents": settlement_price_cents,
        }
        if predicted_prob is not None:
            data["predicted_prob"] = predicted_prob
        if side:
            data["side"] = side
        if entry_price_cents:
            data["entry_price_cents"] = entry_price_cents
        if metadata:
            data["metadata"] = metadata
        self._log(logging.INFO, "settlement", data)

    def log_benchmark(
        self,
        contract_id: str,
        side: str,
        mid_price_cents: int,
        best_bid_cents: int,
        best_ask_cents: int,
        spread_cents: int,
        signal_time: float | None = None,
    ) -> None:
        """Log a benchmark snapshot at signal time (for implementation shortfall)."""
        data: dict = {
            "contract_id": contract_id,
            "side": side,
            "mid_price_cents": mid_price_cents,
            "best_bid_cents": best_bid_cents,
            "best_ask_cents": best_ask_cents,
            "spread_cents": spread_cents,
        }
        if signal_time is not None:
            data["signal_time"] = signal_time
        self._log(logging.INFO, "benchmark", data)

    def log_equity_snapshot(
        self,
        equity_cents: int,
        realized_pnl_cents: int,
        unrealized_pnl_cents: int,
        trade_count: int,
    ) -> None:
        """Log a periodic equity snapshot."""
        self._log(
            logging.INFO,
            "equity_snapshot",
            {
                "equity_cents": equity_cents,
                "realized_pnl_cents": realized_pnl_cents,
                "unrealized_pnl_cents": unrealized_pnl_cents,
                "trade_count": trade_count,
            },
        )
