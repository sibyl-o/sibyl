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
from sibyl.trading.sleeves.producer import (
    SessionOutcome,
    append_session,
    load_sessions,
)

logger = logging.getLogger(__name__)

_TERMINAL_OK = "filled"
_TERMINAL_BAD = frozenset({"canceled", "cancelled", "rejected", "expired", "done_for_day"})

# How many calendar days before today are checked for MISSING rows (the
# crash-gap sweep). Unknown rows are checked regardless of age.
_MISSING_LOOKBACK_DAYS = 3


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
    if not path.exists():
        return False
    return f'"{request_id}"' in path.read_text()


async def reconcile_sessions(
    broker: Any,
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
            row = SessionOutcome(
                session_date=day,
                arm=arm,
                status="failed",
                reason=(
                    f"reconciler: broker has no record of {client_order_id} — a "
                    "day-old 404 is a settled answer, not index lag"
                ),
            )
            append_session(sessions_path, row)
            appended.append(row)
            logger.info("%s %s: unknown -> failed (no record)", arm, day)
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
                # The worst case from the prior row when one exists — the plan's
                # own number; a first-row (crash gap) fill carries 0 and is
                # deliberately NOT a verified fill until a human sizes it.
                max_loss_cents=next(
                    (
                        r.max_loss_cents
                        for r in rows
                        if r.arm == arm and r.session_date == day and r.max_loss_cents > 0
                    ),
                    0,
                ),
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
