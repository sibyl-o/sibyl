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
from datetime import UTC, date, datetime
from pathlib import Path

from sibyl.execution.csp_executor.core import OrderIntent
from sibyl.execution.csp_executor.expectancy import CSPTrade
from sibyl.execution.csp_executor.ports import OrderResult
from sibyl.execution.csp_executor.settlement import OpenLot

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
            "iv_rank": intent.iv_rank,
            "dte": intent.dte,
            # Config identity (forward-only): the CSPParams config that produced
            # this open. Legacy rows lack these keys → readers default to ""/1.
            "config_id": intent.config_id,
            "params_version": intent.params_version,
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
                "occ_symbol": trade.occ_symbol,
                "strike_cents": trade.strike_cents,
                "quantity": trade.quantity,
                "premium_cents": trade.premium_cents,
                "outcome": trade.outcome,
                "realized_pnl_cents": trade.realized_pnl_cents,
                "opened_at": trade.opened_at,
                "settled_at": trade.settled_at,
                "iv_rank": trade.iv_rank,
                "dte": trade.dte,
                "config_id": trade.config_id,
                "params_version": trade.params_version,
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
                    occ_symbol=row.get("occ_symbol", ""),
                    opened_at=row.get("opened_at", ""),
                    settled_at=row.get("settled_at", ""),
                    iv_rank=row.get("iv_rank"),
                    dte=row.get("dte"),
                    config_id=str(row.get("config_id", "") or ""),
                    params_version=int(row.get("params_version", 1) or 1),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return trades


def read_open_lots(path: str | Path = DEFAULT_LEDGER_PATH) -> list[OpenLot]:
    """Outstanding (unsettled) CSP opens: ``csp_open`` rows whose ``occ_symbol`` has
    no matching ``csp_close``. Drives the executor's settle pass. Includes dry-run
    opens so the full open→settle→score loop can be exercised in simulation before
    going live. Fail-soft: malformed rows are skipped."""
    p = Path(path)
    if not p.exists():
        return []
    opens: dict[str, OpenLot] = {}
    closed_syms: set[str] = set()
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        event = row.get("event")
        if event == "csp_close":
            sym = row.get("occ_symbol")
            if sym:
                closed_syms.add(sym)
        elif event == "csp_open":
            try:
                qty = int(row["quantity"])
                lot = OpenLot(
                    ticker=row["ticker"],
                    festina_run_id=int(row["festina_run_id"]),
                    occ_symbol=row["occ_symbol"],
                    strike_cents=int(row["strike_cents"]),
                    quantity=qty,
                    # est_premium_cents is per-contract (bid*100); total = ×quantity.
                    premium_cents=int(row["est_premium_cents"]) * qty,
                    expiry=date.fromisoformat(row["expiry"]),
                    opened_at=row.get("ts", ""),
                    iv_rank=row.get("iv_rank"),
                    dte=row.get("dte"),
                    config_id=str(row.get("config_id", "") or ""),
                    params_version=int(row.get("params_version", 1) or 1),
                )
            except (KeyError, TypeError, ValueError):
                continue
            opens[lot.occ_symbol] = lot  # last open per contract wins
    return [lot for sym, lot in opens.items() if sym not in closed_syms]
