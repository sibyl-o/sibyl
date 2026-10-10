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
  value (the same fetch's price x multiplier x qty), both side-signed by the ledger's
  one rule: a short leg is negative (#2509, M2). The ledger's marks are as old as the
  last reconcile (a 10-minute timer), so the gap may be up to ``VALUE_TOLERANCE_BPS`` of
  the broker's GROSS value (a long and a short net to 0 but both marks age), and at
  least ``VALUE_TOLERANCE_FLOOR_CENTS``. Per id the same signed values are compared
  too: the sum of the absolute per-id gaps (``value_gap_by_id_cents``) must fit the same
  tolerance, so per-id errors of opposite sign cannot net out (two longs marked off in
  opposite directions, or a long and a short marked off the same way); past it each id
  is named in ``value_mismatch``. A row unpriced on BOTH sides adds 0 to both sums, so it is
  listed in ``unpriced``: the value check cannot see it.

AND, per Alpaca account (#2509 M3, live-02; redesigned in round 3, ADJUDICATION_R3):
- ``compare_equity``, the identity: the ledger's signed value, plus what the ledger by
  design cannot hold (``untracked``: a sub-share holding the parse drops and the ledger
  never writes, and the part of a kept holding its int quantity rounds away), against
  the sum of every holding's own ``market_value`` from the SAME positions read, in
  ALPACA'S OWN SIGN (a short's is negative: the recorded pair in tests/fixtures/alpaca
  shows it). No cash or equity enter it, so a move between the positions read and the
  account read cannot open it. The value comparison above uses one sign rule on both
  sides, so it cannot see a side read wrong; this one sees it twice over (the broker's
  sign is not ours), and names a holding whose sign disagrees with its parsed side. It
  fails past the tolerance above, on the broker's GROSS market value (a ghost the
  ledger still marks cannot widen it). A holding without a market value leaves it
  blind: ERROR on ``live:``, WARN otherwise, naming the holding; our parse never stands
  in for the broker's value. An account whose positions read failed is not checked
  (ERROR).
- ``compare_reads``, the broker's own consistency, from ONE ``GET /v2/account`` read:
  its equity less its cash against that same sum, within the same tolerance. WARN at
  most, on any account ("a move between them, or value outside /v2/positions"); it never
  suppresses or downgrades the identity.
- ``compare_cash_row``, the stored cash row (what nav.py adds to that value) against the
  read's cash. A row written within ``CASH_ROW_FRESH_S`` (two reconciles) may differ by a
  cash move since (a fill, a dividend, interest, a fee, a transfer) of up to
  ``CASH_ROW_TOLERANCE_BPS`` of the equity; an older row, or one of unknown age, by the
  floor only (the cash pass stopped writing it). A row holding equity (live-02) misses
  by the broker's whole position value.

SEVERITY. Any mismatch is CRITICAL on a ``live:`` account (real capital) and WARN on
any other, except the cash row's: WARN at most on any account, since a stale cash row
misstates NAV, never a position; the broker's two reads disagreeing is WARN too. A dropped
holding WITH a ledger row is a mismatch (its row keeps the old whole quantity).
Unpriced rows with no other mismatch are ERROR on ``live:`` (the value check is blind
there) and WARN on any other; on a mismatch they are named in its headline. A
sub-share holding with NO ledger row and nothing else wrong is WARN, "not tracked (by
design)": the reconciler never writes a dropped holding, so it
would otherwise page every day (#2508 round 2). A position the broker lists at quantity 0 is
not a holding (``listed_at_zero``). An account whose broker or ledger cannot be read is
an ERROR finding for THAT account, named by its account label; the other accounts are
still checked and reported. An account whose credentials are not in this environment
is a NOTE, named, never silently absent.

READ-ONLY. It fetches positions and the account and reads the ledgers; it never calls
``reconcile()``. The reconcilers and the ledger are imported inside the functions that
use them: the doctor is imported at every CLI start, the trading daemons included.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from sibyl.doctor.probe import Finding, Severity

VALUE_TOLERANCE_BPS = 200  # 2% of the gross position value
VALUE_TOLERANCE_FLOOR_CENTS = 100

#: The positions-reconcile timer's cadence (sibyl-positions-reconcile.timer:
#: OnUnitActiveSec=10min); its cash pass rewrites each broker's cash row every run.
RECONCILE_CADENCE_S = 600
#: A cash row written at most this long before the account read is FRESH: one late
#: run is not yet a cash pass that stopped writing.
CASH_ROW_FRESH_S = 2 * RECONCILE_CADENCE_S
#: A fresh cash row may differ from the read's cash by a cash move since it was
#: written, up to 0.5% of the read's equity (and at least the floor). An older row,
#: or one of unknown age, by the floor only.
CASH_ROW_TOLERANCE_BPS = 50

#: (account, fetch): ``fetch()`` is ONE broker read, a ``sibyl.markets.base.PositionsSnapshot``.
Source = tuple[str, Callable[[], Any]]
#: (account, fetch): ``fetch()`` is ONE account read carrying ``cash_cents`` and
#: ``equity_cents`` (``AlpacaReconciler.fetch_account``).
EquitySource = tuple[str, Callable[[], Any]]

# The env vars each client's ``from_env`` requires (exchanges/{public,alpaca}/auth.py).
_CREDENTIALS = {
    "public": ("PUBLIC_API_SECRET", "PUBLIC_ACCOUNT_ID"),
    "alpaca": ("ALPACA_API_KEY", "ALPACA_API_SECRET"),
}

_NAME = "positions_vs_broker"
#: What an account read that fails, or whose reader cannot be built, leaves unchecked
#: (the identity needs no account read, #2509 round 3).
_ACCOUNT_CHECKS = ("account value", "cash row")


def _side(pos: Any) -> str:
    side = pos.side
    return str(side.value if hasattr(side, "value") else side).upper()


def _broker_value_cents(pos: Any) -> int:
    from sibyl.positions.ledger import position_value_cents

    price = pos.current_price_cents
    if price is None:
        return 0
    return position_value_cents(
        _side(pos), int(price) * int(pos.multiplier or 1), int(pos.quantity)
    )


def _ledger_values(rows: Sequence[Any]) -> list[int]:
    from sibyl.positions.ledger import position_value_cents

    return [
        position_value_cents(r.side, r.mark_cents, r.local_qty)
        for r in rows
        if r.mark_cents is not None
    ]


def _ledger_value_cents(row: Any) -> int:
    """One ledger row's signed value at its mark; 0 when unmarked, as in the ledger sum."""
    from sibyl.positions.ledger import position_value_cents

    if row.mark_cents is None:
        return 0
    return position_value_cents(row.side, row.mark_cents, row.local_qty)


def _tolerance(values: Sequence[int]) -> int:
    return max(
        VALUE_TOLERANCE_FLOOR_CENTS, sum(abs(v) for v in values) * VALUE_TOLERANCE_BPS // 10_000
    )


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
    ledger_value = sum(_ledger_values(ledger_rows))
    broker_values = [_broker_value_cents(p) for p in broker]
    broker_value = sum(broker_values)
    gap = ledger_value - broker_value
    tolerance = _tolerance(broker_values)
    # Per id, on signed values: the SUM of the absolute per-id gaps must fit the same
    # gross tolerance, so per-id errors of opposite sign cannot cancel in the net gap
    # (#2508 round-1 SHOULD, deferred to #2509).
    by_id = {
        f"{c}/{s}": (_ledger_value_cents(led[c, s]), _broker_value_cents(brk[c, s]))
        for c, s in led.keys() & brk.keys()
    }
    id_gap = sum(abs(lv - bv) for lv, bv in by_id.values())
    value_ids = [
        f"{k}: ledger {lv}c broker {bv}c"
        for k, (lv, bv) in sorted(by_id.items(), key=lambda kv: (-abs(kv[1][0] - kv[1][1]), kv[0]))
        if lv != bv
    ]
    measured: dict[str, Any] = {
        "ledger_open_rows": len(ledger_rows),
        "broker_positions": len(broker),
        "broker_raw_positions": raw,
        "value_gap_cents": gap,
        "ledger_value_cents": ledger_value,
        "broker_value_cents": broker_value,
        "value_tolerance_cents": tolerance,
        "value_gap_by_id_cents": id_gap,
        "value_mismatch": value_ids,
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
        and id_gap <= tolerance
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
    ids = (
        only_ledger
        + only_broker
        + qty
        + dropped_ids
        + (value_ids if id_gap > tolerance else [])
        + [f"{u}: unpriced" for u in unpriced]
    )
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
            "tolerance that no id explains is a mark or multiplier error; a value_mismatch "
            "past it whose net gap is small is per-id errors of opposite sign netting out"
        ),
        remedy=(
            "scripts/positions_reconcile.py --dry-run lists the rows absent at the broker; "
            "SIBYL_RECONCILE_CLOSE_ABSENT=1 arms the close (#2508)"
        ),
    )


