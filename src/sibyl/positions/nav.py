"""Unified portfolio NAV — the single "what is the whole book worth" number.

The dashboard headline (topbar NAV / Day-P&L) and the Live-page equity curve used
to read per-paper-book ``pnl_history`` only. That had two failure modes the
2026-06-02 deep-dive caught:

  * It ignored every dollar of **live-broker** capital. Public / Alpaca / Kalshi
    cash and marked positions live in the positions ledger (``sibyl.positions``),
    not in the paper-book state files, so $98k of real reconciled equity never
    reached the headline.
  * The Live chart grabbed the *first* paper book with a non-empty history, which
    was a zero-fill book pinned flat at its $1,000 seed — a literal flat line.

This module computes one **total NAV** across both worlds and (via the
``portfolio_nav_history`` table, migration 035) persists it each reconcile cycle so
there's a real, growing equity curve.

    total NAV = Σ paper-book equity            (paper books own their positions)
              + Σ broker-paper cash + value    (BalancesLedger/PositionsLedger,
                                                 broker-paper: accounts)
              + Σ live-broker cash             (BalancesLedger, live: accounts)
              + Σ live marked position value   (PositionsLedger, live: accounts)

No double-counting: paper positions are inside the paper-book equity; broker-paper
and live positions are in the ledger under ``broker-paper:*`` / ``live:*``
accounts respectively, and a broker's cash row holds its cash, never its equity
(which already contains the positions: #2509 M3). Position value is side-signed:
a short leg is a liability (#2509 M2). Three realness tiers, not two (2026-07-17 review RC-1):
``broker-paper:`` is a *real broker connection* (e.g. Alpaca) holding
*simulated* money, and must never be folded into ``live_cash_cents`` /
``live_value_cents`` — those two fields mean **real capital only**. All money
in cents.
"""

from __future__ import annotations

import bisect
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

# NY-midnight in UTC. The books sample in UTC; the trading "day" rolls at
# 00:00 America/New_York ≈ 04:00 UTC (EDT). Matches portal.js computeDayPnlCents
# so the server- and client-side day boundaries agree.
_NY_MIDNIGHT_UTC_HOUR = 4
# A book whose most-recent pre-day-open sample is older than this can't witness
# today's movement — skip it rather than report all-time P&L as "today".
_DAY_PNL_STALENESS = timedelta(hours=36)


@dataclass
class NavSnapshot:
    """One unified portfolio valuation."""

    ts: datetime
    total_nav_cents: int
    paper_equity_cents: int
    broker_paper_cash_cents: int
    broker_paper_value_cents: int
    live_cash_cents: int
    live_value_cents: int
    live_unrealized_cents: int
    realized_pnl_cents: int
    paper_day_pnl_cents: int
    n_paper_books: int
    n_live_positions: int
    breakdown: dict[str, Any] = field(default_factory=dict)
    #: Paper books whose state could not be read (R1 fold-4 F2): the totals above
    #: leave them out, so the snapshot is PARTIAL and is never recorded.
    unreadable_books: list[str] = field(default_factory=list)

    @property
    def partial(self) -> bool:
        """Whether any paper book is missing from the totals (unreadable)."""
        return bool(self.unreadable_books)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["ts"] = self.ts.isoformat() if self.ts else None
        d["partial"] = self.partial
        return d


