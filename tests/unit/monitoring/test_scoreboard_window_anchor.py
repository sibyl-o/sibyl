"""Unit tests for the ADR-021 Phase-2 idempotent-series natural key (window_anchor).

The fix: ``model_performance_series``'s natural key carries ``window_anchor`` (=
MAX ``settled_at`` of the scored window) IN PLACE OF ``computed_at`` (migration
041). The longitudinal series must STILL grow one point per genuinely-new
settlement, but a replay/restart re-scoring the SAME settlement set must
``ON CONFLICT DO UPDATE`` the existing point rather than append a duplicate.

These cover, for BOTH the binary (NFL) and scalar/RPS (crypto) persist paths:

* ``window_anchor`` = max settled_at over the scored rows, and is DETERMINISTIC —
  two recomputes over the same settlement set produce the SAME anchor (so they
  collide on the natural key → upsert, not a second row).
* A recompute over a LARGER window (a new, later settlement) produces a DIFFERENT
  (larger) anchor → a NEW longitudinal point (the series is NOT collapsed).
* The persisted INSERT SQL is the idempotent ``ON CONFLICT ... DO UPDATE`` form
  and carries the ``window_anchor`` column + value.

The DB-level collision/upsert semantics (incl. the load-bearing
``NULLS NOT DISTINCT`` for the always-NULL ``regime_id``) are exercised against
real PG in ``tests/integration/settlement/test_scoreboard_pg.py`` +
``test_scoreboard_crypto_pg.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sibyl.monitoring.scoreboard import (
    _SCALAR_SERIES_INSERT,
    _SERIES_INSERT,
    ScoreboardConfig,
    ScoreboardSubscriber,
    compute_scalar_bracket_scoreboard,
    compute_scoreboard,
)

_T0 = datetime(2026, 6, 28, 12, 0, 0, tzinfo=UTC)


class _CapturingDb:
    """Records every ``execute(query, params)`` — for asserting the persisted SQL
    shape + params. The compute is pure; persistence is the only DB I/O here."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        self.calls.append((query, params or ()))

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:  # pragma: no cover - not used in these tests
        return []

    @property
    def series_call(self) -> tuple[str, tuple[Any, ...]]:
        hits = [c for c in self.calls if "model_performance_series" in c[0]]
        assert len(hits) == 1, f"expected exactly one series INSERT, got {len(hits)}"
        return hits[0]


# ── Binary (NFL) path ───────────────────────────────────────────────────────


def _binary_rows(settled_ats: list[datetime]) -> list[dict[str, Any]]:
    """Settled NFL ledger rows carrying ``settled_at`` (what _LEDGER_SELECT reads)."""
    fixture = [(0.7, 60, True, 400), (0.6, 55, True, 300), (0.4, 45, False, 100)]
    rows: list[dict[str, Any]] = []
    for (prob, market, outcome, pnl), sat in zip(fixture, settled_ats, strict=True):
        rows.append(
            {
                "predicted_prob": prob,
                "outcome": outcome,
                "side_known": True,
                "market_price_cents": market,
                "gross_pnl_cents": pnl,
                "cost_cents": None,
                "realized_pnl_cents": pnl,
                "settled_at": sat,
            }
        )
    return rows


def test_binary_window_anchor_is_max_settled_at_and_deterministic():
    cfg = ScoreboardConfig(bootstrap_n=50)
    sats = [_T0, _T0 + timedelta(hours=1), _T0 + timedelta(hours=2)]
    rows = _binary_rows(sats)

    r1 = compute_scoreboard(rows, model_id="nfl_v3", model_version=3, domain="nfl", config=cfg)
    r2 = compute_scoreboard(rows, model_id="nfl_v3", model_version=3, domain="nfl", config=cfg)

    # window_anchor = MAX settled_at of the scored window.
    assert r1.window_anchor == max(sats)
    # Two recomputes over the SAME settlement set → the SAME anchor (so they
    # collide on the natural key → upsert, never a second longitudinal point).
    assert r1.window_anchor == r2.window_anchor


