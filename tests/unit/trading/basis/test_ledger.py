"""tests/unit/trading/basis/test_ledger.py — isolated paper-sleeve ledger.

Every integer constant is hand-derived from the binding accounting rules and
cross-checked against the fills/margin/planner upstream interfaces. No PG, no
network: a fake ``PaperTradingStateDB`` records ``save`` kwargs and mirrors the
real ``save → load`` transform (positions list → dict keyed by contract_id) so
the round-trip test exercises the true persistence shape.

Worked derivations
------------------
(a) OPEN cash delta — the MBT 2-contract reference case (fills module):
      spot_fill −1_238_300 + futures_fee −200 + spot_fee −3_220 = −1_241_720.

(b) MTM cash — short 2 MBT (spot_qty 0.2), last_mark 6_290_000, settlement
    6_280_000, 1 idle day @ tbill 435 on 10_000_000 cash:
      VM        = RHAFZ((6_290_000 − 6_280_000) × 0.2) = +2_000
      interest  = RHAFZ(10_000_000 × 0.0435 / 365)     = +1_192
      cash      = 10_000_000 + 2_000 + 1_192            = 10_003_192

(e) capture ratio — entry_gross 2000 bps, entry_spot 6_000_000, qty 0.2
    (notional 1_200_000), 73 holding days, realized_net 31_200:
      yield  = 31_200 / 1_200_000 × 10_000 × 365/73 = 1_300 bps
      capture = 1_300 / 2_000 = 0.65

(f) debit accrual — cash −1_000_000, 1 day, tbill 435 + debit 150 = 585:
      interest = −RHAFZ(1_000_000 × 0.0585 / 365) = −160
"""

from __future__ import annotations

import copy
import dataclasses
import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from sibyl.trading.basis.config import BasisHarvestConfig, ContractSpec
from sibyl.trading.basis.fills import fill_pair
from sibyl.trading.basis.ledger import BasisLedger, MtmReport, RoundTrip
from sibyl.trading.basis.margin import MarginState, _round_half_away, stressed_headroom_cents
from sibyl.trading.basis.planner import BasisAction, BasisOrder, BasisPosition, BasisQuote

# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

NOW = datetime(2026, 7, 4, 12, 0, tzinfo=UTC)
EXPIRY = date(2026, 9, 19)
FAR_EXPIRY = date(2026, 12, 19)

MBT_SPEC = ContractSpec(
    kraken_symbol="XBTUSD",
    contract_size_coin=0.1,
    tick_cents_per_contract=50,
    slippage_cents_per_contract=50,
    futures_fee_per_side_cents=100,
)

# sleeve_equity_usd=100_000 → fresh cash 10_000_000¢; debit_spread_bps default 150.
CONFIG = BasisHarvestConfig(
    spot_taker_fee_bps=26,
    sleeve_equity_usd=100_000.0,
    contracts={"MBT": MBT_SPEC},
)


def _quote(
    *,
    expiry: date = EXPIRY,
    futures_bid: int = 6_290_000,
    futures_ask: int = 6_292_000,
    spot_bid: int = 6_190_000,
    spot_ask: int = 6_191_000,
    prior_settlement: int | None,
) -> BasisQuote:
    return BasisQuote(
        root="MBT",
        expiry=expiry,
        futures_bid_cents=futures_bid,
        futures_ask_cents=futures_ask,
        quote_ts=NOW,
        spot_bid_cents=spot_bid,
        spot_ask_cents=spot_ask,
        open_interest=None,
        prior_settlement_cents=prior_settlement,
    )


def _open_order(contracts: int = 2) -> BasisOrder:
    return BasisOrder(
        root="MBT",
        expiry=EXPIRY,
        action=BasisAction.OPEN,
        contracts=contracts,
        reason="test",
    )


def _position(
    *,
    contracts: int = 2,
    spot_qty_coin: float = 0.2,
    entry_futures_cents: int = 6_290_000,
    entry_spot_cents: int = 6_191_000,
    entry_gross_basis_bps: float = 500.0,
) -> BasisPosition:
    return BasisPosition(
        root="MBT",
        expiry=EXPIRY,
        contracts=contracts,
        spot_qty_coin=spot_qty_coin,
        entry_futures_cents=entry_futures_cents,
        entry_spot_cents=entry_spot_cents,
        entry_gross_basis_bps=entry_gross_basis_bps,
        opened_at_iso="2026-07-01T00:00:00+00:00",
    )


# ---------------------------------------------------------------------------
# Fake PaperTradingStateDB — mirrors the real save → load transform
# ---------------------------------------------------------------------------