def _read_failed(
    account: str, exc: Exception, *, checks: tuple[str, ...] = ("positions",)
) -> Finding:
    """An account the probe could not read: the instrument's ERROR, for that account
    (and those ``checks``: its positions, its Alpaca equity and cash row, which both
    need the account read, or its cash row) only. The headline names each one."""
    detail = f"{type(exc).__name__}: {exc}"[:300]
    what = "not checked" if checks == ("positions",) else f"{' and '.join(checks)} not checked"
    return Finding(
        probe=_NAME,
        severity=Severity.ERROR,
        headline=f"{account}: {what}, the read failed: {detail}",
        measured={"read_error": detail} | {f"{c.replace(' ', '_')}_compared": 0 for c in checks},
    )


def _raises(exc: Exception) -> Callable[[], Any]:
    """An account read whose reader could not be built: it fails where the read would."""

    def fetch() -> Any:
        raise exc

    return fetch


def _positions_unread(account: str) -> Finding:
    """An Alpaca account whose positions read failed this run: the identity and the
    account value both compare against that read's market values, so neither is checked;
    a value is never guessed."""
    return Finding(
        probe=_NAME,
        severity=Severity.ERROR,
        headline=f"{account}: identity and account value not checked, its positions read failed",
        measured={"identity_compared": 0, "account_value_compared": 0},
        inferred="both compare against the positions read's own market values",
    )


