"""Does the positions ledger hold what each broker reports? (#2508, plan M1, ADR-031)

THE INCIDENT THIS CATCHES. On 2026-10-09 the ledger held 13 open ``live:public`` rows
and Public reported 12: SKHYV, the pre-conversion ticker of SKHY, had stayed open since
2026-07-11 and added $3,442.80 of phantom REAL capital to the Live card. Broker-paper
held 96 rows against Alpaca's 35, 42 of them options that had already expired. No
reconciler closed a row the broker stopped reporting, and nothing compared the two.

WHAT IT COMPARES, per broker account, from ONE positions fetch each (the reconciler's
own ``fetch_snapshot``, so both read the same client output):
- the broker's RAW position count against what the int-quantity parse kept. A holding
  the parse drops (a sub-share remainder) is listed in ``dropped_by_parse`` with the
  broker's own quantity: the reconciler counts it as held and leaves its row as it is,
  so a ledger that agrees with the parse could still disagree with the broker;
- the ledger's open rows against the broker's positions, keyed ``(contract_id, side)``:
  ids only in the ledger (a ghost), only at the broker (never written), and quantities
  that differ. These are exact;
- the sum of ledger value (mark x qty over marked open rows) against the sum of broker
  value (the same fetch's price x multiplier x qty). The ledger's marks are as old as the
  last reconcile (a 10-minute timer), so the gap may be up to ``VALUE_TOLERANCE_BPS`` of
  the broker's value, and at least ``VALUE_TOLERANCE_FLOOR_CENTS``. A row unpriced on
  BOTH sides adds 0 to both sums, so it is listed in ``unpriced``: the value check
  cannot see it.
Values are unsigned, as the ledger and nav store them today; M2 (#2509) signs short
legs, on both sides of this comparison (``_broker_value_cents`` and the ledger sum).

SEVERITY. Any mismatch is CRITICAL on a ``live:`` account (real capital) and WARN on
any other; a dropped holding WITH a ledger row is a mismatch (its row keeps the old
whole quantity). Unpriced rows with no other mismatch are ERROR on ``live:`` (the value
check is blind there) and WARN on any other; on a mismatch they are named in its
headline. A sub-share holding with NO ledger row and nothing else wrong is WARN, "not
tracked (by design)": the reconciler never writes a dropped holding, so it would
otherwise page every day (#2508 round 2). A position the broker lists at quantity 0 is
not a holding (``listed_at_zero``). An account whose broker or ledger cannot be read is
an ERROR finding for THAT account, named by its account label; the other accounts are
still checked and reported. An account whose credentials are not in this environment
is a NOTE, named, never silently absent.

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

#: (account, fetch): ``fetch()`` is ONE broker read, a ``sibyl.markets.base.PositionsSnapshot``.
Source = tuple[str, Callable[[], Any]]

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


def compare(
    account: str,
    ledger_rows: Sequence[Any],
    broker: Sequence[Any],
    *,
    dropped: Sequence[Any] = (),
    raw_count: int | None = None,
    flat: Sequence[str] = (),
) -> Finding:
    """One account's verdict: the ledger's open rows against one broker fetch.

    ``broker`` is what the parse kept, ``dropped`` what it could not represent,
    ``flat`` the positions listed at quantity 0 (not holdings), and ``raw_count`` the
    broker's own list length, flat entries included. ``broker_raw_positions`` counts
    the holdings it listed: ``raw_count`` less ``flat`` (default: kept plus dropped).
    """
    raw = len(broker) + len(dropped) if raw_count is None else raw_count - len(flat)
    led = {(r.contract_id, r.side): r for r in ledger_rows}
    brk = {(p.contract_id, _side(p)): p for p in broker}
    drp = {(d.contract_id, _side(d)): d for d in dropped}
    only_ledger = sorted(f"{c}/{s}" for c, s in led.keys() - brk.keys() - drp.keys())
    only_broker = sorted(f"{c}/{s}" for c, s in brk.keys() - led.keys())
    dropped_ids = sorted(
        f"{c}/{s}: broker {d.raw_quantity}, "
        + (f"ledger {led[c, s].local_qty}" if (c, s) in led else "not in the ledger")
        for (c, s), d in drp.items()
    )
    # A dropped holding with a ledger row is a mismatch; one with no row is untracked.
    dropped_rows = sorted(
        f"{c}/{s}: broker {d.raw_quantity}, ledger {led[c, s].local_qty}"
        for (c, s), d in drp.items()
        if (c, s) in led
    )
    untracked = sorted(
        f"{c}/{s} {d.raw_quantity}" for (c, s), d in drp.items() if (c, s) not in led
    )
    qty = sorted(
        f"{c}/{s}: ledger {led[c, s].local_qty} broker {int(brk[c, s].quantity)}"
        for c, s in led.keys() & brk.keys()
        if led[c, s].local_qty != int(brk[c, s].quantity)
    )
    unpriced = sorted(
        f"{c}/{s}"
        for c, s in led.keys() & brk.keys()
        if led[c, s].mark_cents is None and brk[c, s].current_price_cents is None
    )
    ledger_value = sum(r.mark_cents * r.local_qty for r in ledger_rows if r.mark_cents is not None)
    broker_value = sum(_broker_value_cents(p) for p in broker)
    gap = ledger_value - broker_value
    tolerance = max(VALUE_TOLERANCE_FLOOR_CENTS, abs(broker_value) * VALUE_TOLERANCE_BPS // 10_000)
    measured: dict[str, Any] = {
        "ledger_open_rows": len(ledger_rows),
        "broker_positions": len(broker),
        "broker_raw_positions": raw,
        "value_gap_cents": gap,
        "ledger_value_cents": ledger_value,
        "broker_value_cents": broker_value,
        "value_tolerance_cents": tolerance,
        "only_in_ledger": only_ledger,
        "only_at_broker": only_broker,
        "qty_mismatch": qty,
        "dropped_by_parse": dropped_ids,
        "unpriced": unpriced,
        "listed_at_zero": sorted(flat),
    }
    live = account.startswith("live:")
    matched = (
        len(ledger_rows) == len(broker) == raw - len(untracked)
        and not (only_ledger or only_broker or qty or dropped_rows)
        and abs(gap) <= tolerance
    )
    if matched and not unpriced and untracked:
        return Finding(
            probe=_NAME,
            severity=Severity.WARN,
            headline=(
                f"{account}: rows and value match the broker; {len(untracked)} "
                "sub-share holding, not tracked (by design): "
                + ", ".join(untracked[:5])
                + (f" +{len(untracked) - 5} more" if len(untracked) > 5 else "")
            ),
            measured=measured,
            inferred="the reconciler counts a dropped holding as held and never writes it",
        )
    if matched and not unpriced:
        return Finding(
            probe=_NAME,
            severity=Severity.OK,
            headline=f"{account}: {len(broker)} positions, rows and value match the broker",
            measured=measured,
        )
    if matched:
        return Finding(
            probe=_NAME,
            severity=Severity.ERROR if live else Severity.WARN,
            headline=(
                f"{account}: ids and quantities match the broker, but {len(unpriced)} "
                f"row(s) have no price on either side, so their value is not verified: "
                + ", ".join(unpriced[:5])
                + (f" +{len(unpriced) - 5} more" if len(unpriced) > 5 else "")
            ),
            measured=measured,
            inferred="a row with no mark and no broker price adds 0 to both value sums",
        )
    ids = only_ledger + only_broker + qty + dropped_ids + [f"{u}: unpriced" for u in unpriced]
    shown = ", ".join(ids[:5]) + (f" +{len(ids) - 5} more" if len(ids) > 5 else "")
    return Finding(
        probe=_NAME,
        severity=Severity.CRITICAL if live else Severity.WARN,
        headline=(
            f"{account}: ledger {len(ledger_rows)} open rows ({ledger_value}c) vs broker "
            f"{len(broker)} positions ({broker_value}c)"
            + (f", {raw} listed before the parse" if raw != len(broker) else "")
            + (f"; {shown}" if ids else "")
        ),
        measured=measured,
        inferred=(
            "an only_in_ledger row is absent at the broker yet still counted at its last "
            "mark; a dropped_by_parse holding is held at the broker in a quantity the int "
            "parse cannot represent, so its row is left as it was; a value gap past the "
            "tolerance that no id explains is a mark or multiplier error"
        ),
        remedy=(
            "scripts/positions_reconcile.py --dry-run lists the rows absent at the broker; "
            "SIBYL_RECONCILE_CLOSE_ABSENT=1 arms the close (#2508)"
        ),
    )


def _read_failed(account: str, exc: Exception) -> Finding:
    """An account the probe could not read: the instrument's ERROR, for that account only."""
    detail = f"{type(exc).__name__}: {exc}"[:300]
    return Finding(
        probe=_NAME,
        severity=Severity.ERROR,
        headline=f"{account}: not checked, the read failed: {detail}",
        measured={"read_error": detail, "positions_compared": 0},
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
        from sibyl.markets.base import PositionsSnapshot

        ledger = self._ledger
        if ledger is None:
            from sibyl.positions.ledger import PositionsLedger

            ledger = PositionsLedger()
        findings: list[Finding] = []
        sources = list(self._sources) if self._sources is not None else []
        if self._sources is None:
            from sibyl.positions.reconcilers import alpaca, public

            # The account label each reconciler writes under, for a reconciler that
            # cannot even be built (Alpaca's is realness-derived: either canonical one).
            labels = {
                "public": public.DEFAULT_ACCOUNT,
                "alpaca": " or ".join(alpaca._CANONICAL_ACCOUNTS),
            }
            for broker, cls in (
                ("public", public.PublicReconciler),
                ("alpaca", alpaca.AlpacaReconciler),
            ):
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
                try:
                    rec = cls(ledger=ledger)
                except Exception as exc:  # noqa: BLE001 — one broker must not hide another
                    findings.append(_read_failed(labels[broker], exc))
                    continue
                sources.append((rec.account, rec.fetch_snapshot))
        for account, fetch in sources:
            # Per account: a broker or ledger that cannot be read is that account's
            # ERROR, and every other account is still checked and reported.
            try:
                snap = fetch()  # ONE read
                if not isinstance(snap, PositionsSnapshot):
                    raise TypeError(f"expected a PositionsSnapshot, got {type(snap).__name__}")
                rows = ledger.snapshot(account=account, open_only=True)
                findings.append(
                    compare(
                        account,
                        rows,
                        snap.positions,
                        dropped=snap.dropped,
                        raw_count=snap.raw_count,
                        flat=snap.flat,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                findings.append(_read_failed(account, exc))
        return findings
