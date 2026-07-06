"""Observe-only paper-loop trade-starvation tripwire.

An options paper loop (dx-paper-alpaca, 2026-07 incident) silently placed ZERO
orders for DAYS: it 403-looped on insufficient buying power, which eventually
tripped a KillSwitch and halted the book — and nothing detected the dry
stretch, because the heartbeat stayed fresh (the process was alive, just
producing nothing) and the process-watchdog only counts restarts. This module
makes that shape LOUDLY OBSERVABLE without ever touching the order path.

Design (mirrors ``feature_starvation.py``'s observe-only, fail-soft shape):
- Detection is over a caller-supplied window of per-cycle summary records, not
  the live trading state — this module is PURE and reads nothing itself. The
  caller (a CLI check, a periodic probe, a dashboard route) is responsible for
  assembling ``cycles: list[dict]`` from whatever the real store turns out to
  be — the dx-paper checkpoint only persists cumulative counters
  (``cycle_count``/``total_orders``, see ``dx_paper_health.py`` for that
  cross-poll degenerate-output check), not a rolling per-cycle log; today the
  richer per-cycle detail (``errors``) only exists in the systemd journal. No
  gmk path is hard-coded here on purpose — journal-scraping is a caller
  concern, kept out of this pure module so it stays trivially testable.
- Each cycle record is expected to look like
  ``{"orders_placed": int, "signals_generated": int, "errors": list[str]}``.
  Two independent starvation signatures over the trailing ``min_cycles``
  window:
    (a) zero orders placed across the whole window — the loop is alive but
        producing nothing (the CSP-degenerate shape, generalized to any
        options/equities paper loop);
    (b) a large fraction of cycles carry a hard-stop-looking error (an
        insufficient-funds/buying-power message, a KillSwitch ``KILLED``
        marker, or a broker ``AUTH_FAILED``) — the loop is stuck retrying a
        condition it cannot recover from on its own.
- Fail-soft, total, and NEVER raises: this is explicitly NOT on the order
  path. Any malformed input (not a list, ``None``, unparseable per-cycle
  fields) degrades to ``StarvationVerdict(starved=False, reason="indeterminate")``
  rather than raising — an indeterminate verdict must never look like a
  healthy one to a human skimming ``reason``, but it also must never crash a
  caller.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Substrings (case-insensitive) marking a cycle's error list as a hard-stop
# signature rather than an ordinary transient miss: a 403 insufficient-
# buying-power loop, a KillSwitch trip, or a broker auth failure. Any single
# match counts the cycle as "bad" for the insufficient-funds-loop check.
_HARD_STOP_MARKERS: tuple[str, ...] = (
    "insufficient",
    "buying_power",
    "buying power",
    "403",
    "killed",
    "auth_failed",
)


@dataclass(frozen=True)
class StarvationVerdict:
    """A classified trade-starvation observation over a cycle window.

    ``n_cycles`` is the size of the window actually examined (``min_cycles``
    once there is enough history; the full supplied length while there is
    not). ``last_order_cycle`` is the index (into the caller's ``cycles``
    list) of the most recent cycle with ``orders_placed > 0``, or ``None`` if
    no cycle in the supplied history ever placed an order. ``orders_in_window``
    is the total ``orders_placed`` summed over the examined window.
    """

    starved: bool
    reason: str
    n_cycles: int
    last_order_cycle: int | None
    orders_in_window: int


def _safe_orders_placed(cycle: object) -> int:
    """Best-effort ``orders_placed`` extraction; 0 on anything malformed."""
    try:
        if not isinstance(cycle, dict):
            return 0
        val = cycle.get("orders_placed", 0)
        if val is None:
            return 0
        return int(val)
    except (TypeError, ValueError):
        return 0


def _safe_errors(cycle: object) -> list[str]:
    """Best-effort ``errors`` extraction; ``[]`` on anything malformed."""
    if not isinstance(cycle, dict):
        return []
    errs = cycle.get("errors")
    if not isinstance(errs, list):
        return []
    return [e for e in errs if isinstance(e, str)]


def _is_hard_stop_error(err: str) -> bool:
    """True iff ``err`` looks like an insufficient-funds/KILLED/AUTH_FAILED marker."""
    low = err.lower()
    return any(marker in low for marker in _HARD_STOP_MARKERS)


def _last_order_index(cycles: Sequence[object]) -> int | None:
    """Index of the most recent cycle with ``orders_placed > 0``, else ``None``."""
    for idx in range(len(cycles) - 1, -1, -1):
        if _safe_orders_placed(cycles[idx]) > 0:
            return idx
    return None


def check_trade_starvation(
    cycles: list[dict],
    *,
    min_cycles: int = 30,
    insufficient_funds_frac: float = 0.5,
) -> StarvationVerdict:
    """Classify a paper-loop cycle history as healthy or starved.

    Pure, observe-only, fail-soft: NEVER raises. The caller supplies
    ``cycles`` (oldest-first); each element is expected to be a dict with
    ``orders_placed`` (int), ``signals_generated`` (int, unused today but
    accepted for forward compatibility), and ``errors`` (list[str]).

    Logic (evaluated over the trailing ``min_cycles`` records):
      - fewer than ``min_cycles`` records supplied -> not enough history to
        judge -> ``starved=False, reason="insufficient_history"``.
      - zero total ``orders_placed`` across the window -> the loop is alive
        but placing nothing -> ``starved=True, reason="no_orders_in_N_cycles"``.
      - else, if the fraction of cycles whose ``errors`` contain a hard-stop
        marker (insufficient-funds / ``KILLED`` / ``AUTH_FAILED``) is
        ``>= insufficient_funds_frac`` -> the loop is stuck retrying a fault
        it cannot self-heal -> ``starved=True, reason="insufficient_funds_loop"``.
      - else -> ``starved=False, reason="healthy"``.

    Malformed input (``cycles`` not a list, ``None``, or per-cycle fields that
    can't be coerced) degrades to
    ``StarvationVerdict(False, "indeterminate", 0, None, 0)`` rather than
    raising — this is explicitly NOT on the order path.
    """
    try:
        if not isinstance(cycles, list):
            return StarvationVerdict(False, "indeterminate", 0, None, 0)

        n_total = len(cycles)
        last_order_idx = _last_order_index(cycles)

        if n_total < min_cycles:
            orders_total = sum(_safe_orders_placed(c) for c in cycles)
            return StarvationVerdict(
                False, "insufficient_history", n_total, last_order_idx, orders_total
            )

        window = cycles[-min_cycles:]
        orders_in_window = sum(_safe_orders_placed(c) for c in window)

        if orders_in_window == 0:
            return StarvationVerdict(
                True,
                f"no_orders_in_{min_cycles}_cycles",
                min_cycles,
                last_order_idx,
                0,
            )

        bad_cycles = sum(1 for c in window if any(_is_hard_stop_error(e) for e in _safe_errors(c)))
        if (bad_cycles / min_cycles) >= insufficient_funds_frac:
            return StarvationVerdict(
                True,
                "insufficient_funds_loop",
                min_cycles,
                last_order_idx,
                orders_in_window,
            )

        return StarvationVerdict(False, "healthy", min_cycles, last_order_idx, orders_in_window)
    except Exception:  # noqa: BLE001 — fail-soft; this must never raise into a caller
        logger.debug("check_trade_starvation failed", exc_info=True)
        return StarvationVerdict(False, "indeterminate", 0, None, 0)