def _holding_id(holding: Any) -> str:
    return f"{holding.contract_id}/{_side(holding)}"


def _shown(ids: Sequence[str]) -> str:
    return ", ".join(ids[:5]) + (f" +{len(ids) - 5} more" if len(ids) > 5 else "")


def _market_values(snapshot: Any) -> tuple[list[Any], list[str]]:
    """The positions read's holdings, each with the broker's OWN market value, and the ids
    of those it did not value. A snapshot with no ``holdings`` beside a listed holding
    comes from a client that reports none (Public's): it values none of them. An empty
    read values everything there is, at 0."""
    holdings = list(snapshot.holdings)
    if not holdings:
        listed = [*snapshot.positions, *snapshot.dropped]
        return [], sorted(_holding_id(h) for h in listed)
    return holdings, sorted(_holding_id(h) for h in holdings if h.market_value_cents is None)


def _remainder_cents(holding: Any) -> int:
    """The broker's own value of the part of a kept holding the int parse rounded away,
    ``market_value x (|raw qty| - kept) / |raw qty|``, to the cent: 10.4 shares kept as
    10 leave 0.4 of the value; 10.6 kept as 11, minus 0.4 (#2509 round 3, H2)."""
    raw = abs(Decimal(holding.raw_quantity))
    part = Decimal(int(holding.market_value_cents)) * (raw - holding.kept_quantity) / raw
    return int(part.to_integral_value(rounding=ROUND_HALF_EVEN))


