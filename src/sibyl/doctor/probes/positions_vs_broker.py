"""Does the positions ledger hold what each broker reports? (#2508, plan M1, ADR-031)

THE INCIDENT THIS CATCHES. On 2026-10-09 the ledger held 13 open ``live:public`` rows
and Public reported 12: SKHYV, the pre-conversion ticker of SKHY, had stayed open since
2026-07-11 and added $3,442.80 of phantom REAL capital to the Live card. Broker-paper
held 96 rows against Alpaca's 35, 42 of them options that had already expired. No
reconciler closed a row the broker stopped reporting, and nothing compared the two.

WHAT IT COMPARES, per broker account, from ONE positions fetch each (the reconciler's
own ``fetch_positions``, so both read the same client output):
- the ledger's open rows against the broker's positions, keyed ``(contract_id, side)``:
  ids only in the ledger (a ghost), only at the broker (never written), and quantities
  that differ. These are exact;
- the sum of ledger value (mark x qty over marked open rows) against the sum of broker
  value (the same fetch's price x multiplier x qty). The ledger's marks are as old as the
  last reconcile (a 10-minute timer), so the gap may be up to ``VALUE_TOLERANCE_BPS`` of
  the broker's value, and at least ``VALUE_TOLERANCE_FLOOR_CENTS``.
Values are unsigned, as the ledger and nav store them today; M2 (#2509) signs short
legs, on both sides of this comparison (``_broker_value_cents`` and the ledger sum).

SEVERITY. Any mismatch is CRITICAL on a ``live:`` account (real capital) and WARN on
any other. A broker that cannot be read is an ERROR (the probe raises). An account
whose credentials are not in this environment is a NOTE, named, never silently absent.

READ-ONLY. It fetches positions and reads the ledger; it never calls ``reconcile()``.
The reconcilers are imported inside ``run()``: the doctor is imported at every CLI
start, the trading daemons included.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from typing import Any

from sibyl.doctor.probe import Finding, Severity

VALUE_TOLERANCE_BPS = 200  # 2% of the broker's value
VALUE_TOLERANCE_FLOOR_CENTS = 100

#: (account, fetch): ``fetch()`` is ONE broker read of ``sibyl.markets.base.Position``s.
Source = tuple[str, Callable[[], Sequence[Any]]]

# The env vars each client's ``from_env`` requires (exchanges/{public,alpaca}/auth.py).
_CREDENTIALS = {
    "public": ("PUBLIC_API_SECRET", "PUBLIC_ACCOUNT_ID"),
    "alpaca": ("ALPACA_API_KEY", "ALPACA_API_SECRET"),
}

_NAME = "positions_vs_broker"


def _side(pos: Any) -> str:
    side = pos.side
    return str(side.value if hasattr(side, "value") else side).upper()


def _broker_value_cents(pos: Any) -> int:
    price = pos.current_price_cents
    return 0 if price is None else int(price) * int(pos.multiplier or 1) * int(pos.quantity)


def compare(account: str, ledger_rows: Sequence[Any], broker: Sequence[Any]) -> Finding:
    """One account's verdict: the ledger's open rows against one broker fetch."""
    led = {(r.contract_id, r.side): r for r in ledger_rows}
    brk = {(p.contract_id, _side(p)): p for p in broker}
    only_ledger = sorted(f"{c}/{s}" for c, s in led.keys() - brk.keys())
    only_broker = sorted(f"{c}/{s}" for c, s in brk.keys() - led.keys())
    qty = sorted(
        f"{c}/{s}: ledger {led[c, s].local_qty} broker {int(brk[c, s].quantity)}"
        for c, s in led.keys() & brk.keys()
        if led[c, s].local_qty != int(brk[c, s].quantity)
    )
    ledger_value = sum(r.mark_cents * r.local_qty for r in ledger_rows if r.mark_cents is not None)
    broker_value = sum(_broker_value_cents(p) for p in broker)
    gap = ledger_value - broker_value
    tolerance = max(VALUE_TOLERANCE_FLOOR_CENTS, abs(broker_value) * VALUE_TOLERANCE_BPS // 10_000)
    measured: dict[str, Any] = {
        "ledger_open_rows": len(ledger_rows),
        "broker_positions": len(broker),
        "value_gap_cents": gap,
        "ledger_value_cents": ledger_value,
        "broker_value_cents": broker_value,
        "value_tolerance_cents": tolerance,
        "only_in_ledger": only_ledger,
        "only_at_broker": only_broker,
        "qty_mismatch": qty,
    }
    if (
        len(ledger_rows) == len(broker)
        and not (only_ledger or only_broker or qty)
        and abs(gap) <= tolerance
    ):
        return Finding(
            probe=_NAME,
            severity=Severity.OK,
            headline=f"{account}: {len(broker)} positions, rows and value match the broker",
            measured=measured,
        )
    ids = only_ledger + only_broker + qty
    shown = ", ".join(ids[:5]) + (f" +{len(ids) - 5} more" if len(ids) > 5 else "")
    return Finding(
        probe=_NAME,
        severity=Severity.CRITICAL if account.startswith("live:") else Severity.WARN,
        headline=(
            f"{account}: ledger {len(ledger_rows)} open rows ({ledger_value}c) vs broker "
            f"{len(broker)} positions ({broker_value}c)" + (f"; {shown}" if ids else "")
        ),
        measured=measured,
        inferred=(
            "an only_in_ledger row is absent at the broker yet still counted at its last "
            "mark; a value gap past the tolerance that no id explains is a mark or "
            "multiplier error"
        ),
        remedy=(
            "scripts/positions_reconcile.py --dry-run lists the rows absent at the broker; "
            "SIBYL_RECONCILE_CLOSE_ABSENT=1 arms the close (#2508)"
        ),
    )


class PositionsVsBrokerProbe:
    name = _NAME
    summary = (
        "Per broker account, from one fetch: open ledger rows, quantities and value vs the broker."
    )

    def __init__(
        self, *, ledger: Any | None = None, sources: Sequence[Source] | None = None
    ) -> None:
        self._ledger = ledger
        self._sources = sources

    def run(self) -> list[Finding]:
        ledger = self._ledger
        if ledger is None:
            from sibyl.positions.ledger import PositionsLedger

            ledger = PositionsLedger()
        findings: list[Finding] = []
        sources = list(self._sources) if self._sources is not None else []
        if self._sources is None:
            from sibyl.positions.reconcilers.alpaca import AlpacaReconciler
            from sibyl.positions.reconcilers.public import PublicReconciler

            for broker, cls in (("public", PublicReconciler), ("alpaca", AlpacaReconciler)):
                missing = [v for v in _CREDENTIALS[broker] if not os.environ.get(v)]
                if missing:
                    findings.append(
                        Finding(
                            probe=_NAME,
                            severity=Severity.NOTE,
                            headline=f"{broker}: not checked here, its credentials are absent",
                            measured={"missing_env": missing},
                        )
                    )
                    continue
                rec = cls(ledger=ledger)
                sources.append((rec.account, rec.fetch_positions))
        for account, fetch in sources:
            broker_positions = fetch()  # ONE read; a failure is the instrument's ERROR
            rows = ledger.snapshot(account=account, open_only=True)
            findings.append(compare(account, rows, broker_positions))
        return findings