def _parse_ts(raw: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp; return None on anything unparseable."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except (ValueError, TypeError):
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _day_start(now: datetime) -> datetime:
    """Most-recent NY-midnight at or before ``now`` (in UTC)."""
    today = now.replace(hour=_NY_MIDNIGHT_UTC_HOUR, minute=0, second=0, microsecond=0)
    return today if now >= today else today - timedelta(days=1)


def paper_day_pnl_cents(paper_states: list[dict[str, Any]], *, now: datetime | None = None) -> int:
    """Sum of (equity-now − equity-at-day-open) across paper books.

    Port of ``portal.js::computeDayPnlCents`` so the headline matches whether the
    JS or the server computes it. Books with no day-open witness are skipped.
    """
    now = now or datetime.now(UTC)
    day_start = _day_start(now)
    total = 0
    for s in paper_states:
        hist = s.get("pnl_history") or []
        if not hist:
            continue
        now_eq = s.get("equity_cents")
        if now_eq is None:
            now_eq = hist[-1].get("equity_cents") or 0
        # Walk backwards for the most-recent sample at or before day_start.
        day_open_eq: int | None = None
        for h in reversed(hist):
            ts = _parse_ts(h.get("ts") or h.get("timestamp"))
            if ts is None:
                continue
            if ts <= day_start:
                if (day_start - ts) > _DAY_PNL_STALENESS:
                    day_open_eq = None  # stale — fall through to "skip"
                else:
                    day_open_eq = int(h.get("equity_cents") or 0)
                break
        if day_open_eq is not None:
            total += int(now_eq) - day_open_eq
            continue
        # No usable pre-day-open sample — book may have started intraday.
        for h in hist:
            ts = _parse_ts(h.get("ts") or h.get("timestamp"))
            if ts is not None and ts > day_start:
                total += int(now_eq) - int(h.get("equity_cents") or 0)
                break
    return total


def _live_aggregates() -> tuple[int, int, int, int, dict[str, Any], int, int]:
    """Read the ledgers for live-broker cash + marked position value.

    Returns ``(live_cash, live_value, live_unrealized, n_live_positions,
    breakdown, broker_paper_cash, broker_paper_value)``.

    Three realness tiers on ``account`` prefix: ``paper:`` (already inside
    paper-book equity — never read here), ``broker-paper:`` (a real broker
    connection holding SIMULATED money, e.g. Alpaca in paper mode), and
    ``live:`` (real capital). 2026-07-17 review RC-1: ``broker-paper:`` rows
    must land in their own tier, never in ``live_cash``/``live_value`` — Pulse
    renders those as "real capital", and folding broker-paper in overstated
    real money by 8.2x.

    Fail-soft: a DB error (e.g. unit tests with no PG) yields zeros so the
    paper-only path still works.
    """
    live_cash = 0
    live_value = 0
    live_unreal = 0
    n_live = 0
    broker_paper_cash = 0
    broker_paper_value = 0
    cash_by_account: dict[str, int] = {}
    value_by_account: dict[str, int] = {}
    broker_paper_cash_by_account: dict[str, int] = {}
    broker_paper_value_by_account: dict[str, int] = {}
    try:
        from sibyl.positions.balances import BalancesLedger

        for b in BalancesLedger().snapshot():
            if b.account.startswith("broker-paper:"):
                broker_paper_cash += b.cash_cents
                broker_paper_cash_by_account[b.account] = (
                    broker_paper_cash_by_account.get(b.account, 0) + b.cash_cents
                )
                continue
            if not b.account.startswith("live:"):
                continue
            live_cash += b.cash_cents
            cash_by_account[b.account] = cash_by_account.get(b.account, 0) + b.cash_cents
    except Exception as exc:  # noqa: BLE001 — fail-soft, NAV degrades to paper-only
        logger.debug("nav: balances ledger unavailable: %s", exc)
    try:
        from sibyl.positions.ledger import (
            PositionsLedger,
            position_unrealized_cents,
            position_value_cents,
        )

        for p in PositionsLedger().snapshot(open_only=True):
            if p.mark_cents is None:
                continue
            # Side-signed: a short leg is a liability (#2509).
            mv = position_value_cents(p.side, p.mark_cents, p.local_qty)
            if p.account.startswith("broker-paper:"):
                broker_paper_value += mv
                broker_paper_value_by_account[p.account] = (
                    broker_paper_value_by_account.get(p.account, 0) + mv
                )
                continue
            if not p.account.startswith("live:"):
                continue
            live_value += mv
            live_unreal += position_unrealized_cents(
                p.side, p.mark_cents, p.local_qty, p.local_basis_cents
            )
            n_live += 1
            value_by_account[p.account] = value_by_account.get(p.account, 0) + mv
    except Exception as exc:  # noqa: BLE001 — fail-soft
        logger.debug("nav: positions ledger unavailable: %s", exc)
    breakdown = {
        "live_cash": cash_by_account,
        "live_value": value_by_account,
        "broker_paper_cash": broker_paper_cash_by_account,
        "broker_paper_value": broker_paper_value_by_account,
    }
    return (
        live_cash,
        live_value,
        live_unreal,
        n_live,
        breakdown,
        broker_paper_cash,
        broker_paper_value,
    )


def compute_snapshot(
    paper_states: list[dict[str, Any]], *, now: datetime | None = None
) -> NavSnapshot:
    """Compute the unified NAV from paper books + the live ledgers."""
    now = now or datetime.now(UTC)
    paper_equity = 0
    realized = 0
    paper_by_book: dict[str, int] = {}
    unreadable: list[str] = []
    for s in paper_states:
        label = str(s.get("label") or s.get("version") or s.get("domain") or "?")
        if s.get("state_unreadable"):
            # R1 fold-4 F2: an unreadable book has no equity; it is named, never a 0.
            unreadable.append(label)
            continue
        eq = int(s.get("equity_cents") or 0)
        paper_equity += eq
        realized += int(s.get("realized_pnl_cents") or 0)
        paper_by_book[label] = paper_by_book.get(label, 0) + eq

    (
        live_cash,
        live_value,
        live_unreal,
        n_live,
        live_breakdown,
        broker_paper_cash,
        broker_paper_value,
    ) = _live_aggregates()
    breakdown: dict[str, Any] = {"paper": paper_by_book, **live_breakdown}

    total_nav = paper_equity + broker_paper_cash + broker_paper_value + live_cash + live_value
    return NavSnapshot(
        ts=now,
        total_nav_cents=total_nav,
        paper_equity_cents=paper_equity,
        broker_paper_cash_cents=broker_paper_cash,
        broker_paper_value_cents=broker_paper_value,
        live_cash_cents=live_cash,
        live_value_cents=live_value,
        live_unrealized_cents=live_unreal,
        realized_pnl_cents=realized,
        paper_day_pnl_cents=paper_day_pnl_cents(paper_states, now=now),
        n_paper_books=len(paper_states),
        n_live_positions=n_live,
        breakdown=breakdown,
        unreadable_books=unreadable,
    )


def reconstruct_curve(
    paper_states: list[dict[str, Any]],
    *,
    live_offset_cents: int = 0,
    window_h: int = 168,
    max_points: int = 300,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Aggregate per-book ``pnl_history`` into one total-equity curve.

    Used until ``portfolio_nav_history`` has enough persisted points to draw the
    curve itself — gives an immediate, *real* curve from the 7 days of paper
    history that already exist (instead of one flat book).

    Each book is sampled at its own cadence/offset, so we union all timestamps in
    the window and forward-fill each book's last-known equity at every point, then
    sum. Timestamps before a book's first sample back-fill with that book's first
    equity (the seed capital existed throughout — avoids fake step-ups as books
    "appear"). ``live_offset_cents`` is the current live cash + marked value, held
    constant (the ledger has no historical marks, so the live slice is a flat
    pedestal under the moving paper curve).
    """
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(hours=window_h)

    books: list[list[tuple[datetime, int]]] = []
    for s in paper_states:
        pts: list[tuple[datetime, int]] = []
        for h in s.get("pnl_history") or []:
            ts = _parse_ts(h.get("ts") or h.get("timestamp"))
            eq = h.get("equity_cents")
            if ts is None or eq is None:
                continue
            pts.append((ts, int(eq)))
        if pts:
            pts.sort(key=lambda p: p[0])
            books.append(pts)
    if not books:
        return []

    # Candidate x-axis = union of in-window sample timestamps.
    axis: set[datetime] = set()
    for pts in books:
        for ts, _ in pts:
            if ts >= cutoff:
                axis.add(ts)
    if not axis:  # window predates all data — fall back to the full union
        for pts in books:
            axis.update(ts for ts, _ in pts)
    ordered = sorted(axis)
    if len(ordered) > max_points:
        step = len(ordered) / max_points
        sampled = [ordered[int(i * step)] for i in range(max_points)]
        if sampled[-1] != ordered[-1]:
            sampled[-1] = ordered[-1]  # always pin the latest point
        ordered = sampled

    book_ts: list[list[datetime]] = [[p[0] for p in pts] for pts in books]
    curve: list[dict[str, Any]] = []
    for t in ordered:
        total = live_offset_cents
        for bi, pts in enumerate(books):
            idx = bisect.bisect_right(book_ts[bi], t) - 1
            total += pts[idx][1] if idx >= 0 else pts[0][1]
        curve.append({"ts": t.isoformat(), "nav_cents": total})
    return curve


# ── persistence (portfolio_nav_history) ────────────────────────────────────


def record_snapshot(snapshot: NavSnapshot) -> bool:
    """Append a NAV snapshot to ``portfolio_nav_history``. Fail-soft → bool.

    A PARTIAL snapshot (a paper book unreadable, R1 fold-4 F2) is never recorded:
    its total is short by that book's equity, and ``day_open_nav_cents`` would read
    the persisted shortfall as the day's loss. False, nothing written.
    """
    if snapshot.unreadable_books:
        logger.warning(
            "nav: partial snapshot not recorded (unreadable: %s)",
            ", ".join(snapshot.unreadable_books),
        )
        return False
    try:
        import json

        from sibyl.db import get_db

        with get_db().transaction() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO portfolio_nav_history
                    (ts, total_nav_cents, paper_equity_cents, live_cash_cents,
                     live_value_cents, live_unrealized_cents, realized_pnl_cents, breakdown)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                """,
                (
                    snapshot.ts,
                    snapshot.total_nav_cents,
                    snapshot.paper_equity_cents,
                    snapshot.live_cash_cents,
                    snapshot.live_value_cents,
                    snapshot.live_unrealized_cents,
                    snapshot.realized_pnl_cents,
                    json.dumps(snapshot.breakdown),
                ),
            )
        return True
    except Exception as exc:  # noqa: BLE001 — never break the reconcile cron
        logger.warning("nav: record_snapshot failed: %s", exc)
        return False


def history(*, window_h: int = 168, limit: int = 1000) -> list[dict[str, Any]]:
    """Read the persisted NAV curve, oldest-first, within ``window_h``."""
    try:
        from sibyl.db import get_db

        cutoff = datetime.now(UTC) - timedelta(hours=window_h)
        with get_db().transaction() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT ts, total_nav_cents, paper_equity_cents, live_cash_cents,
                       live_value_cents, live_unrealized_cents
                FROM portfolio_nav_history
                WHERE ts >= %s
                ORDER BY ts ASC
                LIMIT %s
                """,
                (cutoff, limit),
            )
            rows = cur.fetchall()
    except Exception as exc:  # noqa: BLE001 — fail-soft
        logger.debug("nav: history unavailable: %s", exc)
        return []
    return [
        {
            "ts": r[0].isoformat() if r[0] else None,
            "nav_cents": int(r[1]),
            "paper_equity_cents": int(r[2]),
            "live_cash_cents": int(r[3]),
            "live_value_cents": int(r[4]),
            "live_unrealized_cents": int(r[5]),
        }
        for r in rows
    ]


def day_open_nav_cents(*, now: datetime | None = None) -> int | None:
    """Persisted total NAV at the most-recent day-open (NY-midnight), or None.

    Lets the endpoint compute a *whole-book* Day-P&L (now − day-open) once history
    spans a day boundary, instead of the paper-only proxy.
    """
    now = now or datetime.now(UTC)
    day_start = _day_start(now)
    try:
        from sibyl.db import get_db

        with get_db().transaction() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT total_nav_cents FROM portfolio_nav_history
                WHERE ts <= %s AND ts >= %s
                ORDER BY ts DESC LIMIT 1
                """,
                (day_start, day_start - _DAY_PNL_STALENESS),
            )
            row = cur.fetchone()
    except Exception as exc:  # noqa: BLE001 — fail-soft
        logger.debug("nav: day_open lookup unavailable: %s", exc)
        return None
    return int(row[0]) if row else None
