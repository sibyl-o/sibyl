"""tests/unit/trading/basis/test_planner.py — pure cash-and-carry planner matrix.

Every arithmetic constant asserted below was hand-derived from the Task-2 math
and cross-checked against the live functions (see the module-level comments on
each scenario). The planner is pure: no I/O, no clock — ``as_of`` is injected.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from sibyl.trading.basis.config import load_basis_config
from sibyl.trading.basis.planner import (
    BasisAction,
    BasisOrder,
    BasisPosition,
    BasisQuote,
    plan_basis_orders,
)

CONFIG = load_basis_config()
AS_OF = date(2026, 7, 3)
TS = datetime(2026, 7, 3, 12, 0, tzinfo=UTC)

# Anchor spot used across scenarios (BRR-tracked, mid == BRR ⇒ gate passes).
SPOT = 6_200_000
BRR = 6_200_000
TBILL = 500.0  # DTB3 in bps; entry threshold = 500 + 150 buffer = 650
SIGMA = 0.02  # → im_fraction == 0.25 floor → financing drag == 162.5 bps


def _q(
    root: str,
    dte: int,
    *,
    futures_bid: int,
    futures_ask: int,
    spot_bid: int = SPOT,
    spot_ask: int = SPOT,
    open_interest: int | None = None,
    prior: int | None = None,
) -> BasisQuote:
    return BasisQuote(
        root=root,
        expiry=AS_OF + timedelta(days=dte),
        futures_bid_cents=futures_bid,
        futures_ask_cents=futures_ask,
        quote_ts=TS,
        spot_bid_cents=spot_bid,
        spot_ask_cents=spot_ask,
        open_interest=open_interest,
        prior_settlement_cents=prior,
    )


def _pos(root: str, dte: int, contracts: int = 3) -> BasisPosition:
    return BasisPosition(
        root=root,
        expiry=AS_OF + timedelta(days=dte),
        contracts=contracts,
        spot_qty_coin=contracts * CONFIG.contracts[root].contract_size_coin,
        entry_futures_cents=6_300_000,
        entry_spot_cents=SPOT,
        entry_gross_basis_bps=1500.0,
        opened_at_iso="2026-06-01T12:00:00+00:00",
    )


def _plan(
    quotes: list[BasisQuote],
    positions: dict[str, BasisPosition] | None = None,
    *,
    brr: dict[str, int | None] | None = None,
    sigma: dict[str, float] | None = None,
    tbill_bps: float = TBILL,
    sleeve_cash: int = 10_000_000,
    dd: float = 0.0,
    as_of: date = AS_OF,
) -> list[BasisOrder]:
    positions = positions or {}
    roots = {q.root for q in quotes} | set(positions)
    if brr is None:
        brr = {r: BRR for r in roots}
    if sigma is None:
        sigma = {r: SIGMA for r in roots}
    return plan_basis_orders(
        quotes,
        positions,
        CONFIG,
        tbill_bps=tbill_bps,
        brr_by_root=brr,
        sigma_daily_by_root=sigma,
        sleeve_cash_cents=sleeve_cash,
        observed_dd_pct=dd,
        as_of=as_of,
    )


def _one(orders: list[BasisOrder]) -> BasisOrder:
    assert len(orders) == 1, f"expected exactly one order, got {orders}"
    return orders[0]


# ---------------------------------------------------------------------------
# ENTRY (unheld roots)
# ---------------------------------------------------------------------------


class TestEntry:
    def test_opens_on_rich_contango(self) -> None:
        # dte30, fb 6.40M vs spot 6.20M → net ≈ 3072.5 bps ≫ 650 buffer.
        o = _one(_plan([_q("MBT", 30, futures_bid=6_400_000, futures_ask=6_401_000)]))
        assert o.action is BasisAction.OPEN
        assert o.root == "MBT"
        assert o.expiry == AS_OF + timedelta(days=30)
        assert o.contracts == 5  # budget 5.00M ÷ need 0.94M = 5
        assert o.roll_to_expiry is None

    def test_refuses_below_buffer(self) -> None:
        # dte30, fb 6.27M → net ≈ 520 bps: positive carry, but < 650 buffer.
        o = _one(_plan([_q("MBT", 30, futures_bid=6_270_000, futures_ask=6_271_000)]))
        assert o.action is BasisAction.SKIP
        assert "carry_below_buffer" in o.reason

    def test_refuses_on_brr_gap(self) -> None:
        # spot mid 6.20M vs BRR 6.00M ≈ 333 bps ≫ 20 bps gate.
        o = _one(
            _plan(
                [_q("MBT", 30, futures_bid=6_400_000, futures_ask=6_401_000)],
                brr={"MBT": 6_000_000},
            )
        )
        assert o.action is BasisAction.SKIP
        assert "brr_tracking_gate" in o.reason

    def test_brr_gate_boundary_exact(self) -> None:
        # gate: reject when |mid-brr|*10_000 > 20*brr. threshold Δ = 12_400.
        at = _one(
            _plan(
                [
                    _q(
                        "MBT",
                        30,
                        futures_bid=6_600_000,
                        futures_ask=6_601_000,
                        spot_bid=6_212_400,
                        spot_ask=6_212_400,
                    )
                ],
                brr={"MBT": 6_200_000},
            )
        )
        assert at.action is BasisAction.OPEN  # Δ == threshold → passes (not >)
        over = _one(
            _plan(
                [
                    _q(
                        "MBT",
                        30,
                        futures_bid=6_600_000,
                        futures_ask=6_601_000,
                        spot_bid=6_212_402,
                        spot_ask=6_212_402,
                    )
                ],
                brr={"MBT": 6_200_000},
            )
        )
        assert over.action is BasisAction.SKIP
        assert "brr_tracking_gate" in over.reason

    def test_refuses_on_missing_brr(self) -> None:
        o = _one(
            _plan(
                [_q("MBT", 30, futures_bid=6_400_000, futures_ask=6_401_000)],
                brr={"MBT": None},
            )
        )
        assert o.action is BasisAction.SKIP
        assert "brr_gate_closed" in o.reason

    def test_expiry_selection_prefers_longer_when_fees_dominate(self) -> None:
        # near dte7 gross 2018 bps (grosser) but net -1107 (fees amortize hard);
        # far dte90 gross 1099 bps but net +706 → planner must pick the FAR.
        near = _q("MBT", 7, futures_bid=6_224_000, futures_ask=6_225_000)
        far = _q("MBT", 90, futures_bid=6_368_000, futures_ask=6_369_000)
        o = _one(_plan([near, far]))
        assert o.action is BasisAction.OPEN
        assert o.expiry == AS_OF + timedelta(days=90)  # the longer one

    def test_near_alone_would_be_rejected(self) -> None:
        # proves the selection above is load-bearing: the near expiry on its own
        # fails the buffer (net -1107 < 650).
        o = _one(_plan([_q("MBT", 7, futures_bid=6_224_000, futures_ask=6_225_000)]))
        assert o.action is BasisAction.SKIP
        assert "carry_below_buffer" in o.reason

    def test_dd_stop_blocks_open(self) -> None:
        o = _one(
            _plan(
                [_q("MBT", 30, futures_bid=6_400_000, futures_ask=6_401_000)],
                dd=7.0,  # == dd_stop_entries_pct
            )
        )
        assert o.action is BasisAction.SKIP
        assert "dd_stop_entries" in o.reason

    def test_backwardation_rejected_below_buffer(self) -> None:
        # futures below spot → gross negative → net far below buffer.
        o = _one(_plan([_q("MBT", 30, futures_bid=6_100_000, futures_ask=6_101_000)]))
        assert o.action is BasisAction.SKIP
        assert "carry_below_buffer" in o.reason


# ---------------------------------------------------------------------------
# SIZING
# ---------------------------------------------------------------------------


class TestSizing:
    def test_sizing_respects_budget_and_cash_whole_contracts(self) -> None:
        # per-contract need 0.94M; sleeve cash 2.00M caps at 2 contracts.
        o = _one(
            _plan(
                [_q("MBT", 30, futures_bid=6_400_000, futures_ask=6_401_000)],
                sleeve_cash=2_000_000,
            )
        )
        assert o.action is BasisAction.OPEN
        assert o.contracts == 2
        assert isinstance(o.contracts, int)

    def test_budget_exhausted_skips(self) -> None:
        o = _one(
            _plan(
                [_q("MBT", 30, futures_bid=6_400_000, futures_ask=6_401_000)],
                sleeve_cash=500_000,  # < 0.94M per-contract need
            )
        )
        assert o.action is BasisAction.SKIP
        assert "budget_exhausted" in o.reason


# ---------------------------------------------------------------------------
# HELD positions: HOLD / CLOSE / ROLL
# ---------------------------------------------------------------------------


class TestHeld:
    def test_missing_quote_holds(self) -> None:
        o = _one(_plan([], positions={"MBT": _pos("MBT", 30)}))
        assert o.action is BasisAction.HOLD
        assert "no_quote_data" in o.reason

    def test_missing_brr_holds(self) -> None:
        q = _q("MBT", 30, futures_bid=6_290_000, futures_ask=6_300_000)
        o = _one(_plan([q], positions={"MBT": _pos("MBT", 30)}, brr={"MBT": None}))
        assert o.action is BasisAction.HOLD
        assert "brr_gate_closed" in o.reason

    def test_healthy_position_holds(self) -> None:
        # exit gross 1962 bps, net 1109 ≥ tbill 500 → HOLD.
        q = _q("MBT", 30, futures_bid=6_299_000, futures_ask=6_300_000, spot_bid=SPOT)
        o = _one(_plan([q], positions={"MBT": _pos("MBT", 30)}))
        assert o.action is BasisAction.HOLD
        assert "carry_ok" in o.reason
        assert o.contracts == 0  # HOLD is a no-op delta

    def test_dd7_holds_not_closes(self) -> None:
        # 7% DD blocks new OPENs but must NOT flatten a healthy holding.
        q = _q("MBT", 30, futures_bid=6_299_000, futures_ask=6_300_000)
        o = _one(_plan([q], positions={"MBT": _pos("MBT", 30)}, dd=7.0))
        assert o.action is BasisAction.HOLD

    def test_dd10_flattens(self) -> None:
        q = _q("MBT", 30, futures_bid=6_299_000, futures_ask=6_300_000)
        o = _one(_plan([q], positions={"MBT": _pos("MBT", 30, contracts=4)}, dd=10.0))
        assert o.action is BasisAction.CLOSE
        assert "dd_flatten" in o.reason
        assert o.contracts == 4  # flattens the whole holding

    def test_inversion_closes(self) -> None:
        # exit prices: futures_ask 6.10M < spot_bid 6.20M → gross_exit < 0.
        q = _q("MBT", 30, futures_bid=6_090_000, futures_ask=6_100_000, spot_bid=6_200_000)
        o = _one(_plan([q], positions={"MBT": _pos("MBT", 30)}))
        assert o.action is BasisAction.CLOSE
        assert "basis_inverted" in o.reason

    def test_carry_below_tbill_closes(self) -> None:
        # exit gross +196 bps (not inverted) but net -658 < tbill 500.
        q = _q("MBT", 30, futures_bid=6_205_000, futures_ask=6_210_000, spot_bid=6_200_000)
        o = _one(_plan([q], positions={"MBT": _pos("MBT", 30)}))
        assert o.action is BasisAction.CLOSE
        assert "carry_below_tbill" in o.reason


# ---------------------------------------------------------------------------
# ROLL
# ---------------------------------------------------------------------------


class TestRoll:
    def test_roll_window_emits_roll_to_qualifying_expiry(self) -> None:
        # near expires in 1 day (in the 2-day roll window); a qualifying far
        # (dte60, net 1455) exists → ROLL into it.
        near = _q("MBT", 1, futures_bid=6_150_000, futures_ask=6_160_000)
        far = _q("MBT", 60, futures_bid=6_400_000, futures_ask=6_401_000)
        o = _one(_plan([near, far], positions={"MBT": _pos("MBT", 1, contracts=3)}))
        assert o.action is BasisAction.ROLL
        assert o.roll_to_expiry == AS_OF + timedelta(days=60)
        assert o.contracts == 3  # rolls the whole holding
        assert o.expiry == AS_OF + timedelta(days=1)  # the near being closed

    def test_roll_window_no_qualifying_far_closes(self) -> None:
        # in the window but no later expiry offered → CLOSE at the window.
        near = _q("MBT", 1, futures_bid=6_150_000, futures_ask=6_160_000)
        o = _one(_plan([near], positions={"MBT": _pos("MBT", 1)}))
        assert o.action is BasisAction.CLOSE
        assert "roll_window_no_qualifying_expiry" in o.reason

    def test_roll_far_below_buffer_closes(self) -> None:
        # far exists but its net (520) is below the buffer → not qualifying.
        near = _q("MBT", 1, futures_bid=6_150_000, futures_ask=6_160_000)
        far = _q("MBT", 30, futures_bid=6_270_000, futures_ask=6_271_000)
        o = _one(_plan([near, far], positions={"MBT": _pos("MBT", 1)}))
        assert o.action is BasisAction.CLOSE
        assert "roll_window_no_qualifying_expiry" in o.reason

    def test_dd_flatten_beats_roll(self) -> None:
        # 10% DD in the roll window must flatten, never roll into a new leg.
        near = _q("MBT", 1, futures_bid=6_150_000, futures_ask=6_160_000)
        far = _q("MBT", 60, futures_bid=6_400_000, futures_ask=6_401_000)
        o = _one(_plan([near, far], positions={"MBT": _pos("MBT", 1)}, dd=10.0))
        assert o.action is BasisAction.CLOSE
        assert "dd_flatten" in o.reason


# ---------------------------------------------------------------------------
# Multi-root / integration
# ---------------------------------------------------------------------------


class TestMultiRoot:
    def test_held_and_unheld_roots_both_evaluated(self) -> None:
        # MBT held (healthy → HOLD), MET unheld (rich → OPEN).
        held_q = _q("MBT", 30, futures_bid=6_299_000, futures_ask=6_300_000)
        met_q = _q("MET", 30, futures_bid=6_400_000, futures_ask=6_401_000)
        orders = _plan([held_q, met_q], positions={"MBT": _pos("MBT", 30)})
        by_root = {o.root: o for o in orders}
        assert by_root["MBT"].action is BasisAction.HOLD
        assert by_root["MET"].action is BasisAction.OPEN

    def test_no_quote_unheld_root_emits_nothing(self) -> None:
        # unheld root with no quote is not an opportunity — no order emitted.
        assert _plan([]) == []


class TestFrozenDataclasses:
    def test_orders_are_frozen(self) -> None:
        o = _one(_plan([_q("MBT", 30, futures_bid=6_400_000, futures_ask=6_401_000)]))
        with pytest.raises(Exception):  # noqa: B017,PT011 — FrozenInstanceError
            o.contracts = 99  # type: ignore[misc]
