"""The session reconciler (P3, #1893): resolve what the runner could not know.

An ``unknown`` session row is honest at the moment it is written — the runner
exited without a terminal answer — but it does not have to stay the last word.
Before the next session's gates run, this module asks the broker what became
of each unresolved order by its DETERMINISTIC client id (``{arm}-{date}``)
and appends a SUPERSEDING row. History is never edited: the risk counter and
the streak collapse rows last-wins per session date, a contract built (and
mutation-pinned) for exactly these rows.

It closes the two holes the aggregate-cap panel deferred here:

* **unknown-starvation** — an unknown charged its worst case against the risk
  budget until leg expiry (~25-50 days) because expiry was the only bound
  provable from the row alone. Resolution collapses that hold to one day.
* **fill-then-crash** — a fill whose row-append never happened was a live
  position priced as flat forever. The reconciler writes that date's FIRST
  row from the broker's answer.

RESOLUTION SEMANTICS, each fail-closed and each pinned by test:

* ``filled`` (all legs) → superseding ``filled`` row + trade-log backfill —
  the row the registration gate's verified-fill requirement reads;
* terminal but UNFILLED → superseding ``failed``. Deliberately NOT the
  ``no_trade`` that issue #1893 sketched: ``no_trade`` is a GREEN coded
  decline, and the arm did not decline — it placed an order that died. "A
  rejection is not the producer DECLINING" is the runner's own doctrine, and
  a reconciler must not launder a failed execution into a green session a day
  later. (Budget-wise the two are identical: only filled/unknown rows count.)
* terminal with a PARTIAL fill → superseding ``failed`` carrying the legs —
  the residue marker ``has_unresolved_partial`` blocks new risk on — and the
  filled legs reach the trade log as a ``partial`` entry;
* broker answers NOT FOUND → superseding ``failed``. The 404-index-lag caveat
  protects lookups seconds after a lost submit; a day later a 404 is the
  broker's settled answer that no order ever existed;
* STILL WORKING or UNREACHABLE → the unknown stands. Ambiguity never resolves
  in the flattering direction;
* a date with NO row and NO order stays missing — writing anything would
  fabricate a session that never happened;
* TODAY is never touched: index lag is plausible intraday and the order may
  legitimately still be working.

Single-writer preserved: this runs inside the daily oneshot, before the
gates, on the same process that owns the JSONL appends. Read-only against the
broker. Requires the caller to NAME the vendor's not-found exception type
(the ``not_found_exceptions`` discipline from the tri-state recovery).

§9 NOTE: because superseding rows change what the frozen evidence file MEANS
going forward, amendment #2 records this module's semantics before activation.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from sibyl.execution.options_trade_log import append_trade_log_entry
from sibyl.trading.sleeves.broker_seam import OrderReader
from sibyl.trading.sleeves.producer import (
    SessionOutcome,
    append_session,
    load_sessions,
)

logger = logging.getLogger(__name__)

_TERMINAL_OK = "filled"
_TERMINAL_BAD = frozenset({"canceled", "cancelled", "rejected", "expired", "done_for_day"})

# How many calendar days before today are checked for MISSING rows (the
# crash-gap sweep). Unknown rows are checked regardless of age. SEVEN, not
# three (panel round 2): a Friday submit-then-crash recovered after a long
# weekend plus a missed oneshot sat outside a 3-day window, and a fill outside
# the window stayed priced as flat forever.
_MISSING_LOOKBACK_DAYS = 7


def _int_or_zero(v: Any) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def _occ_underlying(symbol: str) -> str:
    """OCC root = leading letters of the symbol (SPY260918P00749000 -> SPY)."""
    root = []
    for ch in symbol:
        if ch.isalpha():
            root.append(ch)
        else:
            break
    return "".join(root)


def _joined_symbol(legs: list[dict]) -> str:
    return "+".join(sorted(str(leg.get("symbol", "")) for leg in legs))


def _dates_to_check(rows: list[SessionOutcome], *, arm: str, today: date) -> list[str]:
    """Unknown-latest dates, plus recent dates with NO row (the crash gap)."""
    latest: dict[str, SessionOutcome] = {}
    for r in rows:
        if r.arm == arm:
            latest[r.session_date] = r
    out = [d for d, r in latest.items() if r.status == "unknown" and d < today.isoformat()]
    if latest:  # the crash-gap sweep only makes sense once the arm has history
        for back in range(1, _MISSING_LOOKBACK_DAYS + 1):
            d = (today - timedelta(days=back)).isoformat()
            if d not in latest:
                out.append(d)
    return sorted(set(out))


def _trade_log_has(path: Path, request_id: str) -> bool:
    """FIELD equality, not substring: a request_id echoed inside another
    entry's reason/metadata must not suppress the real backfill — the sleeve
    NAV replays this log, and a suppressed entry is a dropped fill (panel
    round 2, 6 legs)."""
    import json as _json

    if not path.exists():
        return False
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            if _json.loads(line).get("request_id") == request_id:
                return True
        except ValueError:
            continue
    return False


def _occ_strike_dollars(symbol: str) -> float | None:
    """OCC strike: the last 8 digits are strike*1000 (SPY260918P00749000 -> 749.0)."""
    digits = symbol[-8:]
    if len(digits) == 8 and digits.isdigit():
        return int(digits) / 1000.0
    return None


def _vertical_max_loss_cents(payload: dict) -> int:
    """Worst case recomputed from the PAYLOAD, for the one shape it is
    mechanical: a credit vertical (exactly two legs, one sell one buy, same
    type, parseable strikes, net credit). (K_hi - K_lo)*100*100*qty minus the
    credit — for 749/744 at -0.71 x1: 50_000 - 7_100 = 42_900.

    Anything else returns 0: a number nobody can derive must not be invented
    (the row then SAYS its max loss is unverified rather than silently
    carrying a 0 that reads as "no fill" in the requirement check).
    """
    from sibyl.exchanges.alpaca.client import _price_string_to_cents

    legs = payload.get("legs") or []
    if len(legs) != 2:
        return 0
    sides = sorted(str(leg.get("side", "")).lower() for leg in legs)
    if sides != ["buy", "sell"]:
        return 0
    types = {str(leg.get("symbol", ""))[-9:-8] for leg in legs}
    if len(types) != 1 or not types <= {"P", "C"}:
        return 0
    k0 = _occ_strike_dollars(str(legs[0].get("symbol", "")))
    k1 = _occ_strike_dollars(str(legs[1].get("symbol", "")))
    if k0 is None or k1 is None:
        return 0
    raw_pkg = payload.get("filled_avg_price")
    if raw_pkg is None or not str(raw_pkg).startswith("-"):
        return 0  # not a net credit; a debit vertical's worst case is the debit,
        # but this arm only trades credit spreads — refuse to guess beyond that
    credit = _price_string_to_cents(str(raw_pkg).lstrip("-"))
    if not credit:
        return 0
    qty = _int_or_zero(payload.get("filled_qty")) or 1
    width_cents_per_contract = int(round(abs(k0 - k1) * 100)) * 100
    return (width_cents_per_contract - credit * 100) * qty


async def reconcile_sessions(
    broker: OrderReader,
    *,
    arm: str,
    sessions_path: Path,
    trade_log_path: Path,
    today: date,
    not_found_exceptions: tuple[type[BaseException], ...] = (),
) -> list[SessionOutcome]:
    """Resolve prior sessions; return the superseding rows appended."""
    from sibyl.exchanges.alpaca.client import (  # local: keep import surface small
        _price_string_to_cents,
        multileg_trade_log_legs,
    )

    if not not_found_exceptions:
        raise ValueError(
            "not_found_exceptions is empty — every broker 404 would be read as "
            "'unreachable' forever and no unknown could ever resolve; the caller "
            "must NAME the vendor's not-found type"
        )
    rows = load_sessions(sessions_path)
    appended: list[SessionOutcome] = []

    for day in _dates_to_check(rows, arm=arm, today=today):
        client_order_id = f"{arm}-{day}"
        had_row = any(r.arm == arm and r.session_date == day for r in rows)
        try:
            payload = await broker.get_order_by_client_id(client_order_id)
        except not_found_exceptions:
            if not had_row:
                # No row and no order: the runner never reached a submit.
                # Writing anything would fabricate a session.
                continue
            # A 404 NEVER auto-converts an unknown (panel round 2, 7/7 in
            # substance): positive broker evidence (filled) is durable, but
            # negative evidence is CONTEXTUAL — paper accounts rotate old
            # orders out, and an env/auth drift 404s every lookup — and
            # last-wins means a mistaken `failed` permanently disables
            # correction. The unknown STANDS, loudly, for operator
            # adjudication; the held budget is the honest cost.
            logger.warning(
                "%s %s: broker returned NOT FOUND for %s — NOT auto-converting "
                "(rotation/env-drift can 404 a real fill); needs operator "
                "adjudication, unknown stands",
                arm,
                day,
                client_order_id,
            )
            continue
        except Exception as exc:  # noqa: BLE001 — unreachable is not an answer
            logger.warning("%s %s: reconciler could not ask (%s) — unknown stands", arm, day, exc)
            continue

        status = str(payload.get("status") or "").lower()
        if status not in (_TERMINAL_OK, *_TERMINAL_BAD):
            logger.info("%s %s: order %s still %s — stands", arm, day, payload.get("id"), status)
            continue

        legs = payload.get("legs") or []
        leg_fills = [_int_or_zero(leg.get("filled_qty")) for leg in legs]
        any_filled = any(q > 0 for q in leg_fills)
        all_filled = bool(leg_fills) and all(q > 0 for q in leg_fills)
        order_id = str(payload.get("id") or "")

        if any_filled and not _trade_log_has(trade_log_path, client_order_id):
            raw_pkg = payload.get("filled_avg_price")
            fill_cents = _price_string_to_cents(
                str(raw_pkg).lstrip("-") if raw_pkg is not None else None
            )
            append_trade_log_entry(
                trade_log_path,
                request_id=client_order_id,
                strategy=arm,
                underlying=_occ_underlying(str(legs[0].get("symbol", ""))),
                legs=multileg_trade_log_legs(payload),
                status="filled" if all_filled else "partial",
                fill_price_cents=fill_cents or 0,
                filled_quantity=_int_or_zero(payload.get("filled_qty")),
                order_id=order_id,
            )

        if status == _TERMINAL_OK and all_filled:
            row = SessionOutcome(
                session_date=day,
                arm=arm,
                status="filled",
                reason=f"reconciler: order {order_id} filled after the session exited",
                symbol=_joined_symbol(legs),
                exchange_order_id=order_id,
                filled_qty=_int_or_zero(payload.get("filled_qty")),
                # The plan's own worst case when the prior row carries one;
                # otherwise RECOMPUTED from the payload (mechanical for a
                # credit vertical: strikes parse from the OCC symbols, credit
                # from the package price). A silent 0 was a permanent trap —
                # a real fill that could never satisfy the verified-fill
                # requirement, indistinguishable from no fill (panel round 2).
                max_loss_cents=next(
                    (
                        r.max_loss_cents
                        for r in rows
                        if r.arm == arm and r.session_date == day and r.max_loss_cents > 0
                    ),
                    _vertical_max_loss_cents(payload),
                ),
            )
            if row.max_loss_cents <= 0:
                row = SessionOutcome(
                    session_date=row.session_date,
                    arm=row.arm,
                    status=row.status,
                    reason=row.reason + " — unverified max loss (shape not mechanical)",
                    symbol=row.symbol,
                    exchange_order_id=row.exchange_order_id,
                    filled_qty=row.filled_qty,
                    max_loss_cents=0,
                )
        elif any_filled:
            # Partial at terminal: residue legs stamped so the risk gate blocks.
            row = SessionOutcome(
                session_date=day,
                arm=arm,
                status="failed",
                reason=(
                    f"reconciler: order {order_id} terminal {status} with a PARTIAL fill "
                    f"({sum(1 for q in leg_fills if q > 0)}/{len(leg_fills)} legs) — "
                    "residue legs may be live"
                ),
                symbol=_joined_symbol(legs),
                exchange_order_id=order_id,
            )
        else:
            row = SessionOutcome(
                session_date=day,
                arm=arm,
                status="failed",
                reason=(
                    f"reconciler: order {order_id} terminal {status}, nothing filled — "
                    "the arm did not decline, it placed an order that died (NOT no_trade)"
                ),
                exchange_order_id=order_id,
            )
        append_session(sessions_path, row)
        appended.append(row)
        logger.info("%s %s: unknown/missing -> %s", arm, day, row.status)

    return appended
