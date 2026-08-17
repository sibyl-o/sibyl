"""Daily reconciliation: compare internal state vs exchange ground truth.

Standalone module that reads the PnL checkpoint from disk and compares
against the exchange's reported positions and balance. Writes a
reconciliation report to ``data/reconciliation/YYYY-MM-DD.json``.

Does NOT require a running LiveTrader — designed for cron or CLI usage.

Usage:
    reconciler = DailyReconciler(client)
    report = await reconciler.run()
    if not report.clean:
        # Alert on discrepancies
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sibyl.markets.base import Side

logger = logging.getLogger(__name__)

# Balance reconciliation tolerance. The internal checkpoint is a point-in-time
# snapshot (written at the last paper-trader cycle) while the exchange balance
# is fetched live, so a marked-to-market equity book always drifts by the
# market move since the snapshot. A flat $1 absolute tolerance was unusable for
# a ~$100k book (intraday drift alone is ~$100+) and tripped a daily false
# reconciliation_escalation halt. Use a relative tolerance (fraction of the
# exchange balance) with an absolute floor for tiny/zero books.
BALANCE_TOLERANCE_FRACTION = 0.01  # 1% of exchange balance
BALANCE_TOLERANCE_FLOOR_CENTS = 100  # $1 floor (preserves old behavior near 0)


@dataclass
class ReconciliationReport:
    """Result of a daily reconciliation check."""

    date: str
    clean: bool = True  # True if no discrepancies
    # ``balance_clean`` isolates the BALANCE leg: True iff |balance_diff| is
    # within tolerance, REGARDLESS of position mismatches. Lets the escalation
    # guard distinguish "equity reconciles but positions diverge" (a
    # position-attribution/snapshot artifact — or a real liquidation, which
    # ALSO preserves equity — so: surface, don't auto-halt) from a genuine
    # equity divergence (auto-halt). ``clean`` remains the AND of both legs.
    balance_clean: bool = True
    internal_positions: dict[str, int] = field(default_factory=dict)
    exchange_positions: dict[str, int] = field(default_factory=dict)
    position_mismatches: list[dict] = field(default_factory=list)
    internal_equity_cents: int = 0
    exchange_balance_cents: int = 0
    balance_diff_cents: int = 0
    exchange_reachable: bool = True
    errors: list[str] = field(default_factory=list)
    timestamp: str = ""

    def __post_init__(self) -> None:
        if not self.timestamp:
            self.timestamp = datetime.now(UTC).isoformat()


class DailyReconciler:
    """Compare internal trading state against exchange records.

    Parameters
    ----------
    client:
        Any ``MarketClient`` instance for querying the exchange.
    checkpoint_path:
        Path to the PnL tracker checkpoint JSON.
    output_dir:
        Directory for writing reconciliation reports.
    alert_path:
        Path for appending alerts on discrepancies.
    """

    def __init__(
        self,
        client: object,
        checkpoint_path: str = "data/checkpoints/pnl_state.json",
        output_dir: str = "data/reconciliation",
        alert_path: str = "data/alerts.jsonl",
    ) -> None:
        self._client = client
        self._checkpoint_path = Path(checkpoint_path)
        self._output_dir = Path(output_dir)
        self._alert_path = Path(alert_path)

    async def run(self) -> ReconciliationReport:
        """Execute reconciliation and return report."""
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        report = ReconciliationReport(date=today)

        # 1. Read internal state from checkpoint
        internal = self._read_checkpoint()
        report.internal_positions = internal.get("positions", {})
        report.internal_equity_cents = internal.get("equity_cents", 0)

        # 2. Query exchange state
        try:
            exchange_positions = await self._client.get_positions()  # type: ignore[attr-defined]
            # SIGNED, to match the internal side. Audit finding R1's second
            # call site: `get_positions()` returns MAGNITUDE + side (public/
            # schemas.py: "Whole-share short positions ... are returned with
            # Side.SELL"), while internal state is signed by convention
            # (options_sleeve.py:184 "symbol -> signed qty",
            # option_intent_ports.py:62). Taking `.quantity` alone compared a
            # signed internal -50 against an unsigned exchange +50 and reported
            # a 100-unit mismatch that did not exist — or, on a genuinely
            # drifted short, masked one.
            report.exchange_positions = {
                p.contract_id: (-p.quantity if p.side is Side.SELL else p.quantity)
                for p in exchange_positions
            }
            report.exchange_balance_cents = await self._client.get_balance_cents()  # type: ignore[attr-defined]
            report.exchange_reachable = True
        except Exception as exc:
            report.exchange_reachable = False
            report.errors.append(f"Exchange query failed: {exc}")
            report.clean = False
            self._write_report(report)
            return report

        # 3. Compare positions
        all_contracts = set(report.internal_positions) | set(report.exchange_positions)
        for cid in sorted(all_contracts):
            internal_qty = report.internal_positions.get(cid, 0)
            exchange_qty = report.exchange_positions.get(cid, 0)
            if internal_qty != exchange_qty:
                report.position_mismatches.append(
                    {
                        "contract_id": cid,
                        "internal_qty": internal_qty,
                        "exchange_qty": exchange_qty,
                        "diff": exchange_qty - internal_qty,
                    }
                )

        # 4. Compare balance
        report.balance_diff_cents = report.exchange_balance_cents - report.internal_equity_cents

        # 5. Determine clean status. Balance tolerance is relative to the
        # exchange balance (with a $1 floor) — see BALANCE_TOLERANCE_FRACTION.
        balance_tolerance_cents = max(
            BALANCE_TOLERANCE_FLOOR_CENTS,
            int(BALANCE_TOLERANCE_FRACTION * abs(report.exchange_balance_cents)),
        )
        report.balance_clean = abs(report.balance_diff_cents) <= balance_tolerance_cents
        report.clean = len(report.position_mismatches) == 0 and report.balance_clean

        # 6. Write report + alert
        self._write_report(report)

        if not report.clean:
            self._write_alert(report)
            logger.warning(
                "Reconciliation MISMATCH: %d position diffs, balance diff=%d¢",
                len(report.position_mismatches),
                report.balance_diff_cents,
            )
        else:
            logger.info("Reconciliation CLEAN: %s", today)

        return report

    def _read_checkpoint(self) -> dict:
        """Read internal state from PnL tracker checkpoint."""
        if not self._checkpoint_path.exists():
            logger.warning(
                "No checkpoint at %s — internal state unknown",
                self._checkpoint_path,
            )
            return {}

        try:
            data = json.loads(self._checkpoint_path.read_text())
            # Extract positions from checkpoint format. Tolerant of two
            # writers: PnLTracker.save_checkpoint emits `quantity` (int);
            # the equities paper trader historically emitted `qty` (string,
            # e.g. "15"). Reading only `quantity` against a `qty`-string
            # book yielded an empty internal map → false reconciliation
            # escalation → equities_alpaca halt (2026-05-28). Read either
            # key + coerce via float→int so both schemas + any legacy
            # on-disk state reconcile correctly.
            positions: dict[str, int] = {}
            for cid, pos_data in data.get("positions", {}).items():
                raw_qty = pos_data.get("quantity", pos_data.get("qty", 0))
                try:
                    qty = int(float(raw_qty))
                except (TypeError, ValueError):
                    qty = 0
                # `!= 0`, not `> 0`. Audit finding R1, third instance and the
                # other half of this file's short-blindness: `> 0` DROPPED every
                # short from the internal side, so a correctly-tracked short was
                # invisible here while the exchange reported it — a phantom
                # drift on a book that matched. Zero is still excluded, which is
                # the evident intent: a closed position is not a position.
                if qty != 0:
                    positions[cid] = qty

            # Internal total equity for the balance comparison. Resolve in
            # priority order against what the exchange's get_balance_cents()
            # reports (total account equity = cash + market value of holdings):
            #   1. Top-level `equity_cents` — the authoritative snapshot the
            #      equities paper trader persists (Alpaca portfolio_value).
            #   2. cash + Σ position market_value_cents — reconstruct equity
            #      when only per-position market values are present.
            #   3. cash alone — last resort; better than the previous
            #      `cash + realized_pnl_cents`, which DOUBLE-COUNTED realized
            #      P&L (cash already reflects it) and produced a ~$85k phantom
            #      balance diff → daily false halt (2026-05-28).
            cash_cents = data.get("cash_cents", 0)
            if "equity_cents" in data:
                equity = data["equity_cents"]
            else:
                mv_total = 0
                have_mv = False
                for pos_data in data.get("positions", {}).values():
                    if isinstance(pos_data, dict) and "market_value_cents" in pos_data:
                        try:
                            mv_total += int(float(pos_data["market_value_cents"]))
                            have_mv = True
                        except (TypeError, ValueError):
                            continue
                equity = cash_cents + mv_total if have_mv else cash_cents
            return {"positions": positions, "equity_cents": equity}
        except (json.JSONDecodeError, KeyError) as exc:
            logger.warning("Checkpoint parse error: %s", exc)
            return {}

    def _write_report(self, report: ReconciliationReport) -> None:
        """Write report to JSON file (atomic)."""
        self._output_dir.mkdir(parents=True, exist_ok=True)
        path = self._output_dir / f"{report.date}.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(asdict(report), indent=2))
        os.replace(str(tmp), str(path))
        logger.info("Reconciliation report written to %s", path)

    def _write_alert(self, report: ReconciliationReport) -> None:
        """Append alert for discrepancies."""
        entry = {
            "timestamp": report.timestamp,
            "level": "WARNING",
            "type": "reconciliation_mismatch",
            "message": (
                f"Reconciliation mismatch: {len(report.position_mismatches)} "
                f"position diffs, balance diff={report.balance_diff_cents}¢"
            ),
            "details": {
                "position_mismatches": report.position_mismatches,
                "balance_diff_cents": report.balance_diff_cents,
            },
        }
        try:
            self._alert_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._alert_path, "a") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError:
            logger.debug("Alert write failed", exc_info=True)