def compare_equity(account: str, ledger_rows: Sequence[Any], snapshot: Any) -> Finding:
    """The identity (#2509 M3, redesigned in round 3, ADJUDICATION_R3 MUST 1, 3, 4): the
    ledger's signed value ``L`` plus the untracked term ``U`` against ``R``, the sum of
    every holding's own ``market_value`` from ONE positions read (``snapshot``), kept and
    dropped, in ALPACA'S OWN SIGN: never ``abs()``ed, never re-signed by our side parse.

    Why the broker's own sign: round 2 signed each raw value by our parsed side, so a
    side read wrong entered the ledger and the check alike, and the check could not see
    it (tau's repro). The recorded pair (tests/fixtures/alpaca/{positions,account}.json,
    2026-08-19, 25 ms apart) holds 18 holdings, 3 of them short: every short's
    market_value is negative, every long's >= 0, and equity less cash (468,589c) is
    their sum (468,588c) to 1c. A leg whose side we read wrong misses ``R`` by twice its
    value, and a holding whose nonzero sign disagrees with its parsed side is named.

    ``U`` is what the ledger by design cannot hold: a dropped holding with no ledger row,
    at its own market value, and the part a kept holding's int quantity rounds away
    (:func:`_remainder_cents`). A dropped holding WITH a ledger row is valued by that
    row; ``compare`` names it.

    No cash and no equity enter it, so a fill, transfer or dividend between the positions
    read and the account read cannot open it (``compare_reads`` judges that pair). The
    bound is ``compare``'s: 2% of the broker's GROSS market value, at least 100c.

    A holding without a market value makes ``R`` unknown: the identity is blind, ERROR on
    ``live:`` and WARN otherwise, naming it. Our parse never stands in for ``R`` (round
    2's parsed basis judged the ledger against the parse it shares).
    """
    holdings, unvalued = _market_values(snapshot)
    ledger_value = sum(_ledger_values(ledger_rows))
    live = account.startswith("live:")
    if unvalued:
        return Finding(
            probe=_NAME,
            severity=Severity.ERROR if live else Severity.WARN,
            headline=(
                f"{account}: identity not checked, {len(unvalued)} holding(s) carry no "
                f"market value: {_shown(unvalued)}"
            ),
            measured={
                "ledger_value_cents": ledger_value,
                "unvalued": unvalued,
                "identity_compared": 0,
            },
            inferred=(
                "the broker's side of the identity is the sum of every holding's own "
                "market_value; one missing leaves it unknown, and our parse never stands "
                "in for it; the account value is not compared either"
            ),
        )
    values = [int(h.market_value_cents) for h in holdings]
    broker_value = sum(values)
    tolerance = _tolerance(values)
    held = {(r.contract_id, r.side) for r in ledger_rows}
    untracked: list[tuple[str, int]] = []
    for h in holdings:
        if h.kept_quantity == 0:
            if (h.contract_id, _side(h)) not in held:
                untracked.append((f"{_holding_id(h)} {h.raw_quantity}", int(h.market_value_cents)))
        elif abs(Decimal(h.raw_quantity)) != h.kept_quantity:
            untracked.append(
                (f"{_holding_id(h)} {h.raw_quantity}, {h.kept_quantity} kept", _remainder_cents(h))
            )
    untracked_value = sum(cents for _, cents in untracked)
    named = sorted(f"{label}: {cents}c" for label, cents in untracked)
    disagree = sorted(
        _holding_id(h)
        for h in holdings
        if h.market_value_cents and (int(h.market_value_cents) < 0) != (_side(h) == "SELL")
    )
    gap = ledger_value + untracked_value - broker_value
    measured: dict[str, Any] = {
        "ledger_value_cents": ledger_value,
        "untracked_value_cents": untracked_value,
        "untracked": named,
        "positions_read_value_cents": broker_value,
        "identity_gap_cents": gap,
        "identity_tolerance_cents": tolerance,
        "side_disagrees": disagree,
    }
    note = f", {untracked_value}c of it untracked by design: {_shown(named)}" if untracked else ""
    sides = f"; side disagrees with the broker's own sign: {_shown(disagree)}" if disagree else ""
    within = abs(gap) <= tolerance
    if within and not disagree:
        return Finding(
            probe=_NAME,
            severity=Severity.OK,
            headline=f"{account}: ledger value matches the broker's own market value{note}",
            measured=measured,
        )
    if within:
        return Finding(
            probe=_NAME,
            severity=Severity.WARN,
            headline=(
                f"{account}: ledger value matches the broker's own market value{note}{sides}"
            ),
            measured=measured,
            inferred=(
                "the broker values a holding with the sign of the other side: the ledger "
                "row's sign is in doubt, within the tolerance"
            ),
        )
    return Finding(
        probe=_NAME,
        severity=Severity.CRITICAL if live else Severity.WARN,
        headline=(
            f"{account}: ledger value {ledger_value}c vs the broker's own market value "
            f"{broker_value}c (gap {gap}c{note}){sides}"
        ),
        measured=measured,
        inferred=(
            "a gap of twice a short leg's value is that leg's side read wrong (ours or the "
            "ledger's row); no cash or equity enter the identity, so a move between the "
            "positions read and the account read cannot open it; a fill since the last "
            "reconcile can, until the next one"
        ),
        remedy=(
            "first rule out what this account's positions finding already shows: marks up "
            "to one reconcile old and a fill since it (the next positions-reconcile, within "
            "10 min, refreshes them), a ghost row the ledger still marks (its "
            "only_in_ledger), a dropped holding the ledger still holds a whole row for (its "
            "dropped_by_parse); sub-share holdings and rounded quantities are already "
            "counted (untracked). Otherwise a short stored as long, or a mark or "
            "multiplier error"
        ),
    )