def test_binary_new_settlement_advances_window_anchor():
    cfg = ScoreboardConfig(bootstrap_n=50)
    base_sats = [_T0, _T0 + timedelta(hours=1), _T0 + timedelta(hours=2)]
    r_before = compute_scoreboard(
        _binary_rows(base_sats), model_id="nfl_v3", model_version=3, domain="nfl", config=cfg
    )
    # A genuinely-new, LATER settlement enters the window → larger max(settled_at).
    later_sats = [_T0, _T0 + timedelta(hours=1), _T0 + timedelta(hours=5)]
    r_after = compute_scoreboard(
        _binary_rows(later_sats), model_id="nfl_v3", model_version=3, domain="nfl", config=cfg
    )
    # Different anchor ⇒ a NEW point (series grows, not collapsed to one row).
    assert r_after.window_anchor != r_before.window_anchor
    assert r_after.window_anchor > r_before.window_anchor


def test_binary_persist_uses_on_conflict_do_update_with_window_anchor():
    # SQL-shape: the binary INSERT is the idempotent upsert form + carries the col.
    assert "ON CONFLICT" in _SERIES_INSERT
    assert "DO UPDATE" in _SERIES_INSERT
    assert "DO NOTHING" not in _SERIES_INSERT
    assert "window_anchor" in _SERIES_INSERT

    cfg = ScoreboardConfig(bootstrap_n=50)
    sats = [_T0, _T0 + timedelta(hours=1), _T0 + timedelta(hours=2)]
    result = compute_scoreboard(
        _binary_rows(sats), model_id="nfl_v3", model_version=3, domain="nfl", config=cfg
    )
    db = _CapturingDb()
    sub = ScoreboardSubscriber(db=db, config=cfg)
    sub._persist_series(db, result)

    query, params = db.series_call
    assert "DO UPDATE" in query and "window_anchor" in query
    # The window_anchor value is threaded into the params (penultimate; computed_at last).
    assert result.window_anchor in params
    assert params[-2] == result.window_anchor
    assert params[-1] == result.computed_at


# ── Scalar / RPS (crypto) path ──────────────────────────────────────────────


def _scalar_rows(event_settled_at: dict[str, datetime]) -> list[dict[str, Any]]:
    """Settled scalar-bracket rows for one-or-more crypto events. Each event is a
    3-bracket partition (less/between/greater); ``between`` settles YES."""
    rows: list[dict[str, Any]] = []
    for eid, sat in event_settled_at.items():
        ladder = [
            (f"{eid}-B100", 0.2, "less", None, 100.0, False),
            (f"{eid}-B110", 0.5, "between", 100.0, 110.0, True),
            (f"{eid}-T110", 0.3, "greater", 110.0, None, False),
        ]
        for cid, prob, st, floor, cap, outcome in ladder:
            rows.append(
                {
                    "predicted_prob": prob,
                    "outcome": outcome,
                    "contract_id": cid,
                    "floor_strike": floor,
                    "cap_strike": cap,
                    "strike_type": st,
                    "predicted_at": _T0 - timedelta(hours=4),
                    "settled_at": sat,
                    "horizon_bucket": "1-4h",
                    "scalar_bracket_event_id": eid,
                }
            )
    return rows


def test_scalar_window_anchor_is_max_settled_at_and_deterministic():
    cfg = ScoreboardConfig(bootstrap_n=50)
    events = {"KXBTC-26JUN0508": _T0, "KXBTC-26JUN0512": _T0 + timedelta(hours=3)}
    rows = _scalar_rows(events)

    r1 = compute_scalar_bracket_scoreboard(
        rows, model_id="crypto_v16b", model_version=1, domain="crypto", config=cfg
    )
    r2 = compute_scalar_bracket_scoreboard(
        rows, model_id="crypto_v16b", model_version=1, domain="crypto", config=cfg
    )
    assert r1.n_events == 2
    assert r1.window_anchor == max(events.values())
    assert r1.window_anchor == r2.window_anchor


