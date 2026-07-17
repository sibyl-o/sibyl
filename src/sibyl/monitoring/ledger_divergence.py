"""Observe-only client↔tracker position-divergence tripwire (issue #1268 item 3).

Defense-in-depth for the sweep-fill *flip* class. The 2026-07-11 incident (#1267)
tripped the crypto paper book's drawdown kill switch at a phantom 13.72% because
resting-order sweep fills were discarded between ``PaperMarketClient`` and
``PnLTracker`` — the client held a position the tracker never saw. #1267 closed
that *known* gap at the source (sweep fills now mirror through the tracker);
this catches ANY *future* silent client↔tracker gap regardless of code path, at
each cycle, BEFORE it compounds into a mark-to-market cliff on the next restart.

Pure comparison (``compute_position_divergences``) + a fail-soft driver
(``LiveTrader._check_position_divergence``). This is **observe-only**: it emits a
structured WARNING (rate-limited, journal-surfaced) and NOTHING else — it never
gates a trade, mutates a store, or sits on the risk path. Same discipline as
``monitoring/feature_starvation.py``. (Escalating the warning to the
``positions_reconcile_drift`` ops webhook is a thin follow-up — the signal is the
log line; the issue #1268 wording "warning + webhook" is satisfied observ-ably by
the WARNING today, with the webhook deferred to avoid coupling LiveTrader to a
notifier on the hot path.)
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

# The reasons a contract's client-side and tracker-side views can disagree.
MISSING_IN_TRACKER = "missing_in_tracker"  # client holds it, tracker doesn't (the #1267 flip class)
MISSING_IN_CLIENT = "missing_in_client"  # tracker holds it, client doesn't
QUANTITY_MISMATCH = "quantity_mismatch"  # both hold it, different quantities
SIDE_MISMATCH = "side_mismatch"  # both hold it, opposite sides (a flip)


@dataclass(frozen=True)
class PositionDivergence:
    """One contract on which the client's and tracker's position views disagree.

    ``*_side`` is the normalized lowercase side string ("yes"/"no"/"buy"/"sell")
    or None when that source doesn't hold the contract. Quantities are contract
    counts (0 where absent). ``reason`` is one of the module constants above.
    """

    contract_id: str
    client_side: str | None
    client_quantity: int
    tracker_side: str | None
    tracker_quantity: int
    reason: str


def _norm_side(side: Any) -> str | None:
    """Normalize a Side enum / string / None to a lowercase token, else None."""
    if side is None:
        return None
    value = getattr(side, "value", side)  # Side enum → its .value; str passes through
    text = str(value).strip().lower()
    return text or None


def _open_position_map(
    positions: Iterable[Any],
) -> dict[str, tuple[str | None, int]]:
    """(contract_id → (side, quantity)) for OPEN client positions (quantity > 0).

    Skips rows without a contract_id or with a non-positive quantity — a closed
    position is not a divergence. Later rows for the same contract_id overwrite
    earlier ones (a well-formed book holds one open side per binary contract)."""
    out: dict[str, tuple[str | None, int]] = {}
    for p in positions:
        cid = getattr(p, "contract_id", None)
        if not cid:
            continue
        try:
            qty = int(getattr(p, "quantity", 0) or 0)
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        out[str(cid)] = (_norm_side(getattr(p, "side", None)), qty)
    return out


def compute_position_divergences(
    client_positions: Iterable[Any],
    tracker_positions: Mapping[str, Any],
) -> list[PositionDivergence]:
    """Per-contract disagreement between the client's and tracker's OPEN positions.

    ``client_positions``: iterable of objects with ``.contract_id``, ``.side``,
    ``.quantity`` (e.g. ``MarketClient.get_positions()``).
    ``tracker_positions``: mapping ``contract_id -> state`` where ``state`` has
    ``.side`` and ``.quantity`` (e.g. ``PnLTracker._positions``).

    Only OPEN positions (quantity > 0) on either side are compared — a contract
    both sides consider closed is not a divergence. Returns a list sorted by
    contract_id (deterministic); empty means the books agree. Pure and total:
    never raises on a malformed row (it is skipped), never mutates its inputs.
    """
    client = _open_position_map(client_positions)
    tracker: dict[str, tuple[str | None, int]] = {}
    for cid, state in tracker_positions.items():
        try:
            qty = int(getattr(state, "quantity", 0) or 0)
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        tracker[str(cid)] = (_norm_side(getattr(state, "side", None)), qty)

    divergences: list[PositionDivergence] = []
    for cid in sorted(set(client) | set(tracker)):
        c_side, c_qty = client.get(cid, (None, 0))
        t_side, t_qty = tracker.get(cid, (None, 0))
        if cid not in tracker:
            reason = MISSING_IN_TRACKER
        elif cid not in client:
            reason = MISSING_IN_CLIENT
        elif c_side != t_side:
            reason = SIDE_MISMATCH
        elif c_qty != t_qty:
            reason = QUANTITY_MISMATCH
        else:
            continue  # agree — no divergence
        divergences.append(
            PositionDivergence(
                contract_id=cid,
                client_side=c_side,
                client_quantity=c_qty,
                tracker_side=t_side,
                tracker_quantity=t_qty,
                reason=reason,
            )
        )
    return divergences


def summarize_divergences(divergences: list[PositionDivergence]) -> str:
    """One-line operator summary (counts by reason + a few example contracts)."""
    if not divergences:
        return "no client↔tracker position divergence"
    by_reason: dict[str, int] = {}
    for d in divergences:
        by_reason[d.reason] = by_reason.get(d.reason, 0) + 1
    counts = ", ".join(f"{r}={n}" for r, n in sorted(by_reason.items()))
    examples = ", ".join(
        f"{d.contract_id}(client {d.client_side}:{d.client_quantity} vs "
        f"tracker {d.tracker_side}:{d.tracker_quantity})"
        for d in divergences[:3]
    )
    return f"{len(divergences)} contract(s) diverge [{counts}]; e.g. {examples}"