class FakePaperStateDB:
    """Records ``save`` kwargs; ``load`` returns the real DB's dict shape.

    The real DB stores positions as rows and returns them from ``load`` as a
    dict keyed by ``contract_id``; extras/pnl_history round-trip through JSONB.
    This fake reproduces that transform (incl. a json dumps/loads pass so a
    non-serializable payload would fail loudly), without touching Postgres.
    """

    def __init__(self) -> None:
        self.saved_kwargs: dict[str, Any] | None = None
        self._stored: dict[str, Any] | None = None
        self.snapshots: list[tuple[str, int]] = []

    def save(self, **kwargs: Any) -> None:
        self.saved_kwargs = kwargs
        positions_dict: dict[str, Any] = {}
        for p in kwargs["positions"]:
            positions_dict[p["contract_id"]] = {
                "side": p["side"],
                "quantity": p["quantity"],
                "avg_price": p.get("avg_price"),
                "entry_time": p.get("entry_time"),
                "fills_fifo": p.get("fills_fifo", []),
                "extras": p.get("extras", {}),
            }
        stored = {
            "initial_equity_cents": kwargs["initial_equity_cents"],
            "cash_cents": kwargs["cash_cents"],
            "realized_pnl_cents": kwargs["realized_pnl_cents"],
            "unrealized_pnl_cents": kwargs["unrealized_pnl_cents"],
            "day_start_equity_cents": kwargs["day_start_equity_cents"],
            "trade_count": kwargs["trade_count"],
            "winning_trades": kwargs["winning_trades"],
            "start_time": kwargs["start_time"],
            "positions": positions_dict,
            "pnl_history": list(kwargs["pnl_history"]),
            "kill_switch": kwargs.get("kill_switch"),
            "drawdown": kwargs.get("drawdown"),
            "tracked_orders": list(kwargs["tracked_orders"]),
            "extras": kwargs.get("extras"),
        }
        # JSONB fidelity pass — proves the payload is serializable.
        self._stored = json.loads(json.dumps(stored))

    def load(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._stored)

    def append_pnl_snapshot(self, ts: str, equity_cents: int) -> None:
        self.snapshots.append((ts, equity_cents))


def _fresh_ledger() -> BasisLedger:
    return BasisLedger(CONFIG, FakePaperStateDB())


# ---------------------------------------------------------------------------
# (a) apply_fill moves cash by exactly the line sum
# ---------------------------------------------------------------------------


