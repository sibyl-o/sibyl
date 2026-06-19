"""Generalized paper-book dormancy detector.

``heartbeat_watcher`` only checks that a paper trader's *process* is alive (the
heartbeat file's mtime). A book that writes a fresh ``pnl_history`` point every cycle
while placing zero fills stays GREEN forever — the Festina trap, but for every
``LiveTrader`` paper book (the audit found futures/futures-commodity/weather/NHL/MLB
all frozen at exact dollar amounts, invisible to every monitor).

This reads a book's ``pnl_history`` equity series and flags a book whose equity has
not moved over a recent window: a *frozen* book is placing no filling trades even
though it looks alive. Pure + side-effect-free so the CLI wrapper stays fail-open.

Equity, not fills, is the signal: it needs no log parsing, works for every book shape,
and a book that fills but nets zero is genuinely flat (not a concern), while a book
that should be trading and isn't shows a dead-flat equity line.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass(frozen=True)
class BookHealth:
    book: str
    points_in_window: int
    distinct_equity: int
    last_equity_cents: int | None
    frozen: bool
    reason: str


def _equity_series_since(pnl_history: Sequence[object], *, since: datetime) -> list[int]:
    """Equity_cents values whose timestamp is at/after ``since`` (chronological)."""
    out: list[int] = []
    for point in pnl_history:
        if not isinstance(point, Mapping):
            continue
        ts_raw = point.get("ts")
        eq = point.get("equity_cents")
        if ts_raw is None or eq is None:
            continue
        try:
            ts = datetime.fromisoformat(str(ts_raw))
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        if ts >= since:
            try:
                out.append(int(eq))
            except (TypeError, ValueError):
                continue
    return out


def assess_book_health(
    book: str,
    pnl_history: Sequence[object],
    *,
    now: datetime,
    window_days: float = 3.0,
    min_points: int = 10,
    min_distinct: int = 2,
) -> BookHealth:
    """Flag a book whose equity is dead-flat over the recent window.

    ``frozen`` is True when the window holds at least ``min_points`` equity samples but
    fewer than ``min_distinct`` distinct values — i.e. the book is alive (writing
    heartbeats) but its equity hasn't moved. Below ``min_points`` we return not-frozen
    with an "insufficient data" reason: a just-started book hasn't had time to move.
    """
    since = now - timedelta(days=window_days)
    series = _equity_series_since(pnl_history, since=since)
    n = len(series)
    distinct = len(set(series))
    last = series[-1] if series else None

    if n < min_points:
        return BookHealth(book, n, distinct, last, False, f"insufficient data ({n} pts)")

    frozen = distinct < min_distinct
    if frozen:
        flat = last if last is not None else 0
        reason = (
            f"FROZEN: {n} equity points over {window_days:g}d but {distinct} distinct "
            f"value(s) (flat at {flat / 100:.2f})"
        )
    else:
        reason = f"ok: {distinct} distinct equity values over {window_days:g}d"
    return BookHealth(book, n, distinct, last, frozen, reason)


def book_name_from_state_path(filename: str) -> str:
    """``paper_futures_commodity_state.json`` → ``futures_commodity``."""
    name = filename
    for prefix in ("paper_",):
        if name.startswith(prefix):
            name = name[len(prefix) :]
    for suffix in ("_state.json", ".json"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return name