def compare_reads(account: str, snapshot: Any, broker_account: Any) -> Finding | None:
    """The broker's own two reads against each other (#2509 round 3, ADJUDICATION_R3 MUST
    2): ONE account read's equity less its cash against the positions read's own market
    values (``R``, as in :func:`compare_equity`), within the identity's tolerance.

    Alpaca's docs (GET /v2/account, read 2026-10-09): ``equity`` is "Cash +
    long_market_value + short_market_value", so equity less cash is the broker's value of
    every position it holds. A gap is a move between the reads (a fill, a transfer, a
    dividend), or value the account holds outside /v2/positions. WARN at most, on any
    account; it never suppresses or downgrades the identity. None when ``R`` is unknown:
    the identity's blind finding names why.
    """
    holdings, unvalued = _market_values(snapshot)
    if unvalued:
        return None
    values = [int(h.market_value_cents) for h in holdings]
    read_value = sum(values)
    cash = int(broker_account.cash_cents)
    equity = int(broker_account.equity_cents)
    tolerance = _tolerance(values)
    gap = equity - cash - read_value
    measured: dict[str, Any] = {
        "positions_read_value_cents": read_value,
        "account_value_cents": equity - cash,
        "broker_cash_cents": cash,
        "broker_equity_cents": equity,
        "reads_gap_cents": gap,
        "reads_tolerance_cents": tolerance,
    }
    if abs(gap) <= tolerance:
        return Finding(
            probe=_NAME,
            severity=Severity.OK,
            headline=f"{account}: the broker's two reads agree on its positions' value",
            measured=measured,
        )
    return Finding(
        probe=_NAME,
        severity=Severity.WARN,
        headline=(
            f"{account}: the broker's two reads disagree: a move between them, or value "
            f"outside /v2/positions (positions read {read_value}c, account read "
            f"{equity - cash}c: equity {equity}c less cash {cash}c; gap {gap}c)"
        ),
        measured=measured,
        inferred=(
            "equity less cash is the broker's value of every position it holds; the "
            "positions read, taken first, valued them otherwise. This never judges the "
            "ledger: the identity does, apart"
        ),
        remedy=(
            "the next run reads both again; a gap that stays while nothing trades is value "
            "the account holds outside GET /v2/positions: compare it with GET /v2/account"
        ),
    )


