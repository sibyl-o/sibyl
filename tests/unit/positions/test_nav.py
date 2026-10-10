"""Unit tests for the unified portfolio-NAV computation (sibyl.positions.nav).

Covers the three behaviours the 2026-06-02 dashboard deep-dive added:
  * total NAV folds paper equity + live cash + marked live value, no double count,
  * the equity curve aggregates *all* books (so one flat zero-fill book can't pin
    the headline to a flat line),
  * Day-P&L matches portal.js's NY-midnight definition.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sibyl.positions import nav


def _ts(dt: datetime) -> str:
    return dt.isoformat()


# ── paper_day_pnl_cents ─────────────────────────────────────────────────────


def test_day_pnl_now_minus_day_open() -> None:
    now = datetime(2026, 6, 2, 18, 0, tzinfo=UTC)  # after 04:00 → day_start today 04:00
    day_start = datetime(2026, 6, 2, 4, 0, tzinfo=UTC)
    states = [
        {
            "equity_cents": 101000,
            "pnl_history": [
                {"ts": _ts(day_start - timedelta(hours=1)), "equity_cents": 100000},
                {"ts": _ts(day_start + timedelta(hours=2)), "equity_cents": 100500},
            ],
        }
    ]
    # day-open sample is the one at day_start-1h (100000); now=101000 → +1000.
    assert nav.paper_day_pnl_cents(states, now=now) == 1000


def test_day_pnl_skips_stale_book() -> None:
    now = datetime(2026, 6, 2, 18, 0, tzinfo=UTC)
    states = [
        {
            "equity_cents": 200000,
            "pnl_history": [
                # only sample is 3 days before day_start → stale, can't witness today
                {"ts": _ts(datetime(2026, 5, 29, 0, 0, tzinfo=UTC)), "equity_cents": 100000},
            ],
        }
    ]
    assert nav.paper_day_pnl_cents(states, now=now) == 0


def test_day_pnl_intraday_start() -> None:
    now = datetime(2026, 6, 2, 18, 0, tzinfo=UTC)
    day_start = datetime(2026, 6, 2, 4, 0, tzinfo=UTC)
    states = [
        {
            "equity_cents": 100750,
            "pnl_history": [
                # all samples are after day_start → use first today-sample as open
                {"ts": _ts(day_start + timedelta(hours=1)), "equity_cents": 100000},
                {"ts": _ts(day_start + timedelta(hours=5)), "equity_cents": 100400},
            ],
        }
    ]
    assert nav.paper_day_pnl_cents(states, now=now) == 750


def test_day_pnl_per_book_sums_to_total() -> None:
    # The paper-trading endpoint computes each row's Day P&L as
    # paper_day_pnl_cents([s]) and sums them; that must equal the canonical
    # whole-list total so the per-book column and the summary headline agree
    # (and both agree with the Live page, which calls paper_day_pnl_cents(states)).
    now = datetime(2026, 6, 2, 18, 0, tzinfo=UTC)
    day_start = datetime(2026, 6, 2, 4, 0, tzinfo=UTC)
    states = [
        {
            "equity_cents": 101000,
            "pnl_history": [
                {"ts": _ts(day_start - timedelta(hours=1)), "equity_cents": 100000},
            ],
        },
        {
            "equity_cents": 99250,
            "pnl_history": [
                {"ts": _ts(day_start - timedelta(hours=2)), "equity_cents": 100000},
            ],
        },
        # A stale book contributes 0 to both the per-book sum and the total.
        {
            "equity_cents": 200000,
            "pnl_history": [
                {"ts": _ts(datetime(2026, 5, 29, tzinfo=UTC)), "equity_cents": 100000},
            ],
        },
    ]
    per_book = sum(nav.paper_day_pnl_cents([s], now=now) for s in states)
    total = nav.paper_day_pnl_cents(states, now=now)
    assert per_book == total == 250  # +1000 - 750 + 0


# ── reconstruct_curve ───────────────────────────────────────────────────────


def test_curve_is_not_flat_when_one_book_moves() -> None:
    """A flat zero-fill book + a moving book must yield a MOVING total curve."""
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    base = now - timedelta(hours=10)
    flat = {
        "pnl_history": [
            {"ts": _ts(base + timedelta(hours=h)), "equity_cents": 100000} for h in range(10)
        ]
    }
    mover = {
        "pnl_history": [
            {"ts": _ts(base + timedelta(hours=h)), "equity_cents": 100000 + h * 1000}
            for h in range(10)
        ]
    }
    curve = nav.reconstruct_curve([flat, mover], window_h=24, now=now)
    navs = [p["nav_cents"] for p in curve]
    assert len(navs) >= 2
    assert min(navs) != max(navs)  # not a flat line
    # last point = 100000 (flat) + 109000 (mover at h=9) = 209000
    assert navs[-1] == 209000


def test_curve_includes_live_offset_as_pedestal() -> None:
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    base = now - timedelta(hours=3)
    book = {
        "pnl_history": [
            {"ts": _ts(base), "equity_cents": 50000},
            {"ts": _ts(base + timedelta(hours=1)), "equity_cents": 51000},
        ]
    }
    curve = nav.reconstruct_curve([book], live_offset_cents=900000, window_h=24, now=now)
    # every point carries the constant live pedestal on top of paper equity
    assert curve[0]["nav_cents"] == 950000
    assert curve[-1]["nav_cents"] == 951000


def test_curve_backfills_before_first_sample() -> None:
    """A point before a book's first sample uses that book's first equity, not 0."""
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    early = {"pnl_history": [{"ts": _ts(now - timedelta(hours=5)), "equity_cents": 100000}]}
    late = {"pnl_history": [{"ts": _ts(now - timedelta(hours=1)), "equity_cents": 30000}]}
    curve = nav.reconstruct_curve([early, late], window_h=24, now=now)
    # The earliest axis point predates `late`'s only sample → back-fill 30000,
    # so the total never shows a fake step-up when `late` "appears".
    assert curve[0]["nav_cents"] == 130000


def test_curve_empty_when_no_history() -> None:
    assert nav.reconstruct_curve([{"pnl_history": []}], now=datetime(2026, 6, 2, tzinfo=UTC)) == []


def test_curve_downsamples_to_max_points() -> None:
    now = datetime(2026, 6, 2, 12, 0, tzinfo=UTC)
    base = now - timedelta(hours=20)
    book = {
        "pnl_history": [
            {"ts": _ts(base + timedelta(minutes=m)), "equity_cents": 100000 + m}
            for m in range(1000)
        ]
    }
    curve = nav.reconstruct_curve([book], window_h=48, max_points=50, now=now)
    assert len(curve) <= 50
    # latest point is always pinned
    assert curve[-1]["nav_cents"] == 100000 + 999


# ── compute_snapshot ────────────────────────────────────────────────────────


def test_compute_snapshot_paper_only(monkeypatch) -> None:
    """With no live ledgers reachable, total NAV == Σ paper equity."""
    monkeypatch.setattr(nav, "_live_aggregates", lambda: (0, 0, 0, 0, {}, 0, 0))
    states = [
        {
            "label": "crypto",
            "equity_cents": 975858,
            "realized_pnl_cents": -24142,
            "pnl_history": [],
        },
        {"label": "nhl", "equity_cents": 96629, "realized_pnl_cents": -2307, "pnl_history": []},
    ]
    snap = nav.compute_snapshot(states, now=datetime(2026, 6, 2, 12, 0, tzinfo=UTC))
    assert snap.paper_equity_cents == 975858 + 96629
    assert snap.total_nav_cents == 975858 + 96629
    assert snap.realized_pnl_cents == -24142 + -2307
    assert snap.n_paper_books == 2


def test_compute_snapshot_folds_live_without_double_count(monkeypatch) -> None:
    """Total NAV = paper equity + live cash + marked live value (live: only)."""

    class FakeBalances:
        def snapshot(self):
            return [
                SimpleNamespace(account="live:kalshi", cash_cents=22333),
                SimpleNamespace(account="live:equities-alpaca", cash_cents=9846749),
                # a paper account must NOT be folded — it's already in paper equity
                SimpleNamespace(account="paper:crypto", cash_cents=500000),
            ]

    class FakePositions:
        def snapshot(self, *, open_only=True):
            return [
                # live, marked → counts
                SimpleNamespace(
                    account="live:public",
                    side="BUY",
                    mark_cents=11594,
                    local_qty=11,
                    local_basis_cents=93500,
                ),
                # live, unmarked → skipped
                SimpleNamespace(
                    account="live:public",
                    side="BUY",
                    mark_cents=None,
                    local_qty=3,
                    local_basis_cents=98994,
                ),
                # paper, marked → skipped (already in paper equity)
                SimpleNamespace(
                    account="paper:crypto",
                    side="BUY",
                    mark_cents=50,
                    local_qty=10,
                    local_basis_cents=400,
                ),
            ]

    monkeypatch.setattr("sibyl.positions.balances.BalancesLedger", FakeBalances)
    monkeypatch.setattr("sibyl.positions.ledger.PositionsLedger", FakePositions)

    states = [{"label": "crypto", "equity_cents": 1000000, "pnl_history": []}]
    snap = nav.compute_snapshot(states, now=datetime(2026, 6, 2, 12, 0, tzinfo=UTC))

    live_cash = 22333 + 9846749  # paper:crypto cash excluded
    live_value = 11594 * 11  # only the marked live:public row
    assert snap.live_cash_cents == live_cash
    assert snap.live_value_cents == live_value
    assert snap.live_unrealized_cents == 11594 * 11 - 93500
    assert snap.n_live_positions == 1
    assert snap.total_nav_cents == 1000000 + live_cash + live_value


# ── three realness tiers (2026-07-17, Task 6) ──────────────────────────────
#
# Task 5 made AlpacaReconciler write broker-paper:equities-alpaca instead of
# live:equities-alpaca when the broker is in paper mode. Before this file's
# changes, _live_aggregates's `live:` prefix test simply dropped those rows
# (they don't start with "live:"), so broker-paper money vanished from
# total_nav_cents entirely instead of being counted as real. These tests pin
# the three-tier split: paper: (already inside paper_equity_cents, not read
# here) / broker-paper: (a real broker connection holding SIMULATED money) /
# live: (real capital) — folded, not blended, and total_nav_cents unchanged.


def test_broker_paper_is_not_live(monkeypatch) -> None:
    """broker-paper: must never land in live_cash_cents.

    2026-07-17 review RC-1: real capital was $23,745.72 of a $980,738.18
    book; the 'live' bucket carried $171,028.01 of Alpaca paper.
    """

    class FakeBalances:
        def snapshot(self):
            return [
                SimpleNamespace(account="live:kalshi", cash_cents=0),
                SimpleNamespace(account="broker-paper:equities-alpaca", cash_cents=9_972_877),
                SimpleNamespace(account="live:public", cash_cents=2_374_572),
            ]

    class FakePositions:
        def snapshot(self, *, open_only=True):
            return []

    monkeypatch.setattr("sibyl.positions.balances.BalancesLedger", FakeBalances)
    monkeypatch.setattr("sibyl.positions.ledger.PositionsLedger", FakePositions)

    snap = nav.compute_snapshot([], now=datetime(2026, 6, 2, 12, 0, tzinfo=UTC))
    out = snap.to_dict()

    assert out["live_cash_cents"] == 2_374_572
    assert out["broker_paper_cash_cents"] == 9_972_877
    assert out["breakdown"]["broker_paper_cash"] == {"broker-paper:equities-alpaca": 9_972_877}
    assert "broker-paper:equities-alpaca" not in out["breakdown"]["live_cash"]


def test_broker_paper_value_is_not_live_value(monkeypatch) -> None:
    """The positions/value fold gets the identical three-tier split."""

    class FakeBalances:
        def snapshot(self):
            return []

    class FakePositions:
        def snapshot(self, *, open_only=True):
            return [
                # broker-paper, marked → its own tier, not live_value.
                SimpleNamespace(
                    account="broker-paper:equities-alpaca",
                    side="BUY",
                    mark_cents=5000,
                    local_qty=20,
                    local_basis_cents=95000,
                ),
                # live, marked → real capital.
                SimpleNamespace(
                    account="live:public",
                    side="BUY",
                    mark_cents=11594,
                    local_qty=11,
                    local_basis_cents=93500,
                ),
            ]

    monkeypatch.setattr("sibyl.positions.balances.BalancesLedger", FakeBalances)
    monkeypatch.setattr("sibyl.positions.ledger.PositionsLedger", FakePositions)

    snap = nav.compute_snapshot([], now=datetime(2026, 6, 2, 12, 0, tzinfo=UTC))
    out = snap.to_dict()

    assert out["live_value_cents"] == 11594 * 11
    assert out["broker_paper_value_cents"] == 5000 * 20
    assert out["breakdown"]["broker_paper_value"] == {"broker-paper:equities-alpaca": 5000 * 20}
    assert "broker-paper:equities-alpaca" not in out["breakdown"]["live_value"]


def test_total_nav_unchanged_by_tiering(monkeypatch) -> None:
    """Re-tiering re-partitions the book across paper/broker-paper/live; it
    must not change total_nav_cents — the whole-book size."""

    class FakeBalances:
        def snapshot(self):
            return [
                SimpleNamespace(account="live:kalshi", cash_cents=22333),
                SimpleNamespace(account="live:public", cash_cents=2_351_239),
                SimpleNamespace(account="broker-paper:equities-alpaca", cash_cents=9_972_877),
                # a paper account must NOT be folded — it's already in paper equity.
                SimpleNamespace(account="paper:crypto", cash_cents=500000),
            ]

    class FakePositions:
        def snapshot(self, *, open_only=True):
            return [
                SimpleNamespace(
                    account="live:public",
                    side="BUY",
                    mark_cents=11594,
                    local_qty=11,
                    local_basis_cents=93500,
                ),
                SimpleNamespace(
                    account="broker-paper:equities-alpaca",
                    side="BUY",
                    mark_cents=5000,
                    local_qty=20,
                    local_basis_cents=95000,
                ),
                # paper, marked → skipped (already in paper equity).
                SimpleNamespace(
                    account="paper:crypto",
                    side="BUY",
                    mark_cents=50,
                    local_qty=10,
                    local_basis_cents=400,
                ),
            ]

    monkeypatch.setattr("sibyl.positions.balances.BalancesLedger", FakeBalances)
    monkeypatch.setattr("sibyl.positions.ledger.PositionsLedger", FakePositions)

    states = [{"label": "crypto", "equity_cents": 1000000, "pnl_history": []}]
    snap = nav.compute_snapshot(states, now=datetime(2026, 6, 2, 12, 0, tzinfo=UTC))
    out = snap.to_dict()

    assert out["total_nav_cents"] == (
        out["paper_equity_cents"]
        + out["broker_paper_cash_cents"]
        + out["broker_paper_value_cents"]
        + out["live_cash_cents"]
        + out["live_value_cents"]
    )
    # And the re-partitioned total must equal the SAME book size the
    # pre-Task-6 (paper + live-only) formula would have summed had
    # broker-paper still been counted as live.
    assert out["total_nav_cents"] == 1000000 + (22333 + 2_351_239 + 9_972_877) + (
        11594 * 11 + 5000 * 20
    )
