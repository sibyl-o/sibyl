"""Trade ledger for CSP opens — durable provenance, decoupled from the
forecast-measurement flywheel.

A cash-secured-put seller is a RULE-BASED strategy, not a forecast model;
wiring its fills into the Brier/IC scoreboard (alpha_event_ledger →
model_performance_series) would be a category error (ADR-021 framing, 2nd
expert panel). So we record CSP opens to their own append-only JSONL ledger:
enough to later run a SEPARATE realized-expectancy parameter optimizer
(IV-rank / delta / DTE / conviction-floor) without polluting the forecast
provenance store.

Each line records the Festina ``run_id`` (provenance), the contract, the
premium, the signed greeks at open, and whether it was a dry-run.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

from sibyl.execution.csp_executor.core import OrderIntent
from sibyl.execution.csp_executor.expectancy import CSPTrade
from sibyl.execution.csp_executor.ports import OrderResult

logger = logging.getLogger(__name__)

DEFAULT_LEDGER_PATH = Path("data/csp_trades.jsonl")


class JsonlTradeLedger:
    """Append-only JSONL ledger of CSP opens. Fail-soft: a ledger write must
    never abort an order that already went to the broker."""

    def __init__(self, path: str | Path = DEFAULT_LEDGER_PATH) -> None:
        self._path = Path(path)

    def record_open(
        self,
        *,
        run_id: int,
        intent: OrderIntent,
        dry_run: bool,
        result: OrderResult | None,
    ) -> None:
        row = {
            "event": "csp_open",
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "festina_run_id": run_id,
            "ticker": intent.ticker,
            "occ_symbol": intent.occ_symbol,
            "strike_cents": intent.strike_cents,
            "expiry": intent.expiry.isoformat(),
            "quantity": intent.quantity,
            "limit_price_cents": intent.limit_price_cents,
            "est_premium_cents": intent.est_premium_cents,
            "greeks": {
                "delta": intent.greeks.delta,
                "gamma": intent.greeks.gamma,
                "vega": intent.greeks.vega,
                "theta": intent.greeks.theta,
            },
            "dry_run": dry_run,
            "accepted": None if result is None else result.accepted,
            "broker_order_id": "" if result is None else result.broker_order_id,
        }
        self._append(row)

    def record_close(self, trade: CSPTrade) -> None:
        """Append a settlement row — the realized outcome of a previously-opened
        CSP. ``read_closed_trades`` reads these back into ``CSPTrade`` for the
        per-trade expectancy scorer. Self-contained (carries premium + P&L) so the
        reader needs no open/close pairing."""
        self._append(
            {
                "event": "csp_close",
                "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "festina_run_id": trade.festina_run_id,
                "ticker": trade.ticker,
                "strike_cents": trade.strike_cents,
                "quantity": trade.quantity,
                "premium_cents": trade.premium_cents,
                "outcome": trade.outcome,
                "realized_pnl_cents": trade.realized_pnl_cents,
                "opened_at": trade.opened_at,
                "settled_at": trade.settled_at,
                "iv_rank": trade.iv_rank,
                "dte": trade.dte,
            }
        )

    def _append(self, row: dict) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(row) + "\n")
        except OSError:
            logger.warning("csp ledger write failed (non-fatal)", exc_info=True)


def read_closed_trades(path: str | Path = DEFAULT_LEDGER_PATH) -> list[CSPTrade]:
    """Read settled (``csp_close``) rows from the ledger into ``CSPTrade`` records.

    Skips open-only rows. Fail-soft: a malformed line is dropped, not raised —
    the scorer should degrade to fewer trades, never crash a scheduled run.
    """
    p = Path(path)
    if not p.exists():
        return []
    trades: list[CSPTrade] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if row.get("event") != "csp_close":
            continue
        try:
            trades.append(
                CSPTrade(
                    ticker=row["ticker"],
                    festina_run_id=int(row["festina_run_id"]),
                    strike_cents=int(row["strike_cents"]),
                    quantity=int(row["quantity"]),
                    premium_cents=int(row["premium_cents"]),
                    outcome=row["outcome"],
                    realized_pnl_cents=int(row["realized_pnl_cents"]),
                    opened_at=row.get("opened_at", ""),
                    settled_at=row.get("settled_at", ""),
                    iv_rank=row.get("iv_rank"),
                    dte=row.get("dte"),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return trades
