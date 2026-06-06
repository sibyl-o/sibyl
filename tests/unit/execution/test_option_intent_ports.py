"""Wiring the OptionExecutionEngine ports to real risk/book (Phase 3 / WS-D)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sibyl.execution.option_execution_engine import (
    InMemoryIdempotencyStore,
    OptionExecutionEngine,
)
from sibyl.execution.option_intent_ports import (
    book_spot_provider,
    build_intent_risk_check,
    dry_run_broker_submit,
    leg_to_book_position,
)
from sibyl.ipc.book_state import BookReader, BookWriter, LegGreeks
from sibyl.ipc.message import OptionIntent, OptionIntentLeg
from sibyl.risk.kill_switch import KillSwitch
from sibyl.risk.multi_leg_option_limits import (
    MultiLegLimitConfig,
    MultiLegOptionLimitChecker,
)

_NOW = datetime(2026, 6, 5, 0, 0, 0, tzinfo=UTC)


def _leg(side: str = "BUY", qty: int = 1) -> OptionIntentLeg:
    return OptionIntentLeg(
        symbol="SPY250920P00450000",
        underlying="SPY",
        option_type="put",
        strike_cents=45000,
        expiry="2026-09-20",
        side=side,
        quantity=qty,
        limit_price_cents=800,
    )


def _intent(spot_at_calc: int = 45500) -> OptionIntent:
    return OptionIntent(
        schema_version=1,
        intent_id="intent-1",
        idempotency_key="idem-1",
        leg_group_id="spy-overlay",
        legs=[_leg()],
        book_sequence=1,
        spot_at_calc_cents=spot_at_calc,
        valid_until_ts="2026-06-05T00:05:00.000000Z",
        created_at="2026-06-05T00:00:00.000000Z",
        source="equity_overlay_hedger",
    )


def _seed_book(base: str, *, spot: int = 45500) -> None:
    BookWriter(writer_id="test", base_dir=base).write([], {"SPY": spot})


def _checker(delta: float = 1.0) -> MultiLegOptionLimitChecker:
    return MultiLegOptionLimitChecker(
        MultiLegLimitConfig(max_net_abs_delta=100),
        pricer=lambda p, s: LegGreeks(delta=delta),
    )


class TestSpotProvider:
    def test_reads_book_spot(self, tmp_path: Path) -> None:
        base = str(tmp_path)
        _seed_book(base, spot=46000)
        assert book_spot_provider(BookReader(base_dir=base))("SPY") == 46000

    def test_missing_book_yields_none(self, tmp_path: Path) -> None:
        assert book_spot_provider(BookReader(base_dir=str(tmp_path)))("SPY") is None

    def test_unknown_underlying_yields_none(self, tmp_path: Path) -> None:
        base = str(tmp_path)
        _seed_book(base)
        assert book_spot_provider(BookReader(base_dir=base))("TSLA") is None


class TestLegProjection:
    def test_buy_is_positive_sell_is_negative(self) -> None:
        assert leg_to_book_position(_leg("BUY", 3), leg_group_id="g").quantity == 3
        assert leg_to_book_position(_leg("SELL", 3), leg_group_id="g").quantity == -3

    def test_fields_and_group_carried(self) -> None:
        bp = leg_to_book_position(_leg(), leg_group_id="spy-overlay")
        assert bp.kind == "option" and bp.underlying == "SPY"
        assert bp.strike_cents == 45000 and bp.multiplier == 100
        assert bp.leg_group_id == "spy-overlay"


class TestRiskCheck:
    def test_kill_switch_triggered_rejects(self, tmp_path: Path) -> None:
        base = str(tmp_path)
        _seed_book(base)
        ks = KillSwitch(initial_equity_cents=1_000_000)
        ks.trigger("manual halt")
        rc = build_intent_risk_check(
            kill_switch=ks, multi_leg_checker=_checker(), book_reader=BookReader(base_dir=base)
        )
        v = rc(_intent())
        assert not v.approved and v.reason == "kill_switch:triggered"

    def test_multi_leg_breach_rejects(self, tmp_path: Path) -> None:
        base = str(tmp_path)
        _seed_book(base)
        rc = build_intent_risk_check(
            kill_switch=KillSwitch(initial_equity_cents=1_000_000),
            multi_leg_checker=_checker(delta=500),  # net delta 500 > cap 100
            book_reader=BookReader(base_dir=base),
        )
        v = rc(_intent())
        assert not v.approved and v.reason.startswith("multi_leg:")

    def test_within_limits_and_not_halted_approves(self, tmp_path: Path) -> None:
        base = str(tmp_path)
        _seed_book(base)
        rc = build_intent_risk_check(
            kill_switch=KillSwitch(initial_equity_cents=1_000_000),
            multi_leg_checker=_checker(delta=1.0),
            book_reader=BookReader(base_dir=base),
        )
        assert rc(_intent()).approved


class TestDryRunBroker:
    def test_accepts_and_fills(self) -> None:
        fill = dry_run_broker_submit()(_leg(qty=2), _intent())
        assert fill.accepted and fill.filled_quantity == 2 and fill.broker_order_id


class TestEndToEnd:
    """The OptionExecutionEngine driven through the real wired ports."""

    def _engine(self, base: str, *, ks: KillSwitch, checker: MultiLegOptionLimitChecker):
        reader = BookReader(base_dir=base)
        return OptionExecutionEngine(
            risk_check=build_intent_risk_check(
                kill_switch=ks, multi_leg_checker=checker, book_reader=reader
            ),
            spot_provider=book_spot_provider(reader),
            broker_submit=dry_run_broker_submit(),
            store=InMemoryIdempotencyStore(),
            ipc_dir=base,
            now_fn=lambda: _NOW,
        )

    def test_happy_path_fills_through_real_risk_and_book(self, tmp_path: Path) -> None:
        base = str(tmp_path)
        _seed_book(base, spot=45500)  # matches intent.spot_at_calc → no stale-spot
        eng = self._engine(base, ks=KillSwitch(initial_equity_cents=1_000_000), checker=_checker())
        ack = eng.process_intent(_intent(spot_at_calc=45500))
        assert ack.status == "filled"
        assert ack.filled_quantity == 1

    def test_halt_blocks_end_to_end(self, tmp_path: Path) -> None:
        base = str(tmp_path)
        _seed_book(base, spot=45500)
        ks = KillSwitch(initial_equity_cents=1_000_000)
        ks.trigger("halt")
        ack = self._engine(base, ks=ks, checker=_checker()).process_intent(
            _intent(spot_at_calc=45500)
        )
        assert ack.status == "rejected" and "kill_switch" in ack.reason

    def test_stale_book_spot_aborts_before_risk(self, tmp_path: Path) -> None:
        base = str(tmp_path)
        _seed_book(base, spot=48000)  # book spot 48000 vs intent calc 45500 ≈ 549bps > 200
        ack = self._engine(
            base, ks=KillSwitch(initial_equity_cents=1_000_000), checker=_checker()
        ).process_intent(_intent(spot_at_calc=45500))
        assert ack.status == "rejected" and ack.reason.startswith("stale_spot:")

    def test_net_greeks_breach_blocks_end_to_end(self, tmp_path: Path) -> None:
        base = str(tmp_path)
        _seed_book(base, spot=45500)
        ack = self._engine(
            base, ks=KillSwitch(initial_equity_cents=1_000_000), checker=_checker(delta=999)
        ).process_intent(_intent(spot_at_calc=45500))
        assert ack.status == "rejected" and ack.reason.startswith("multi_leg:")