def test_scalar_new_event_advances_window_anchor():
    cfg = ScoreboardConfig(bootstrap_n=50)
    r_before = compute_scalar_bracket_scoreboard(
        _scalar_rows({"KXBTC-26JUN0508": _T0}),
        model_id="crypto_v16b",
        model_version=1,
        domain="crypto",
        config=cfg,
    )
    # A second event resolves LATER → larger max(settled_at).
    r_after = compute_scalar_bracket_scoreboard(
        _scalar_rows({"KXBTC-26JUN0508": _T0, "KXBTC-26JUN0512": _T0 + timedelta(hours=6)}),
        model_id="crypto_v16b",
        model_version=1,
        domain="crypto",
        config=cfg,
    )
    assert r_after.window_anchor > r_before.window_anchor


def test_scalar_persist_uses_on_conflict_do_update_with_window_anchor():
    assert "ON CONFLICT" in _SCALAR_SERIES_INSERT
    assert "DO UPDATE" in _SCALAR_SERIES_INSERT
    assert "DO NOTHING" not in _SCALAR_SERIES_INSERT
    assert "window_anchor" in _SCALAR_SERIES_INSERT

    cfg = ScoreboardConfig(bootstrap_n=50)
    events = {"KXBTC-26JUN0508": _T0, "KXBTC-26JUN0512": _T0 + timedelta(hours=3)}
    result = compute_scalar_bracket_scoreboard(
        _scalar_rows(events), model_id="crypto_v16b", model_version=1, domain="crypto", config=cfg
    )
    db = _CapturingDb()
    sub = ScoreboardSubscriber(db=db, config=cfg)
    sub._persist_scalar_series(db, result)

    query, params = db.series_call
    assert "DO UPDATE" in query and "window_anchor" in query
    assert result.window_anchor in params
    assert params[-2] == result.window_anchor
    assert params[-1] == result.computed_at


def test_window_anchor_none_when_no_settled_rows():
    # A pure-compute caller that omits settled_at (no persistence) → anchor None.
    cfg = ScoreboardConfig(bootstrap_n=20)
    rows = [
        {
            "predicted_prob": 0.7,
            "outcome": True,
            "side_known": True,
            "market_price_cents": 60,
            "gross_pnl_cents": 400,
            "cost_cents": None,
            "realized_pnl_cents": 400,
        }
    ]
    res = compute_scoreboard(rows, model_id="nfl_v3", model_version=3, domain="nfl", config=cfg)
    assert res.window_anchor is None
    # to_dict serialises None safely (no .isoformat() on None).
    assert res.to_dict()["window_anchor"] is None


def test_window_anchor_ignores_open_rows_in_scalar_window():
    # The scalar window pulls OPEN brackets (settled_at NULL) of incomplete events
    # too; the anchor must be the max over SETTLED rows only, never tripped to None.
    cfg = ScoreboardConfig(bootstrap_n=20)
    rows = _scalar_rows({"KXBTC-26JUN0508": _T0})
    # Append an open bracket of a still-unsettled event.
    rows.append(
        {
            "predicted_prob": 0.4,
            "outcome": None,
            "contract_id": "KXBTC-26JUN0516-B100",
            "floor_strike": None,
            "cap_strike": 100.0,
            "strike_type": "less",
            "predicted_at": _T0,
            "settled_at": None,  # open
            "horizon_bucket": "1-4h",
            "scalar_bracket_event_id": "KXBTC-26JUN0516",
        }
    )
    res = compute_scalar_bracket_scoreboard(
        rows, model_id="crypto_v16b", model_version=1, domain="crypto", config=cfg
    )
    assert res.window_anchor == _T0  # the only settled event's settlement