class TestApplyFillCashDelta:
    def test_open_fill_moves_cash_by_line_sum(self) -> None:
        ledger = _fresh_ledger()
        assert ledger.margin.cash_cents == 10_000_000

        fill = fill_pair(_open_order(2), _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        line_sum = sum(line.amount_cents for line in fill.lines)
        assert line_sum == -1_241_720  # worked derivation (a)

        ledger.apply_fill(fill, NOW, entry_gross_basis_bps=500.0)
        assert ledger.margin.cash_cents == 10_000_000 - 1_241_720
        assert ledger.margin.cash_cents == 8_758_280

    def test_open_creates_position(self) -> None:
        ledger = _fresh_ledger()
        fill = fill_pair(_open_order(2), _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        ledger.apply_fill(fill, NOW, entry_gross_basis_bps=500.0)

        pos = ledger.positions["MBT"]
        assert pos.contracts == 2
        assert pos.spot_qty_coin == pytest.approx(0.2)
        assert pos.entry_futures_cents == 6_289_950  # bid − slip
        assert pos.entry_spot_cents == 6_191_500  # ask + spot_slip
        assert pos.entry_gross_basis_bps == 500.0
        assert pos.opened_at_iso == NOW.isoformat()

    def test_open_requires_entry_gross(self) -> None:
        ledger = _fresh_ledger()
        fill = fill_pair(_open_order(2), _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        with pytest.raises(ValueError, match="entry_gross_basis_bps"):
            ledger.apply_fill(fill, NOW)

    def test_close_removes_and_returns_position(self) -> None:
        ledger = _fresh_ledger()
        open_fill = fill_pair(_open_order(2), _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        ledger.apply_fill(open_fill, NOW, entry_gross_basis_bps=500.0)
        cash_after_open = ledger.margin.cash_cents

        close_order = dataclasses.replace(_open_order(2), action=BasisAction.CLOSE)
        close_fill = fill_pair(close_order, _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        close_sum = sum(line.amount_cents for line in close_fill.lines)

        # Terminal VM sweep (B1): last_mark defaults to entry_futures_cents=6_289_950
        # (bid−slip); exit fill futures_price=6_292_050 (ask+slip). Short LOSES as the
        # mark rises: RHAFZ((6_289_950 − 6_292_050) × 0.2) = −420.
        terminal_vm = -420

        removed = ledger.apply_fill(close_fill, NOW)
        assert removed is not None
        assert removed.root == "MBT"
        assert "MBT" not in ledger.positions
        assert "MBT" not in ledger.last_mark  # stale VM baseline cleared
        assert ledger.margin.cash_cents == cash_after_open + close_sum + terminal_vm

    def test_cost_totals_and_shadow_accumulate(self) -> None:
        ledger = _fresh_ledger()
        fill = fill_pair(
            _open_order(2),
            _quote(prior_settlement=None),
            MBT_SPEC,
            CONFIG,
            shadow_spot_next_cents=6_195_000,  # → +700 shadow
        )
        ledger.apply_fill(fill, NOW, entry_gross_basis_bps=500.0)
        assert ledger.cost_totals["spot_fill"] == -1_238_300
        assert ledger.cost_totals["futures_fee"] == -200
        assert ledger.cost_totals["spot_fee"] == -3_220
        assert ledger.shadow_total_cents == 700
        assert ledger.fills_applied == 1


# ---------------------------------------------------------------------------
# (b) MTM worked example — VM + idle-cash interest
# ---------------------------------------------------------------------------


class TestMarkToMarketWorkedExample:
    def _seed(self) -> BasisLedger:
        ledger = _fresh_ledger()
        ledger.margin = MarginState(
            cash_cents=10_000_000,
            im_reserved_cents=0,
            vm_net_cumulative_cents=0,
        )
        ledger.positions = {"MBT": _position(entry_futures_cents=6_290_000)}
        # Prior MTM one whole day ago → days == 1 for interest accrual.
        ledger.pnl_history = [
            {"ts": (NOW - timedelta(days=1)).isoformat(), "equity_cents": 10_000_000}
        ]
        return ledger

    def test_cash_after_vm_and_interest(self) -> None:
        ledger = self._seed()
        report = ledger.mark_to_market(
            [_quote(prior_settlement=6_280_000)], tbill_bps=435.0, now=NOW
        )
        assert report is not None
        # VM +2_000, interest +1_192.
        assert ledger.margin.cash_cents == 10_003_192
        assert report.cash_cents == 10_003_192

    def test_vm_updates_last_mark_and_cumulative(self) -> None:
        ledger = self._seed()
        ledger.mark_to_market([_quote(prior_settlement=6_280_000)], tbill_bps=435.0, now=NOW)
        assert ledger.last_mark["MBT"] == 6_280_000
        assert ledger.margin.vm_net_cumulative_cents == 2_000

    def test_report_marks_and_spot_value(self) -> None:
        ledger = self._seed()
        report = ledger.mark_to_market(
            [_quote(prior_settlement=6_280_000)], tbill_bps=435.0, now=NOW
        )
        assert report is not None
        assert report.marks == {"MBT": 6_280_000}
        # spot_mid = _round_half_away((6_190_000 + 6_191_000) / 2.0) = 6_190_500; × 0.2 = 1_238_100.
        assert report.spot_value_cents == 1_238_100
        assert report.nav_cents == 10_003_192 + 1_238_100

    def test_snapshot_appended(self) -> None:
        ledger = self._seed()
        report = ledger.mark_to_market(
            [_quote(prior_settlement=6_280_000)], tbill_bps=435.0, now=NOW
        )
        assert report is not None
        assert ledger.pnl_history[-1]["ts"] == NOW.isoformat()
        assert ledger.pnl_history[-1]["equity_cents"] == report.nav_cents


# ---------------------------------------------------------------------------
# (c) Missing prior settlement → fail-closed, NOTHING written
# ---------------------------------------------------------------------------


class TestMarkToMarketFailClosed:
    def test_missing_prior_settlement_returns_none_no_mutation(self) -> None:
        ledger = _fresh_ledger()
        ledger.margin = MarginState(
            cash_cents=10_000_000, im_reserved_cents=0, vm_net_cumulative_cents=0
        )
        ledger.positions = {"MBT": _position(entry_futures_cents=6_290_000)}
        ledger.pnl_history = [
            {"ts": (NOW - timedelta(days=1)).isoformat(), "equity_cents": 10_000_000}
        ]

        cash_before = ledger.margin.cash_cents
        marks_before = dict(ledger.last_mark)
        hist_len_before = len(ledger.pnl_history)

        report = ledger.mark_to_market([_quote(prior_settlement=None)], tbill_bps=435.0, now=NOW)
        assert report is None
        assert ledger.margin.cash_cents == cash_before
        assert ledger.last_mark == marks_before
        assert len(ledger.pnl_history) == hist_len_before

    def test_missing_quote_returns_none(self) -> None:
        ledger = _fresh_ledger()
        ledger.positions = {"MBT": _position()}
        # A quote for a different expiry does not match the held position.
        other = _quote(expiry=date(2026, 12, 19), prior_settlement=6_280_000)
        report = ledger.mark_to_market([other], tbill_bps=435.0, now=NOW)
        assert report is None


# ---------------------------------------------------------------------------
# (d) Drawdown — peak-to-trough over the full NAV history
# ---------------------------------------------------------------------------


class TestDrawdown:
    def test_100_110_99_gives_10pct(self) -> None:
        """100→110→99: max_dd_pct and current_dd_from_peak_pct both == 10.0 at trough."""
        ledger = _fresh_ledger()
        t0 = NOW
        reports = []
        for i, cash in enumerate((100, 110, 99)):
            ledger.margin = dataclasses.replace(ledger.margin, cash_cents=cash)
            r = ledger.mark_to_market([], tbill_bps=0.0, now=t0 + timedelta(days=i))
            assert r is not None
            reports.append(r)
        assert reports[0].max_dd_pct == pytest.approx(0.0)
        assert reports[1].max_dd_pct == pytest.approx(0.0)
        assert reports[2].max_dd_pct == pytest.approx(10.0)
        assert reports[2].current_dd_from_peak_pct == pytest.approx(10.0)

    def test_100_110_99_110_max_stays_current_recovers(self) -> None:
        """100→110→99→110: max stays 10.0 (monotone), current recovers to 0.0 at new peak."""
        ledger = _fresh_ledger()
        t0 = NOW
        last_report = None
        for i, cash in enumerate((100, 110, 99, 110)):
            ledger.margin = dataclasses.replace(ledger.margin, cash_cents=cash)
            r = ledger.mark_to_market([], tbill_bps=0.0, now=t0 + timedelta(days=i))
            assert r is not None
            last_report = r
        assert last_report is not None
        assert last_report.max_dd_pct == pytest.approx(10.0)
        assert last_report.current_dd_from_peak_pct == pytest.approx(0.0)

    def test_first_point_daily_return_zero(self) -> None:
        ledger = _fresh_ledger()
        ledger.margin = dataclasses.replace(ledger.margin, cash_cents=100)
        r = ledger.mark_to_market([], tbill_bps=0.0, now=NOW)
        assert r is not None
        assert r.daily_return == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# (e) Capture ratio — dimension check, exactly 0.65
# ---------------------------------------------------------------------------


class TestCaptureRatio:
    def test_capture_ratio_exactly_065(self) -> None:
        ledger = _fresh_ledger()
        pos = _position(entry_spot_cents=6_000_000, spot_qty_coin=0.2, entry_gross_basis_bps=2000.0)
        # Realized net is READ from the per-root accumulator (B4), not passed.
        ledger.realized_components_cents["MBT"] = 31_200
        rt = ledger.close_round_trip(pos, holding_days=73, now=NOW)
        assert rt.capture_ratio == pytest.approx(0.65)
        assert "MBT" not in ledger.realized_components_cents  # cleared on close

    def test_round_trip_fields_and_appended(self) -> None:
        ledger = _fresh_ledger()
        pos = _position(entry_spot_cents=6_000_000, spot_qty_coin=0.2, entry_gross_basis_bps=2000.0)
        ledger.realized_components_cents["MBT"] = 31_200
        rt = ledger.close_round_trip(pos, holding_days=73, now=NOW)
        assert isinstance(rt, RoundTrip)
        assert rt.root == "MBT"
        assert rt.realized_net_cents == 31_200
        assert rt.holding_days == 73
        assert rt.entry_gross_basis_bps == 2000.0
        assert rt.opened_at_iso == "2026-07-01T00:00:00+00:00"
        assert rt.closed_at_iso == NOW.isoformat()
        assert ledger.round_trips == [rt]


# ---------------------------------------------------------------------------
# (e2) Net-cash invariant — accumulator == cash delta over a full round-trip
# ---------------------------------------------------------------------------


class TestNetCashInvariant:
    def test_open_mark_close_cash_delta_equals_realized_net(self) -> None:
        """B1/B4: with zero interest, cash_end − cash_start == realized_net exactly.

        The per-root accumulator IS the running sum of every cash movement
        attributed to the root (OPEN lines + daily VM + CLOSE lines + terminal
        VM). With tbill_bps=0 the only other cash mover (interest) is silenced, so
        the sleeve's cash delta must equal the round-trip's realized net to the
        cent — no re-derivation formula, conserved by construction.
        """
        ledger = _fresh_ledger()
        cash_start = ledger.margin.cash_cents  # 10_000_000

        open_fill = fill_pair(_open_order(2), _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        ledger.apply_fill(open_fill, NOW, entry_gross_basis_bps=500.0)

        # One daily mark; tbill_bps=0.0 ⇒ interest accrual is exactly 0.
        ledger.mark_to_market([_quote(prior_settlement=6_280_000)], tbill_bps=0.0, now=NOW)

        close_order = dataclasses.replace(_open_order(2), action=BasisAction.CLOSE)
        close_fill = fill_pair(close_order, _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        later = NOW + timedelta(days=1)
        removed = ledger.apply_fill(close_fill, later)
        assert removed is not None
        rt = ledger.close_round_trip(removed, holding_days=1, now=later)

        cash_end = ledger.margin.cash_cents
        assert cash_end - cash_start == rt.realized_net_cents


# ---------------------------------------------------------------------------
# (f) Negative cash → debit-spread interest
# ---------------------------------------------------------------------------


class TestDebitAccrual:
    def test_negative_cash_accrues_debit(self) -> None:
        ledger = _fresh_ledger()
        ledger.margin = MarginState(
            cash_cents=-1_000_000, im_reserved_cents=0, vm_net_cumulative_cents=0
        )
        ledger.pnl_history = [
            {"ts": (NOW - timedelta(days=1)).isoformat(), "equity_cents": -1_000_000}
        ]
        report = ledger.mark_to_market([], tbill_bps=435.0, now=NOW)
        assert report is not None
        # rate = 435 + 150 = 585 → −RHAFZ(1_000_000 × 0.0585 / 365) = −160.
        assert ledger.margin.cash_cents == -1_000_160


# ---------------------------------------------------------------------------
# (g0) Transfer-lag lock — CLOSE locks spot proceeds until the modeled lag
# ---------------------------------------------------------------------------


class TestTransferLagLock:
    def test_close_locks_spot_proceeds_until_expiry(self) -> None:
        """B2: post-close stressed headroom excludes the locked spot proceeds.

        The CLOSE spot sale brings cash IN, but the proceeds are locked for
        ``transfer_lag_hours`` — so usable margin (what
        ``stressed_headroom_cents`` reports) is lower until the lock expires, then
        the full proceeds become usable.
        """
        ledger = _fresh_ledger()
        open_fill = fill_pair(_open_order(2), _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        ledger.apply_fill(open_fill, NOW, entry_gross_basis_bps=500.0)

        close_order = dataclasses.replace(_open_order(2), action=BasisAction.CLOSE)
        close_fill = fill_pair(close_order, _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        proceeds = sum(line.amount_cents for line in close_fill.lines if line.kind == "spot_fill")
        assert proceeds > 0  # spot SELL → cash in

        ledger.apply_fill(close_fill, NOW)
        assert ledger.margin.locked_cents == proceeds
        assert ledger.margin.locked_until == NOW + timedelta(hours=CONFIG.transfer_lag_hours)

        # No open positions ⇒ im=0; usable cash is the only variable.
        before = stressed_headroom_cents(
            ledger.margin, im_now_cents=0, stress_multiplier=2.0, now=NOW + timedelta(hours=1)
        )
        after = stressed_headroom_cents(
            ledger.margin, im_now_cents=0, stress_multiplier=2.0, now=NOW + timedelta(hours=25)
        )
        assert after - before == proceeds  # locked cash freed once the lag elapses

    def test_second_close_coarsens_lock(self) -> None:
        """A CLOSE while a lock is active sums the cents and keeps the LATER deadline."""
        ledger = _fresh_ledger()
        ledger.margin = MarginState(
            cash_cents=10_000_000,
            im_reserved_cents=0,
            vm_net_cumulative_cents=0,
            locked_until=NOW + timedelta(hours=2),
            locked_cents=100_000,
        )
        ledger.positions = {"MBT": _position()}
        close_order = dataclasses.replace(_open_order(2), action=BasisAction.CLOSE)
        close_fill = fill_pair(close_order, _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        proceeds = sum(line.amount_cents for line in close_fill.lines if line.kind == "spot_fill")

        ledger.apply_fill(close_fill, NOW)
        assert ledger.margin.locked_cents == 100_000 + proceeds  # summed
        # New lag (24h) is later than the existing 2h deadline → later kept.
        assert ledger.margin.locked_until == NOW + timedelta(hours=CONFIG.transfer_lag_hours)


# ---------------------------------------------------------------------------
# (g) Expired locks cleared at MTM; unexpired preserved
# ---------------------------------------------------------------------------


class TestLockClearing:
    def test_expired_lock_cleared(self) -> None:
        ledger = _fresh_ledger()
        ledger.margin = MarginState(
            cash_cents=5_000_000,
            im_reserved_cents=0,
            vm_net_cumulative_cents=0,
            locked_until=NOW - timedelta(seconds=1),
            locked_cents=250_000,
        )
        report = ledger.mark_to_market([], tbill_bps=0.0, now=NOW)
        assert report is not None
        assert ledger.margin.locked_cents == 0
        assert ledger.margin.locked_until is None

    def test_unexpired_lock_preserved(self) -> None:
        ledger = _fresh_ledger()
        future = NOW + timedelta(days=1)
        ledger.margin = MarginState(
            cash_cents=5_000_000,
            im_reserved_cents=0,
            vm_net_cumulative_cents=0,
            locked_until=future,
            locked_cents=250_000,
        )
        report = ledger.mark_to_market([], tbill_bps=0.0, now=NOW)
        assert report is not None
        assert ledger.margin.locked_cents == 250_000
        assert ledger.margin.locked_until == future


# ---------------------------------------------------------------------------
# (h) save / load round-trip against the fake DB
# ---------------------------------------------------------------------------


class TestSaveLoadRoundTrip:
    def test_round_trip_identity(self) -> None:
        db = FakePaperStateDB()
        ledger = BasisLedger(CONFIG, db)

        # OPEN a position.
        open_fill = fill_pair(_open_order(2), _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        ledger.apply_fill(open_fill, NOW, entry_gross_basis_bps=500.0)

        # Mark it (VM + snapshot).
        ledger.mark_to_market([_quote(prior_settlement=6_280_000)], tbill_bps=435.0, now=NOW)

        # Record a settled round-trip (realized net from the accumulator) and a
        # success timestamp.
        ledger.close_round_trip(ledger.positions["MBT"], holding_days=30, now=NOW)
        ledger.set_last_success(NOW)

        ledger.save()
        assert db.saved_kwargs is not None

        restored = BasisLedger.load(CONFIG, db)
        assert restored.positions == ledger.positions
        assert restored.margin == ledger.margin
        assert restored.round_trips == ledger.round_trips
        assert restored.last_mark == ledger.last_mark
        assert restored.get_last_success() == ledger.get_last_success()
        assert restored.initial_equity_cents == ledger.initial_equity_cents
        # M2: extended field coverage
        assert restored.cost_totals == ledger.cost_totals
        assert restored.shadow_total_cents == ledger.shadow_total_cents
        assert restored.fills_applied == ledger.fills_applied
        assert restored.pnl_history == ledger.pnl_history
        assert restored.start_time_iso == ledger.start_time_iso

    def test_load_none_yields_fresh(self) -> None:
        db = FakePaperStateDB()  # nothing stored → load() returns None
        ledger = BasisLedger.load(CONFIG, db)
        assert ledger.margin.cash_cents == 10_000_000
        assert ledger.positions == {}
        assert ledger.round_trips == []

    def test_save_scalar_fields(self) -> None:
        db = FakePaperStateDB()
        ledger = BasisLedger(CONFIG, db)
        open_fill = fill_pair(_open_order(2), _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        ledger.apply_fill(open_fill, NOW, entry_gross_basis_bps=500.0)
        ledger.realized_components_cents["MBT"] = 12_345  # seed a winning round-trip
        ledger.close_round_trip(ledger.positions["MBT"], holding_days=30, now=NOW)
        ledger.save()

        kw = db.saved_kwargs
        assert kw is not None
        assert kw["realized_pnl_cents"] == 12_345
        assert kw["winning_trades"] == 1
        assert kw["trade_count"] == 1  # one fill applied
        assert kw["cash_cents"] == ledger.margin.cash_cents


# ---------------------------------------------------------------------------
# daily_returns — the PSR input series
# ---------------------------------------------------------------------------


class TestDailyReturns:
    def test_consecutive_nav_returns(self) -> None:
        ledger = _fresh_ledger()
        ledger.pnl_history = [
            {"ts": "2026-07-01T00:00:00+00:00", "equity_cents": 100},
            {"ts": "2026-07-02T00:00:00+00:00", "equity_cents": 110},
            {"ts": "2026-07-03T00:00:00+00:00", "equity_cents": 99},
        ]
        returns = ledger.daily_returns()
        assert returns == pytest.approx([0.1, 99 / 110 - 1])


# ---------------------------------------------------------------------------
# MtmReport shape
# ---------------------------------------------------------------------------


class TestMtmReportShape:
    def test_report_is_frozen_dataclass(self) -> None:
        ledger = _fresh_ledger()
        ledger.margin = dataclasses.replace(ledger.margin, cash_cents=100)
        report = ledger.mark_to_market([], tbill_bps=0.0, now=NOW)
        assert isinstance(report, MtmReport)
        with pytest.raises(dataclasses.FrozenInstanceError):
            report.nav_cents = 0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# (M1) Interest uses PRE-VM cash base, not post-VM
# ---------------------------------------------------------------------------


class TestInterestOrdering:
    def test_interest_uses_pre_vm_cash_base(self) -> None:
        """Interest is computed on the pre-VM cash balance, not post-VM.

        VM = RHAFZ((6_290_000 − 6_040_000) × 0.2) = +50_000.
        pre-VM  interest = RHAFZ(10_000_000 × 0.0435 / 365) = 1_192
        post-VM interest = RHAFZ(10_050_000 × 0.0435 / 365) = 1_198  (NOT this)
        Final cash must be 10_000_000 + 50_000 + 1_192 = 10_051_192.
        """
        ledger = _fresh_ledger()
        ledger.margin = MarginState(
            cash_cents=10_000_000,
            im_reserved_cents=0,
            vm_net_cumulative_cents=0,
        )
        # Settlement move: last_mark defaults to entry_futures_cents=6_290_000;
        # settlement=6_040_000 → VM = RHAFZ((6_290_000−6_040_000)×0.2) = +50_000.
        ledger.positions = {"MBT": _position(entry_futures_cents=6_290_000)}
        ledger.pnl_history = [
            {"ts": (NOW - timedelta(days=1)).isoformat(), "equity_cents": 10_000_000}
        ]
        report = ledger.mark_to_market(
            [_quote(prior_settlement=6_040_000)], tbill_bps=435.0, now=NOW
        )
        assert report is not None
        assert ledger.margin.cash_cents == 10_051_192


# ---------------------------------------------------------------------------
# (M3) locked_until tz-aware round-trip
# ---------------------------------------------------------------------------


class TestLockedUntilRoundTrip:
    def test_locked_until_round_trips_tz_aware(self) -> None:
        """locked_until with UTC tz-info survives the save → load ISO round-trip aware-and-equal."""
        db = FakePaperStateDB()
        ledger = BasisLedger(CONFIG, db)
        locked_until = datetime(2026, 8, 1, 9, 0, tzinfo=UTC)
        ledger.margin = dataclasses.replace(
            ledger.margin,
            locked_until=locked_until,
            locked_cents=500_000,
        )
        ledger.save()

        restored = BasisLedger.load(CONFIG, db)
        assert restored.margin.locked_until is not None
        assert restored.margin.locked_until.tzinfo is not None  # tz-aware survives round-trip
        assert restored.margin.locked_until == locked_until
        assert restored.margin.locked_cents == 500_000


# ---------------------------------------------------------------------------
# (I1/B) ROLL apply_fill — far-price seam test
# ---------------------------------------------------------------------------


def _roll_order() -> BasisOrder:
    return BasisOrder(
        root="MBT",
        expiry=EXPIRY,
        action=BasisAction.ROLL,
        contracts=2,
        reason="test",
        roll_to_expiry=FAR_EXPIRY,
    )


class TestApplyFillRoll:
    def test_roll_updates_expiry_and_entry_futures(self) -> None:
        """ROLL: expiry + entry_futures_cents updated to far leg; spot untouched.

        near fill price = 6_292_000 + 50 = 6_292_050 (near close)
        far  fill price = 6_280_000 − 50 = 6_279_950 (far open → new VM baseline)
        ROLL cash delta = fees only = −(100×2) × 2 legs = −400¢.
        Near-leg VM sweep (B1): last_mark defaults to entry_futures_cents=6_289_950;
        near close fill=6_292_050 → RHAFZ((6_289_950 − 6_292_050) × 0.2) = −420.
        """
        db = FakePaperStateDB()
        ledger = BasisLedger(CONFIG, db)

        # Open a position first.
        open_fill = fill_pair(_open_order(2), _quote(prior_settlement=None), MBT_SPEC, CONFIG)
        ledger.apply_fill(open_fill, NOW, entry_gross_basis_bps=500.0)
        cash_after_open = ledger.margin.cash_cents

        # ROLL near → far.
        far_quote = _quote(
            expiry=FAR_EXPIRY,
            futures_bid=6_280_000,
            futures_ask=6_282_000,
            prior_settlement=None,
        )
        roll_fill = fill_pair(
            _roll_order(), _quote(prior_settlement=None), MBT_SPEC, CONFIG, far_quote=far_quote
        )
        roll_cash_delta = sum(line.amount_cents for line in roll_fill.lines)  # fees only = −400

        result = ledger.apply_fill(roll_fill, NOW)
        assert result is None  # ROLL returns None

        pos = ledger.positions["MBT"]
        assert pos.expiry == FAR_EXPIRY
        assert pos.entry_futures_cents == 6_279_950  # far_futures_price_cents
        assert pos.spot_qty_coin == pytest.approx(0.2)  # spot untouched
        assert ledger.last_mark["MBT"] == 6_279_950  # new VM baseline
        assert ledger.margin.cash_cents == cash_after_open + roll_cash_delta + (-420)  # +near VM
        assert roll_cash_delta == -400  # two fee legs × 2 contracts × −100


# ---------------------------------------------------------------------------
# FIX 1 — capture-ratio guard: entry_gross_basis_bps <= 0 raises ValueError
# ---------------------------------------------------------------------------


class TestCaptureRatioGuard:
    def test_negative_entry_gross_basis_bps_raises(self) -> None:
        """FIX 1: negative entry_gross_basis_bps would sign-flip capture_ratio — guard it."""
        ledger = _fresh_ledger()
        pos = _position(entry_gross_basis_bps=-100.0)
        ledger.realized_components_cents["MBT"] = 1_000
        with pytest.raises(ValueError, match="entry_gross_basis_bps must be > 0"):
            ledger.close_round_trip(pos, holding_days=30, now=NOW)

    def test_zero_entry_gross_basis_bps_raises(self) -> None:
        """Zero entry_gross_basis_bps also rejected (== is now covered by <=)."""
        ledger = _fresh_ledger()
        pos = _position(entry_gross_basis_bps=0.0)
        ledger.realized_components_cents["MBT"] = 1_000
        with pytest.raises(ValueError, match="entry_gross_basis_bps must be > 0"):
            ledger.close_round_trip(pos, holding_days=30, now=NOW)


# ---------------------------------------------------------------------------
# FIX 2 — _last_mark_ts tz-normalize: naive ISO in pnl_history doesn't raise
# ---------------------------------------------------------------------------


class TestTzNormLastMarkTs:
    def test_naive_pnl_history_ts_does_not_raise(self) -> None:
        """FIX 2: naive ISO string in pnl_history + aware now must NOT raise TypeError.

        Without FIX 2, _last_mark_ts returned a naive datetime; subtracting it
        from the aware _ensure_utc(now) raised
        ``TypeError: can't subtract offset-naive and offset-aware datetimes``.
        """
        ledger = _fresh_ledger()
        ledger.margin = MarginState(
            cash_cents=10_000_000, im_reserved_cents=0, vm_net_cumulative_cents=0
        )
        # Store a naive ISO string (no +00:00 suffix) — simulates legacy serialiser output.
        naive_ts = (NOW - timedelta(hours=23)).replace(tzinfo=None)
        ledger.pnl_history = [{"ts": naive_ts.isoformat(), "equity_cents": 10_000_000}]
        # mark_to_market calls _accrue_interest → _last_mark_ts; must not raise.
        report = ledger.mark_to_market([], tbill_bps=435.0, now=NOW)
        assert report is not None


# ---------------------------------------------------------------------------
# FIX 3 — fractional-day interest: sub-24h gaps are not silently zeroed
# ---------------------------------------------------------------------------


class TestFractionalDayInterest:
    def test_23h_gap_accrues_positive_interest(self) -> None:
        """FIX 3: two marks ~23 h apart must accrue ~23/24 of a day's interest.

        Old ``.days`` truncates to 0 for a 23 h gap; ``.total_seconds() / 86400``
        gives 0.9583… and accrues the correct proportional amount.

        Derivation (tbill 435 bps, cash 10_000_000¢, 23/24 day):
          days        = 23 × 3600 / 86400 = 0.95833...
          interest    = RHAFZ(10_000_000 × 0.0435 / 365 × days)
                      = RHAFZ(1_191.780... × 0.95833...) = RHAFZ(1_142.165...) = 1_142
        """
        ledger = _fresh_ledger()
        ledger.margin = MarginState(
            cash_cents=10_000_000, im_reserved_cents=0, vm_net_cumulative_cents=0
        )
        prev_ts = NOW - timedelta(hours=23)
        ledger.pnl_history = [{"ts": prev_ts.isoformat(), "equity_cents": 10_000_000}]
        report = ledger.mark_to_market([], tbill_bps=435.0, now=NOW)
        assert report is not None
        delta = ledger.margin.cash_cents - 10_000_000
        # Must be positive (not zero) and match the fractional formula exactly.
        expected = _round_half_away(
            10_000_000 * 435.0 / 10_000.0 * (timedelta(hours=23).total_seconds() / 86400.0) / 365.0
        )
        assert expected == 1_142
        assert delta == expected

    def test_same_instant_remark_accrues_zero(self) -> None:
        """FIX 3: zero elapsed time (re-mark at exact same timestamp) → zero interest."""
        ledger = _fresh_ledger()
        ledger.margin = MarginState(
            cash_cents=10_000_000, im_reserved_cents=0, vm_net_cumulative_cents=0
        )
        ledger.pnl_history = [{"ts": NOW.isoformat(), "equity_cents": 10_000_000}]
        report = ledger.mark_to_market([], tbill_bps=435.0, now=NOW)
        assert report is not None
        assert ledger.margin.cash_cents == 10_000_000  # zero elapsed → zero interest

    def test_one_day_interest_unchanged(self) -> None:
        """FIX 3 regression: a precisely 24 h gap still yields the same integer cent result.

        total_seconds() / 86400 == 1.0 for an exact 24 h gap, so RHAFZ gives
        the same result as before and the worked-example assertion holds.
        """
        ledger = _fresh_ledger()
        ledger.margin = MarginState(
            cash_cents=10_000_000, im_reserved_cents=0, vm_net_cumulative_cents=0
        )
        ledger.positions = {"MBT": _position(entry_futures_cents=6_290_000)}
        ledger.pnl_history = [
            {"ts": (NOW - timedelta(days=1)).isoformat(), "equity_cents": 10_000_000}
        ]
        report = ledger.mark_to_market(
            [_quote(prior_settlement=6_280_000)], tbill_bps=435.0, now=NOW
        )
        assert report is not None
        # VM +2_000, interest +1_192 (unchanged from the original worked derivation).
        assert ledger.margin.cash_cents == 10_003_192


# ---------------------------------------------------------------------------
# FIX 4 — spot_mid RHAFZ: half-cent bid+ask sum rounds up, not truncates
# ---------------------------------------------------------------------------


class TestSpotMidRhafz:
    def test_odd_bid_ask_sum_rounds_up(self) -> None:
        """FIX 4: _round_half_away at .5 rounds up; floor would truncate down.

        With spot_bid=0, spot_ask=1: sum=1 → /2.0 = 0.5 → RHAFZ=1, floor=0.
        With spot_qty_coin=1.0, spot_value: RHAFZ gives 1, floor gives 0.
        """
        ledger = _fresh_ledger()
        pos_1coin = BasisPosition(
            root="MBT",
            expiry=EXPIRY,
            contracts=1,
            spot_qty_coin=1.0,
            entry_futures_cents=100,
            entry_spot_cents=100,
            entry_gross_basis_bps=100.0,
            opened_at_iso=NOW.isoformat(),
        )
        ledger.positions = {"MBT": pos_1coin}
        ledger.last_mark["MBT"] = 100  # last_mark == settlement → VM = 0
        ledger.pnl_history = [
            {"ts": (NOW - timedelta(days=1)).isoformat(), "equity_cents": 10_000_000}
        ]
        # bid=0 + ask=1 → sum=1 → half-cent case
        quote = BasisQuote(
            root="MBT",
            expiry=EXPIRY,
            futures_bid_cents=100,
            futures_ask_cents=100,
            quote_ts=NOW,
            spot_bid_cents=0,
            spot_ask_cents=1,
            open_interest=None,
            prior_settlement_cents=100,
        )
        report = ledger.mark_to_market([quote], tbill_bps=0.0, now=NOW)
        assert report is not None
        # RHAFZ(0.5) = 1; floor(0.5) = 0. Confirms RHAFZ path, not floor.
        assert report.spot_value_cents == 1


# ---------------------------------------------------------------------------
# FIX 5 — ROLL on non-existent position: skip position-dependent work, but keep
#         the roll-cost record (reconciliation-preserving, no behavior change vs
#         the shipped unconditional append)
# ---------------------------------------------------------------------------


class TestRollGuardNoPosition:
    def test_roll_without_open_position_skips_only_position_work(self) -> None:
        """FIX 5 (panel-corrected): ROLL with no live position skips the near-VM
        sweep + position swap but STILL records the roll-cost fee, so
        ``sum(roll_cost_series)`` stays reconcilable with the ledger's fee cash.
        """
        ledger = _fresh_ledger()
        # No position opened — positions map is empty.
        assert not ledger.positions

        far_quote = _quote(
            expiry=FAR_EXPIRY,
            futures_bid=6_280_000,
            futures_ask=6_282_000,
            prior_settlement=None,
        )
        roll_fill = fill_pair(
            _roll_order(), _quote(prior_settlement=None), MBT_SPEC, CONFIG, far_quote=far_quote
        )
        cash_before = ledger.margin.cash_cents

        result = ledger.apply_fill(roll_fill, NOW)
        assert result is None
        # Cash moved by the fill's line-sum (fees applied at top of apply_fill).
        roll_line_sum = sum(line.amount_cents for line in roll_fill.lines)
        assert ledger.margin.cash_cents == cash_before + roll_line_sum
        # Roll-cost record STILL emitted (reconciliation preserved) with the
        # correct fee — matches the shipped unconditional-append behavior.
        expected_fee = sum(
            line.amount_cents for line in roll_fill.lines if line.kind == "futures_fee"
        )
        assert ledger.roll_cost_series == [
            {"root": "MBT", "ts": NOW.isoformat(), "fee_cents_total": expected_fee}
        ]
        # Position-dependent work was skipped: no position created, no VM baseline.
        assert not ledger.positions
        assert not ledger.last_mark
