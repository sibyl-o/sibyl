"""Canonical helpers for reading ``pnl_history`` snapshot rows.

``PnLTracker.save_checkpoint`` (``monitoring/pnl_tracker.py``) appends one
row per checkpoint::

    {"ts": datetime.now(UTC).isoformat(), "equity_cents": <int>}

The ``ts`` is therefore an **ISO-8601 string**, not an epoch float. Three
separate readers (the portal P&L card, ``sibyl paper status``, the risk
page) historically each re-implemented the parse, and two of them used
``float(row["ts"])`` — which raises ``ValueError`` on every ISO string and,
because the parse was wrapped in ``except (TypeError, ValueError): continue``,
silently skipped *every* row. The day/week/month P&L windows then fell back
to the oldest snapshot, collapsing all three windows to the all-time figure
(audit ``docs/audits/2026-05-30-paper-pnl-source-of-truth.md`` CRITICAL-1).

This module is the single source of truth for that parse + the window
computation so the readers cannot re-drift. New readers MUST use these
helpers rather than re-parsing ``ts`` inline.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

__all__ = ["row_ts_epoch", "pnl_window_cents"]


def row_ts_epoch(row: Any) -> float | None:
    """Parse a ``pnl_history`` row's timestamp to epoch seconds.

    Tolerates every shape the field has worn:

    * ISO-8601 strings (the current writer format), with or without a
      trailing ``Z`` and with or without an explicit timezone.
    * Numeric epoch seconds (legacy/defensive — a future writer or an
      already-numeric row).
    * A ``timestamp`` alias key (used by some equities snapshots).

    Returns ``None`` when the row is not a dict or the timestamp cannot be
    parsed, so callers can ``continue`` past it.
    """
    if not isinstance(row, dict):
        return None
    raw = row.get("ts")
    if raw is None:
        raw = row.get("timestamp")
    if raw is None:
        return None

    # Numeric epoch — accept directly (covers legacy float rows).
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)

    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        # A bare numeric string ("1717000000" / "1717000000.0").
        try:
            return float(s)
        except ValueError:
            pass
        # ISO-8601 — normalise the trailing Z that fromisoformat rejects
        # on older Pythons, and assume UTC when tz-naive.
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()

    return None


def pnl_window_cents(
    history: list[Any],
    current_equity_cents: int,
    window_seconds: float,
    now_s: float,
) -> int:
    """Realized+unrealized P&L over a trailing window, in cents.

    The window P&L is ``current_equity - reference_equity`` where the
    reference is the equity at the newest snapshot *older* than the window
    cutoff. When the entire history is inside the window (a freshly-started
    book), the oldest snapshot is used as the reference so the window
    reflects the book's full lifetime rather than reporting 0.

    Mirrors the long-standing window semantics; the only behavioural change
    vs the historical inline copies is that the ISO ``ts`` now parses
    correctly via :func:`row_ts_epoch` instead of being silently dropped.
    """
    if not history:
        return 0
    cutoff = now_s - window_seconds
    ref_equity: int | None = None
    for row in history:
        ts = row_ts_epoch(row)
        if ts is None:
            continue
        if ts <= cutoff:
            # rows are in chronological order; keep the newest pre-cutoff
            try:
                ref_equity = int(row.get("equity_cents") or 0)
            except (TypeError, ValueError):
                continue
    if ref_equity is None:
        first = history[0]
        ref_equity = int(first.get("equity_cents") or 0) if isinstance(first, dict) else 0
    return current_equity_cents - ref_equity
