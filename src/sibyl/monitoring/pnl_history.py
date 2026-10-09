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

__all__ = [
    "PNL_HISTORY_CAP",
    "covered_window_pnl_cents",
    "history_coverage",
    "relabel_history_coverage",
    "pnl_window_cents",
    "row_ts_epoch",
    "window_coverage",
]

#: ``PnLTracker`` keeps only this many ``pnl_history`` samples (``pnl_tracker.py``,
#: ``if len(self._pnl_history) > 10000``). A history AT the cap has dropped its oldest
#: samples, so it cannot answer for anything older than its first one (R1, #2516).
#: The tracker's literal is pinned to this by test; the cap itself is not changed here.
PNL_HISTORY_CAP = 10_000

_DAY_S = 86_400.0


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


def _first_sample(history: list[Any]) -> tuple[float, str] | None:
    """The earliest parseable sample: (epoch, its ts exactly as the file wrote it)."""
    best: tuple[float, str] | None = None
    for row in history:
        t = row_ts_epoch(row)
        if t is None:
            continue
        if best is None or t < best[0]:
            raw = row.get("ts") if row.get("ts") is not None else row.get("timestamp")
            shown = raw if isinstance(raw, str) else datetime.fromtimestamp(t, UTC).isoformat()
            best = (t, shown)
    return best


def window_coverage(history: list[Any], window_seconds: float, now_s: float) -> dict[str, Any]:
    """What a trailing ``window_seconds`` window over ``history`` can honestly cover.

    ``covered`` is False only when samples older than the first retained one were
    DROPPED (the history is at :data:`PNL_HISTORY_CAP`) and that first one is newer
    than the window's start. A book younger than the window is covered: its whole
    life is inside it. ``label`` states the real span ("6.9 d of 30"), or the window
    alone when the history reaches back over all of it.
    """
    window_d = f"{window_seconds / _DAY_S:g}"
    first = _first_sample(history)
    if first is None:
        return {
            "first_ts": None,
            "n_points": 0,
            "truncated": False,
            "covered": False,
            "span_s": None,
            "window_s": window_seconds,
            "label": f"no samples of {window_d} d",
        }
    first_s, first_ts = first
    cutoff = now_s - window_seconds
    truncated = len(history) >= PNL_HISTORY_CAP
    reaches_back = first_s <= cutoff
    span = now_s - first_s
    return {
        "first_ts": first_ts,
        "n_points": sum(
            1 for row in history if (t := row_ts_epoch(row)) is not None and t >= cutoff
        ),
        "truncated": truncated,
        "covered": reaches_back or not truncated,
        "span_s": round(span, 1),
        "window_s": window_seconds,
        "label": f"{window_d} d" if reaches_back else f"{span / _DAY_S:.1f} d of {window_d}",
    }


def covered_window_pnl_cents(
    history: list[Any],
    current_equity_cents: int,
    window_seconds: float,
    now_s: float,
) -> tuple[int | None, dict[str, Any]]:
    """:func:`pnl_window_cents` and its coverage; None when the window is uncovered
    (never the fallback to the first retained sample, which made Wk == Mo)."""
    coverage = window_coverage(history, window_seconds, now_s)
    if not coverage["covered"]:
        return None, coverage
    return pnl_window_cents(history, current_equity_cents, window_seconds, now_s), coverage


def history_coverage(history: list[Any], now_s: float) -> dict[str, Any]:
    """The span a metric over the WHOLE retained history (Max DD, Sharpe) covers."""
    first = _first_sample(history)
    n = sum(1 for row in history if row_ts_epoch(row) is not None)
    truncated = len(history) >= PNL_HISTORY_CAP
    if first is None:
        return {
            "first_ts": None,
            "first_s": None,
            "n_points": 0,
            "truncated": False,
            "span_s": None,
            "label": "no samples",
        }
    cov = {"first_ts": first[1], "first_s": first[0], "n_points": n, "truncated": truncated}
    return relabel_history_coverage(cov, now_s)


def relabel_history_coverage(coverage: dict[str, Any], now_s: float) -> dict[str, Any]:
    """Recompute a :func:`history_coverage`'s span and label at ``now_s``. The dashboard
    caches parsed state per file mtime, so a once-a-day ledger's span is re-derived
    at each read, never frozen at its first parse."""
    first_s = coverage.get("first_s")
    if first_s is None:
        return dict(coverage)
    span = now_s - float(first_s)
    label = f"{span / _DAY_S:.1f} d" + (
        ", older samples dropped" if coverage.get("truncated") else ""
    )
    return {**coverage, "span_s": round(span, 1), "label": label}
