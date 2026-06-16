"""`/api/trading` pnl_history cap (Live "What's trading" flap fix).

`/api/trading` shipped each book's *full* pnl_history — ~6.4 MB for 17 books
(99.6% pnl_history, up to 10k minute-cadence samples each). The Live page
fetches this endpoint twice per load (bootStats + bootTraders), so the
transfer+parse occasionally overran the visual-audit's 2 s networkidle window,
leaving the `live-traders` widget body empty when the assertion sampled →
chronic intermittent ok→warn alerts (~21% of hourly audits). It is also real
user-facing latency on the Live page.

The endpoint only needs recent history: bootTraders reads `pnl_history[last]`
(age) and the portal day-P&L fallback (`computeDayPnlCents`) walks back to the
day-open boundary, rejecting samples >36 h stale. So we cap the shipped history
to the most recent samples while preserving the latest sample and ≥36 h of
coverage. Full curves come from the dedicated nav/curve endpoints.
"""

from __future__ import annotations

from sibyl.monitoring.ops_dashboard import (
    TRADING_PNL_HISTORY_CAP,
    _cap_trading_pnl_history,
)


def _history(n: int) -> list[dict]:
    """n ascending minute-cadence samples; equity encodes the index."""
    return [
        {"ts": f"2026-06-16T00:{i:02d}:00+00:00", "equity_cents": 1_000_000 + i} for i in range(n)
    ]


def test_caps_history_longer_than_cap_to_the_most_recent_samples():
    state = {"version": "crypto", "pnl_history": _history(5000)}
    [out] = _cap_trading_pnl_history([state], cap=2880)
    assert len(out["pnl_history"]) == 2880
    # Tail kept (most recent), oldest dropped.
    assert out["pnl_history"][-1]["equity_cents"] == 1_000_000 + 4999
    assert out["pnl_history"][0]["equity_cents"] == 1_000_000 + (5000 - 2880)


def test_latest_sample_always_preserved():
    # bootTraders renders the book's age from pnl_history[last]; capping must
    # never drop the most recent sample.
    hist = _history(10_000)
    [out] = _cap_trading_pnl_history([{"version": "nhl", "pnl_history": hist}], cap=2880)
    assert out["pnl_history"][-1] == hist[-1]
    assert out["pnl_history"][-1]["equity_cents"] == 1_000_000 + 9999


def test_history_at_or_below_cap_is_unchanged():
    hist = _history(64)  # equities_v7-style daily cadence: well under the cap
    [out] = _cap_trading_pnl_history([{"version": "equities_v7", "pnl_history": hist}], cap=2880)
    assert out["pnl_history"] == hist


def test_does_not_mutate_the_input_state():
    # read_paper_states() is cached; trimming must not corrupt the cached dict.
    state = {"version": "futures", "pnl_history": _history(5000)}
    _cap_trading_pnl_history([state], cap=2880)
    assert len(state["pnl_history"]) == 5000


def test_missing_empty_or_nonlist_history_passes_through_without_error():
    states = [
        {"version": "a"},  # no pnl_history key
        {"version": "b", "pnl_history": []},
        {"version": "c", "pnl_history": None},
    ]
    out = _cap_trading_pnl_history(states, cap=2880)
    assert [s["version"] for s in out] == ["a", "b", "c"]


def test_default_cap_covers_the_36h_day_pnl_boundary():
    # computeDayPnlCents rejects day-open samples >36 h stale; at the soak's
    # ~1-sample/minute cadence the cap must retain ≥36 h (2160 samples).
    assert TRADING_PNL_HISTORY_CAP >= 36 * 60
