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

import math
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

__all__ = [
    "FUTURE_SKEW_S",
    "PNL_HISTORY_CAP",
    "covered_window_pnl_cents",
    "history_coverage",
    "relabel_history_coverage",
    "pnl_window_cents",
    "row_ts_epoch",
    "row_ts_iso",
    "state_window_pnl_cents",
    "window_coverage",
]

#: ``PnLTracker`` keeps only this many ``pnl_history`` samples (``pnl_tracker.py``,
#: ``if len(self._pnl_history) > 10000``). A history AT the cap has dropped its oldest
#: samples, so it cannot answer for anything older than its first one (R1, #2516).
#: The tracker's literal is pinned to this by test; the cap itself is not changed here.
PNL_HISTORY_CAP = 10_000

_DAY_S = 86_400.0

#: The epochs a datetime can show, a day inside its own range at each end (R1 fold-2).
#: A numeric ts outside them is unparseable: an epoch-MILLISECOND ts (1760436000000
#: reads as the year 57755), and NaN or an infinity, which fail both comparisons.
_MIN_EPOCH_S = datetime(1, 1, 2, tzinfo=UTC).timestamp()
_MAX_EPOCH_S = datetime(9999, 12, 30, tzinfo=UTC).timestamp()

#: How far past ``now`` a newest sample may lie and still be read as written now (R1
#: fold-3, F5). Every writer stamps ``datetime.now(UTC)`` on the dashboard's own host;
#: a sample later than this is dated ahead, and its window covers nothing.
FUTURE_SKEW_S = 300.0


def _epoch(value: float) -> float | None:
    """A numeric ts as epoch seconds, or None when no datetime can show it."""
    try:
        t = float(value)
    except OverflowError:  # an int past float's range
        return None
    return t if _MIN_EPOCH_S <= t <= _MAX_EPOCH_S else None


