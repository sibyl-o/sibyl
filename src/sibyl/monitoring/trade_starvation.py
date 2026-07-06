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
  Three signatures over the trailing ``min_cycles`` window, checked in this
  ORDER (the hard-stop check runs FIRST so a genuine incident — which may
  carry ``signals_generated: 0`` — is never masked by a quiet-market
  classification; see (b)/(c)):
    (a) a large fraction of cycles carry a hard-stop-looking error (a
        "buying power"/"buying_power" phrase, an ``auth_failed`` marker, or a
        bare HTTP ``403`` token) — the loop is stuck retrying a condition it
        cannot recover from on its own;
    (b) zero orders placed but nonzero signals generated across the window —
        the loop is alive, scoring, but nothing is landing (real starvation,
        the CSP-degenerate shape generalized to any options/equities paper
        loop);
    (c) zero orders AND zero signals — legitimately quiet market (nothing to
        trade), NOT starved.
- Fail-soft, total, and NEVER raises: this is explicitly NOT on the order
  path. Any malformed input (not a list, ``None``, unparseable per-cycle
  fields) degrades to ``StarvationVerdict(starved=False, reason="indeterminate")``
  rather than raising — an indeterminate verdict must never look like a
  healthy one to a human skimming ``reason``, but it also must never crash a
  caller.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# Phrase/token markers (case-insensitive) marking a cycle's error list as a
# hard-stop signature rather than an ordinary transient miss: a 403
# insufficient-buying-power loop or a broker auth failure. Deliberately
# narrow — bare "insufficient", bare "403", and bare "killed" are NOT markers
# here: they are common substrings of benign log lines (e.g. "insufficient
# market data", a stray "403" in an unrelated payload, or a KillSwitch trip
# for an unrelated reason like daily-loss/drawdown) and produced false
# positives when used as loose substrings. Any single match counts the cycle
# as "bad" for the hard-stop-loop check.
_HARD_STOP_MARKERS: tuple[str, ...] = (
    "buying power",
    "buying_power",
    "auth_failed",
)
# A bare HTTP 403 status token, word-bounded so it doesn't fire on "40310000"
# or other numeric substrings that merely contain "403".
_HARD_STOP_TOKEN_RE = re.compile(r"\b403\b")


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


def _safe_signals(cycle: object) -> int:
    """Best-effort ``signals_generated`` extraction; 0 on anything malformed."""
    try:
        if not isinstance(cycle, dict):
            return 0
        val = cycle.get("signals_generated", 0)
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
    """True iff ``err`` looks like an insufficient-buying-power/AUTH_FAILED marker."""
    low = str(err).lower()
    return any(m in low for m in _HARD_STOP_MARKERS) or bool(_HARD_STOP_TOKEN_RE.search(low))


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
    ``orders_placed`` (int), ``signals_generated`` (int), and ``errors``
    (list[str]).

    Logic (evaluated over the trailing ``min_cycles`` records, IN THIS ORDER):
      - fewer than ``min_cycles`` records supplied -> not enough history to
        judge -> ``starved=False, reason="insufficient_history"``.
      - if the fraction of cycles whose ``errors`` contain a hard-stop marker
        (a "buying power" phrase, ``auth_failed``, or a bare ``403`` token) is
        ``>= insufficient_funds_frac`` -> the loop is stuck retrying a fault
        it cannot self-heal -> ``starved=True, reason="insufficient_funds_loop"``.
        Checked FIRST, before the orders/signals checks below, so a genuine
        hard-stop incident (which may show ``signals_generated: 0``) is never
        misclassified as a merely-quiet market.
      - else, zero ``orders_placed`` but nonzero ``signals_generated`` across
        the window -> the loop is alive and scoring but nothing is landing ->
        ``starved=True, reason="no_orders_despite_signals"``.
      - else, zero ``orders_placed`` and zero ``signals_generated`` -> nothing
        to trade -> ``starved=False, reason="quiet_market"``.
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
        signals_in_window = sum(_safe_signals(c) for c in window)

        bad_cycles = sum(1 for c in window if any(_is_hard_stop_error(e) for e in _safe_errors(c)))
        if (bad_cycles / min_cycles) >= insufficient_funds_frac:
            return StarvationVerdict(
                True,
                "insufficient_funds_loop",
                min_cycles,
                last_order_idx,
                orders_in_window,
            )

        if orders_in_window == 0 and signals_in_window > 0:
            return StarvationVerdict(
                True,
                "no_orders_despite_signals",
                min_cycles,
                last_order_idx,
                0,
            )

        if orders_in_window == 0:
            return StarvationVerdict(
                False,
                "quiet_market",
                min_cycles,
                last_order_idx,
                0,
            )

        return StarvationVerdict(False, "healthy", min_cycles, last_order_idx, orders_in_window)
    except Exception:  # noqa: BLE001 — fail-soft; this must never raise into a caller
        logger.debug("check_trade_starvation failed", exc_info=True)
        return StarvationVerdict(False, "indeterminate", 0, None, 0)