def compare_cash_row(
    account: str, cash_rows: Sequence[Any], broker_account: Any, *, now: datetime
) -> Finding:
    """The stored cash row, which nav.py adds to the account's position value, against
    the cash of ONE account read (#2509 round 1). WARN at most, on any account.

    A row written at most ``CASH_ROW_FRESH_S`` before ``now`` may differ by a cash move
    since, up to ``CASH_ROW_TOLERANCE_BPS`` of the read's equity; an older row, or one
    of unknown age, by ``VALUE_TOLERANCE_FLOOR_CENTS`` only. Several rows are summed, as
    nav.py sums them, and aged by the oldest. An absent row is WARN whatever the broker's
    cash: the cash pass never wrote one.
    """
    stored = sum(int(r.cash_cents) for r in cash_rows) if cash_rows else None
    broker_cash = int(broker_account.cash_cents)
    equity = int(broker_account.equity_cents)
    stamps = [r.reconciled_ts for r in cash_rows]
    age_s = (
        int((now - min(stamps)).total_seconds())
        if stamps and all(ts is not None for ts in stamps)
        else None
    )
    fresh = age_s is not None and age_s <= CASH_ROW_FRESH_S
    tolerance = VALUE_TOLERANCE_FLOOR_CENTS
    if fresh:
        tolerance = max(tolerance, abs(equity) * CASH_ROW_TOLERANCE_BPS // 10_000)
    gap = (stored or 0) - broker_cash
    measured: dict[str, Any] = {
        "ledger_cash_cents": stored,
        "broker_cash_cents": broker_cash,
        "broker_equity_cents": equity,
        "cash_gap_cents": gap,
        "cash_tolerance_cents": tolerance,
        "cash_row_age_s": age_s,
        "cash_row_fresh": fresh,
    }
    if stored is not None and abs(gap) <= tolerance:
        return Finding(
            probe=_NAME,
            severity=Severity.OK,
            headline=f"{account}: the cash row matches the broker's cash",
            measured=measured,
        )
    row = "absent" if stored is None else f"{stored}c"
    age = "age unknown" if age_s is None else f"{age_s}s old"
    return Finding(
        probe=_NAME,
        severity=Severity.WARN,
        headline=(
            f"{account}: cash row {row} vs the broker's cash {broker_cash}c (gap {gap}c; row {age})"
        ),
        measured=measured,
        inferred=(
            "nav.py adds this row to the account's position value, so the gap is that "
            "account's NAV error; an absent row counts as 0; a gap equal to the broker's "
            "position value (equity less cash) is a row holding equity (live-02)"
        ),
        remedy=(
            "on a fresh row, a cash move (a fill, a dividend, interest, a fee or a "
            "transfer) since the row was written; the next positions-reconcile (every "
            "10 min) rewrites it. A row older than two reconciles was not rewritten: see "
            "that run's cash_unreadable"
        ),
    )


class PositionsVsBrokerProbe:
    name = _NAME
    summary = (
        "Per broker account, from one fetch: open ledger rows, quantities and value vs the "
        "broker; per Alpaca account, the ledger's value vs that fetch's own market values, "
        "and from one account read, its equity less cash vs those values and the stored "
        "cash row vs its cash."
    )

    def __init__(
        self,
        *,
        ledger: Any | None = None,
        sources: Sequence[Source] | None = None,
        balances: Any | None = None,
        equity_sources: Sequence[EquitySource] | None = None,
    ) -> None:
        self._ledger = ledger
        self._sources = sources
        self._balances = balances
        self._equity_sources = equity_sources

    def run(self) -> list[Finding]:
        from sibyl.markets.base import PositionsSnapshot

        ledger = self._ledger
        if ledger is None:
            from sibyl.positions.ledger import PositionsLedger

            ledger = PositionsLedger()
        findings: list[Finding] = []
        sources = list(self._sources) if self._sources is not None else []
        equity_sources = list(self._equity_sources or [])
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
                if broker != "alpaca":
                    continue
                # Alpaca's account read gets its own reconciler, so its own client:
                # fetch_snapshot's asyncio.run closes the event loop the first client's
                # HTTP session is bound to. Its own ``try`` too: a reader that cannot be
                # built is the account read's ERROR, reported where that read would be,
                # after the identity, which needs no account read (#2509 round 3).
                try:
                    acct = alpaca.AlpacaReconciler(ledger=ledger)
                except Exception as exc:  # noqa: BLE001
                    equity_sources.append((rec.account, _raises(exc)))
                    continue
                equity_sources.append((rec.account, acct.fetch_account))
        rows_by_account: dict[str, Sequence[Any]] = {}
        snaps_by_account: dict[str, PositionsSnapshot] = {}
        for account, fetch in sources:
            # Per account: a broker or ledger that cannot be read is that account's
            # ERROR, and every other account is still checked and reported.
            try:
                snap = fetch()  # ONE read
                if not isinstance(snap, PositionsSnapshot):
                    raise TypeError(f"expected a PositionsSnapshot, got {type(snap).__name__}")
                rows = ledger.snapshot(account=account, open_only=True)
                rows_by_account[account] = rows
                snaps_by_account[account] = snap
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
        balances = self._balances
        for account, fetch_account in equity_sources:
            # The identity needs only the positions read and the ledger (#2509 round 3):
            # judged first, so a failed account read hides nothing of it.
            snap = snaps_by_account.get(account)
            if snap is None:
                findings.append(_positions_unread(account))
            else:
                try:
                    findings.append(compare_equity(account, rows_by_account[account], snap))
                except Exception as exc:  # noqa: BLE001
                    findings.append(_read_failed(account, exc, checks=("identity",)))
            # Per account too: a failed account read is that account's ERROR (the
            # account value and the cash row both need it), a failed cash-row read the
            # cash row's, and the findings already made are kept.
            try:
                broker_account = fetch_account()  # ONE read: its cash and equity together
                now = datetime.now(UTC)
                agree = None if snap is None else compare_reads(account, snap, broker_account)
                if agree is not None:
                    findings.append(agree)
            except Exception as exc:  # noqa: BLE001
                # Kimi LOW (round 2): name everything this read leaves unchecked.
                findings.append(_read_failed(account, exc, checks=_ACCOUNT_CHECKS))
                continue
            try:
                if balances is None:
                    from sibyl.positions.balances import BalancesLedger

                    balances = BalancesLedger()
                cash_rows = balances.snapshot(account=account)
                findings.append(compare_cash_row(account, cash_rows, broker_account, now=now))
            except Exception as exc:  # noqa: BLE001
                findings.append(_read_failed(account, exc, checks=("cash row",)))
        return findings