def row_ts_epoch(row: Any) -> float | None:
    """Parse a ``pnl_history`` row's timestamp to epoch seconds.

    Tolerates every shape the field has worn:

    * ISO-8601 strings (the current writer format), with or without a
      trailing ``Z`` and with or without an explicit timezone.
    * Numeric epoch seconds (legacy/defensive — a future writer or an
      already-numeric row).
    * A ``timestamp`` alias key (used by some equities snapshots).

    Returns ``None`` when the row is not a dict or the timestamp cannot be
    parsed, so callers can ``continue`` past it. A ts no datetime can show is
    unparseable, numeric (epoch milliseconds, NaN, an infinity; R1 fold-2) or ISO
    ("9999-12-31T23:59:59+00:00"; fold-3): one such row once raised out of every
    reader of the book's state, the kill-switch list included.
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
        return _epoch(raw)

    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        # A bare numeric string ("1717000000" / "1717000000.0").
        try:
            t = float(s)
        except ValueError:
            pass
        else:
            return _epoch(t)
        # ISO-8601 — normalise the trailing Z that fromisoformat rejects
        # on older Pythons, and assume UTC when tz-naive.
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        # Bounded as a numeric ts is (fold-3): a weekday book's newest sample at
        # 9999-12-31 parsed here, and its NYSE civil day + 1 overflowed downstream.
        return _epoch(dt.timestamp())

    return None


def row_ts_iso(row: Any) -> str | None:
    """A row's ts as :func:`row_ts_epoch` reads it, shown as a UTC ISO date; None when
    it does not parse. What a client is sent (R1 fold-3): the raw value is never shipped
    or re-parsed (``fromisoformat`` read an epoch-ms ts as the naive date 1792-01-01, a
    tz-naive ISO is read in the browser's own zone, and a 401-digit int fails orjson)."""
    t = row_ts_epoch(row)
    return None if t is None else datetime.fromtimestamp(t, UTC).isoformat()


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


def _sample_bounds(history: list[Any]) -> tuple[tuple[float, str], tuple[float, str]] | None:
    """The earliest and the newest parseable samples, each as (epoch, its ts exactly
    as the file wrote it); None when no row parses. Only the two chosen rows are
    formatted, and :func:`row_ts_epoch` admits only epochs a datetime can show, numeric
    and ISO alike (fold-3; at fold-2 an ISO ts was unbounded), so no row raises here
    (R1 fold-2), and the weekday writer rule can take the NYSE day of either."""
    first: tuple[float, dict[str, Any]] | None = None
    last: tuple[float, dict[str, Any]] | None = None
    for row in history:
        t = row_ts_epoch(row)
        if t is None:
            continue
        if first is None or t < first[0]:
            first = (t, row)
        if last is None or t > last[0]:
            last = (t, row)
    if first is None or last is None:
        return None
    return (first[0], _shown(*first)), (last[0], _shown(*last))


def _shown(t: float, row: dict[str, Any]) -> str:
    """A sample's ts exactly as the file wrote it, or a numeric one as a date."""
    raw = row.get("ts") if row.get("ts") is not None else row.get("timestamp")
    return raw if isinstance(raw, str) else datetime.fromtimestamp(t, UTC).isoformat()


def _days(seconds: float) -> str:
    return f"{seconds / _DAY_S:.1f} d"


def _days_short(seconds: float) -> str:
    """A span SHORT of its window, floored to a tenth of a day (R1 fold-2): rounded,
    6.97 d of a 7 d window read "7.0 d of 7" on a window it does not cover."""
    return f"{math.floor(seconds / (_DAY_S / 10)) / 10:.1f} d"


def _ago(seconds: float) -> str:
    """How long ago the data ended: hours under a day (a continuous book stops at an
    hour), days beyond."""
    return f"{seconds / 3_600.0:.1f} h" if seconds < _DAY_S else _days(seconds)


def window_coverage(
    history: list[Any],
    window_seconds: float,
    now_s: float,
    *,
    writer_stopped: Callable[[float], bool],
) -> dict[str, Any]:
    """What a trailing ``window_seconds`` window over ``history`` can honestly cover.

    Both edges are checked (R1 fold-1). The LEFT: samples older than the first retained
    one were DROPPED (the history is at :data:`PNL_HISTORY_CAP`) and that first one is
    newer than the window's start; a book younger than the window is covered, its whole
    life is inside it. A history of exactly the cap reads as dropped: after the
    tracker's first drop its length stays at the cap, and a never-dropped one is there
    for one sample. The RIGHT: the newest sample must lie inside the window, and the
    history's writer must not have stopped (``writer_stopped(newest_epoch)``, the book's
    own cadence, :func:`sibyl.monitoring.books.writer_stopped`); a dead book's data
    ends long before ``now``, and its window value would be P&L over stale days.

    ``label`` states the real span: the window alone when the data covers all of it
    ("30 d"), the data's own span, floored to a tenth, when it starts inside the window
    ("6.9 d of 30"; fold-2: rounded, 6.97 d read "7.0 d of 7"), or
    where the data ends ("data ends 35.0 d ago"). ``whole_window`` is True only for
    the first. A newest sample dated more than :data:`FUTURE_SKEW_S` past ``now``
    covers nothing ("data dated 26746.1 d ahead", fold-3 F5): its span is no span,
    and its writer can never read as stopped.
    """
    window_d = f"{window_seconds / _DAY_S:g}"
    bounds = _sample_bounds(history)
    if bounds is None:
        return {
            "first_ts": None,
            "last_ts": None,
            "n_points": 0,
            "truncated": False,
            "covered": False,
            "whole_window": False,
            "span_s": None,
            "window_s": window_seconds,
            "label": f"no samples of {window_d} d",
        }
    (first_s, first_ts), (last_s, last_ts) = bounds
    cutoff = now_s - window_seconds
    truncated = len(history) >= PNL_HISTORY_CAP
    reaches_back = first_s <= cutoff
    ahead = last_s > now_s + FUTURE_SKEW_S
    ends = ahead or last_s < cutoff or writer_stopped(last_s)
    span = last_s - first_s
    if ahead:
        label = f"data dated {_ago(last_s - now_s)} ahead"
    elif ends:
        label = f"data ends {_ago(now_s - last_s)} ago"
    elif reaches_back:
        label = f"{window_d} d"
    else:
        label = f"{_days_short(span)} of {window_d}"
    return {
        "first_ts": first_ts,
        "last_ts": last_ts,
        "n_points": sum(
            1 for row in history if (t := row_ts_epoch(row)) is not None and t >= cutoff
        ),
        "truncated": truncated,
        "covered": not ends and (reaches_back or not truncated),
        "whole_window": not ends and reaches_back,
        "span_s": round(span, 1),
        "window_s": window_seconds,
        "label": label,
    }


def covered_window_pnl_cents(
    history: list[Any],
    current_equity_cents: int,
    window_seconds: float,
    now_s: float,
    *,
    writer_stopped: Callable[[float], bool],
) -> tuple[int | None, dict[str, Any]]:
    """:func:`pnl_window_cents` and its coverage; None when the window is uncovered
    (never the fallback to the first retained sample, which made Wk == Mo, and never
    a stopped book's frozen equity read as a covered 0)."""
    coverage = window_coverage(history, window_seconds, now_s, writer_stopped=writer_stopped)
    if not coverage["covered"]:
        return None, coverage
    return pnl_window_cents(history, current_equity_cents, window_seconds, now_s), coverage


def state_window_pnl_cents(
    state: dict[str, Any], window_seconds: float, now_s: float
) -> tuple[int | None, dict[str, Any]]:
    """A book's Wk / Mo from its parsed state (``DashboardDataReader.read_paper_states``):
    :func:`covered_window_pnl_cents` over its WHOLE series (a value ledger's
    ``full_series``, whose ``pnl_history`` is the 64-point sparkline; a tracker's
    ``pnl_history``), its writer judged by the book's own ``cadence``
    (:func:`sibyl.monitoring.books.writer_stopped`). The one rule for the portal's
    paper_trading row and ``sibyl paper status`` (R1 fold-2: the CLI ran the uncovered
    window on the sparkline, so a capped book read Wk == Mo)."""
    from sibyl.monitoring.books import CONTINUOUS, writer_stopped

    history = state.get("full_series") or state.get("pnl_history") or []
    cadence = state.get("cadence") or CONTINUOUS
    now_dt = datetime.fromtimestamp(now_s, UTC)
    return covered_window_pnl_cents(
        history,
        int(state.get("equity_cents") or 0),
        window_seconds,
        now_s,
        writer_stopped=lambda last: writer_stopped(cadence, last, now_dt),
    )


def history_coverage(history: list[Any]) -> dict[str, Any]:
    """The span a metric over the WHOLE retained history (Max DD, Sharpe) covers: the
    data's own, first sample to last. Whether the data has stopped depends on ``now``
    and the book's cadence, so :func:`relabel_history_coverage` adds it at each read."""
    bounds = _sample_bounds(history)
    n = sum(1 for row in history if row_ts_epoch(row) is not None)
    truncated = len(history) >= PNL_HISTORY_CAP
    if bounds is None:
        return {
            "first_ts": None,
            "first_s": None,
            "last_ts": None,
            "last_s": None,
            "n_points": 0,
            "truncated": False,
            "span_s": None,
            "label": "no samples",
        }
    (first_s, first_ts), (last_s, last_ts) = bounds
    span = last_s - first_s
    return {
        "first_ts": first_ts,
        "first_s": first_s,
        "last_ts": last_ts,
        "last_s": last_s,
        "n_points": n,
        "truncated": truncated,
        "span_s": round(span, 1),
        "label": _days(span) + (", older samples dropped" if truncated else ""),
    }


def relabel_history_coverage(
    coverage: dict[str, Any],
    now_s: float,
    *,
    writer_stopped: Callable[[float], bool],
) -> dict[str, Any]:
    """A :func:`history_coverage` with where its data ends, at ``now_s``. The dashboard
    caches parsed state per file mtime, so whether a book has stopped writing is
    re-derived at each read, never frozen at its first parse."""
    last_s = coverage.get("last_s")
    if last_s is None or coverage.get("span_s") is None:
        return dict(coverage)
    label = _days(float(coverage["span_s"])) + (
        ", older samples dropped" if coverage.get("truncated") else ""
    )
    stopped = writer_stopped(float(last_s))
    if stopped:
        label += f", data ends {_ago(now_s - float(last_s))} ago"
    return {**coverage, "stopped": stopped, "label": label}
