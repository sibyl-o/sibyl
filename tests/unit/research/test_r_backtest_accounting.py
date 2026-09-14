"""Hand-derived tests for the strict share-and-cash replay engine."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from dataclasses import replace
from datetime import date, datetime
from decimal import (
    ROUND_DOWN,
    ROUND_UP,
    Decimal,
    DefaultContext,
    Inexact,
    Rounded,
    getcontext,
    localcontext,
)
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from sibyl.research.r_backtest.accounting import (
    CostSpec,
    TargetDecision,
    replay_target_book,
)
from sibyl.research.r_backtest.data import (
    BacktestValidationError,
    CorporateAction,
    MarketSession,
    Membership,
    PriceBar,
    StrictDataset,
)

NY = ZoneInfo("America/New_York")
DM1 = date(2026, 3, 4)
D0 = date(2026, 3, 5)
D1 = date(2026, 3, 6)
D2 = date(2026, 3, 9)
D3 = date(2026, 3, 10)


def _session(day: date) -> MarketSession:
    return MarketSession(
        day,
        datetime(day.year, day.month, day.day, 9, 30, tzinfo=NY),
        datetime(day.year, day.month, day.day, 16, 0, tzinfo=NY),
    )


def _bar(
    open_cents: str | None = "1000",
    close_cents: str | None = "1000",
    *,
    volume: str | None = "1000000",
) -> PriceBar:
    open_value = None if open_cents is None else Decimal(open_cents)
    close_value = None if close_cents is None else Decimal(close_cents)
    high_value: Decimal | None = None
    low_value: Decimal | None = None
    if open_value is not None and close_value is not None:
        high_value = max(open_value, close_value)
        low_value = min(open_value, close_value)
    return PriceBar(
        open_value,
        high_value,
        low_value,
        close_value,
        None if volume is None else Decimal(volume),
    )


def _dataset(
    *,
    days: tuple[date, ...] = (D0, D1, D2, D3),
    bars: dict[str, dict[date, PriceBar]] | None = None,
    membership: tuple[Membership, ...] | None = None,
    actions: tuple[CorporateAction, ...] = (),
) -> StrictDataset:
    security_ids = ("A", "B") if bars is None else tuple(bars)
    prices = (
        {security_id: {day: _bar() for day in days} for security_id in security_ids}
        if bars is None
        else bars
    )
    memberships = (
        tuple(
            Membership(
                security_id,
                security_id,
                days[0],
                None,
                days[0],
                None,
            )
            for security_id in security_ids
        )
        if membership is None
        else membership
    )
    return StrictDataset(
        universe_id="hand-derived",
        sessions=tuple(_session(day) for day in days),
        prices=prices,
        membership=memberships,
        actions=actions,
        manifest_hash="0" * 64,
        coverage_start=days[0],
        coverage_end=days[-1],
        provenance={
            "schema_version": 1,
            "provider": "unit fixture",
            "price_basis": "raw",
            "generated_at": "2026-03-01T00:00:00+00:00",
            "sessions_source": "unit fixture calendar",
            "membership_source": "unit fixture membership",
            "corporate_actions_source": "unit fixture actions",
        },
    )


def _costs(**overrides: object) -> CostSpec:
    values: dict[str, object] = {
        "per_side_bps": 0,
        "slippage_bps": 0,
        "annual_borrow_bps": 0,
        "annual_financing_bps": 0,
        "max_participation": 1,
        "adv_lookback": 1,
    }
    values.update(overrides)
    return CostSpec(**values)  # type: ignore[arg-type]


def _run(
    dataset: StrictDataset,
    decisions: tuple[TargetDecision, ...],
    *,
    start: date = D1,
    end: date = D1,
    capital: int = 100_000,
    book: str = "long_only",
    max_gross: object = 1,
    costs: CostSpec | None = None,
):
    return replay_target_book(
        dataset,
        decisions,
        start=start,
        end=end,
        capital_base_cents=capital,
        book=book,
        max_gross=max_gross,
        costs=_costs() if costs is None else costs,
    )


def test_entry_is_self_financing() -> None:
    result = _run(
        _dataset(),
        (TargetDecision(D0, {"A": Decimal("1")}),),
        costs=_costs(per_side_bps=10),
    )

    expected = Decimal(100_000) / Decimal("1.001")
    assert Decimal(result.rows[0]["nav_cents"]) == pytest.approx(expected)
    assert Decimal(result.rows[0]["cash_cents"]) >= 0
    assert Decimal(result.rows[0]["transaction_cost_cents"]) == pytest.approx(
        expected * Decimal("0.001")
    )


def test_known_overnight_and_intraday_moves_apply_to_prior_shares() -> None:
    bars = {
        "A": {
            D0: _bar(),
            D1: _bar("1000", "1100"),
            D2: _bar("1210", "1331"),
        }
    }
    result = _run(
        _dataset(days=(D0, D1, D2), bars=bars),
        (TargetDecision(D0, {"A": Decimal(1)}),),
        end=D2,
    )

    assert result.rows[0]["net_return"] == pytest.approx(0.1)
    assert result.rows[1]["net_return"] == pytest.approx(0.21)
    assert result.rows[1]["trades"] == {}


def test_unchanged_equal_weights_rebalance_after_price_drift() -> None:
    bars = {
        "A": {D0: _bar(), D1: _bar("1000", "1100"), D2: _bar("1100", "1100")},
        "B": {D0: _bar(), D1: _bar(), D2: _bar()},
    }
    decisions = (
        TargetDecision(D0, {"A": Decimal("0.5"), "B": Decimal("0.5")}),
        TargetDecision(D1, {"A": Decimal("0.5"), "B": Decimal("0.5")}),
    )
    result = _run(_dataset(days=(D0, D1, D2), bars=bars), decisions, end=D2)

    trades = result.rows[1]["trades"]
    assert Decimal(trades["A"]["notional_cents"]) == Decimal("-2500")
    assert Decimal(trades["B"]["notional_cents"]) == Decimal("2500")
    turnover = sum(abs(Decimal(item["notional_cents"])) for item in trades.values())
    assert turnover / Decimal("105000") == Decimal(1) / Decimal(21)


def test_missing_decision_holds_but_explicit_flat_exits_on_last_day() -> None:
    result = _run(
        _dataset(),
        (
            TargetDecision(D0, {"A": Decimal(1)}),
            TargetDecision(D2, {}),
        ),
        end=D3,
        costs=_costs(per_side_bps=10),
    )

    assert result.rows[0]["status"] == "hold"
    assert result.rows[1]["status"] == "target"
    assert result.rows[1]["trades"] == {}
    assert result.rows[2]["status"] == "hold"
    assert Decimal(result.rows[2]["transaction_cost_cents"]) > 0
    assert result.ending_holdings == {}


def test_final_close_target_is_pending_without_rewriting_daily_row() -> None:
    dataset = _dataset(days=(D0, D1, D2))
    decisions = (
        TargetDecision(D0, {"A": Decimal(1)}),
        TargetDecision(D1, {"B": Decimal(1)}),
    )

    short = _run(dataset, decisions, end=D1)
    extended = _run(dataset, decisions, end=D2)

    assert short.rows[0] == extended.rows[0]
    assert short.rows[0]["decision"] == {"B": "1"}
    assert short.rows[0]["status"] == "target"
    assert short.pending_decisions == (decisions[1],)
    assert extended.pending_decisions == ()


def test_missing_nonheld_marks_are_ignored_but_held_marks_fail() -> None:
    harmless = _dataset(
        bars={
            "A": {D0: _bar(), D1: _bar()},
            "B": {D0: _bar(), D1: _bar(None, None, volume=None)},
        },
        days=(D0, D1),
    )
    assert _run(harmless, (TargetDecision(D0, {"A": Decimal(1)}),)).rows

    broken = _dataset(
        bars={"A": {D0: _bar(), D1: _bar("1000", None)}},
        days=(D0, D1),
    )
    with pytest.raises(BacktestValidationError, match="close"):
        _run(broken, (TargetDecision(D0, {"A": Decimal(1)}),))


def test_missing_dataset_provenance_fails_before_replay() -> None:
    dataset = replace(_dataset(), provenance={})

    with pytest.raises(BacktestValidationError, match="provenance"):
        _run(dataset, (TargetDecision(D0, {"A": Decimal(1)}),))


def test_target_does_not_reallocate_a_missing_fill_or_departed_name() -> None:
    members = (
        Membership("A", "A", D0, D1, D0, D2),
        Membership("B", "B", D0, None, D0, None),
    )
    dataset = _dataset(membership=members)

    with pytest.raises(BacktestValidationError, match="effective membership"):
        _run(
            dataset,
            (TargetDecision(D0, {"A": Decimal("0.5"), "B": Decimal("0.5")}),),
        )


def test_split_is_nav_neutral() -> None:
    action = CorporateAction("A", D2, "split", D2, ratio=Decimal("2"))
    bars = {"A": {D0: _bar(), D1: _bar(), D2: _bar("500", "500")}}
    result = _run(
        _dataset(days=(D0, D1, D2), bars=bars, actions=(action,)),
        (TargetDecision(D0, {"A": Decimal(1)}),),
        end=D2,
    )

    assert result.rows[1]["net_return"] == pytest.approx(0)
    assert Decimal(result.ending_holdings["A"]) == Decimal("200")


def test_dividend_receivable_settles_on_first_session_after_payment_date() -> None:
    saturday = date(2026, 3, 7)
    action = CorporateAction(
        "A", D1, "dividend", D1, amount_cents=Decimal("10"), payment_date=saturday
    )
    result = _run(
        _dataset(days=(DM1, D0, D1, D2), actions=(action,)),
        (TargetDecision(DM1, {"A": Decimal(1)}),),
        start=D0,
        end=D2,
    )

    assert Decimal(result.rows[1]["receivables_cents"]) == Decimal("1000")
    assert Decimal(result.rows[2]["receivables_cents"]) == 0
    assert Decimal(result.rows[2]["cash_cents"]) == Decimal("1000")


def test_short_dividend_is_a_liability() -> None:
    action = CorporateAction("A", D2, "dividend", D2, amount_cents=Decimal("10"), payment_date=D3)
    result = _run(
        _dataset(days=(D0, D1, D2), actions=(action,)),
        (TargetDecision(D0, {"A": Decimal("-0.5"), "B": Decimal("0.5")}),),
        end=D2,
        book="neutral",
        max_gross=1,
    )

    assert Decimal(result.rows[1]["receivables_cents"]) == Decimal("-500")
    assert Decimal(result.rows[1]["nav_cents"]) == Decimal("99500")


def test_terminal_event_uses_sourced_value_and_removes_shares_without_mark() -> None:
    action = CorporateAction("A", D2, "terminal", D2, amount_cents=Decimal("1200"), payment_date=D3)
    bars = {"A": {D0: _bar(), D1: _bar(), D2: _bar(None, None, volume=None)}}
    result = _run(
        _dataset(days=(D0, D1, D2), bars=bars, actions=(action,)),
        (TargetDecision(D0, {"A": Decimal(1)}),),
        end=D2,
    )

    assert result.ending_holdings == {}
    assert Decimal(result.rows[1]["receivables_cents"]) == Decimal("120000")
    assert Decimal(result.rows[1]["nav_cents"]) == Decimal("120000")


def test_capacity_uses_complete_predecision_volume_not_fill_day_volume() -> None:
    bars = {
        "A": {
            D0: _bar(volume="1000"),
            D1: _bar(volume="1"),
        }
    }
    result = _run(
        _dataset(days=(D0, D1), bars=bars),
        (TargetDecision(D0, {"A": Decimal(1)}),),
        costs=_costs(max_participation=Decimal("0.2")),
    )

    assert Decimal(result.rows[0]["nav_cents"]) == Decimal("100000")


def test_incomplete_lagged_adv_fails_an_actual_trade() -> None:
    bars = {"A": {D0: _bar(volume=None), D1: _bar()}}
    with pytest.raises(BacktestValidationError, match="ADV"):
        _run(
            _dataset(days=(D0, D1), bars=bars),
            (TargetDecision(D0, {"A": Decimal(1)}),),
        )


def test_weekend_borrow_uses_actual_utc_elapsed_time_across_dst() -> None:
    decisions = (TargetDecision(D0, {"A": Decimal("-1"), "B": Decimal("1")}),)
    result = _run(
        _dataset(days=(D0, D1, D2)),
        decisions,
        end=D2,
        book="neutral",
        max_gross=2,
        costs=_costs(annual_borrow_bps=365),
    )

    # Monday charges 64.5 elapsed overnight hours plus 6.5 intraday hours.
    assert Decimal(result.rows[1]["borrow_cost_cents"]) == pytest.approx(
        Decimal(100_000) * Decimal("0.0365") * Decimal("71") / Decimal("8760")
    )


def test_new_monday_short_does_not_pay_prior_weekend_borrow() -> None:
    result = _run(
        _dataset(days=(D0, D1, D2)),
        (TargetDecision(D1, {"A": Decimal("-1"), "B": Decimal("1")}),),
        start=D2,
        end=D2,
        book="neutral",
        max_gross=2,
        costs=_costs(annual_borrow_bps=365),
    )

    assert Decimal(result.rows[0]["borrow_cost_cents"]) == pytest.approx(
        Decimal(100_000) * Decimal("0.0365") * Decimal("6.5") / Decimal("8760")
    )


def test_same_offset_weekend_borrow_uses_65_point_5_actual_hours() -> None:
    thursday = date(2026, 1, 8)
    friday = date(2026, 1, 9)
    monday = date(2026, 1, 12)
    decisions = (TargetDecision(thursday, {"A": Decimal("-1"), "B": Decimal("1")}),)
    result = _run(
        _dataset(days=(thursday, friday, monday)),
        decisions,
        start=friday,
        end=monday,
        book="neutral",
        max_gross=2,
        costs=_costs(annual_borrow_bps=365),
    )

    # Monday's row contains the 65.5-hour weekend plus 6.5-hour session.
    assert Decimal(result.rows[1]["borrow_cost_cents"]) == pytest.approx(
        Decimal(100_000) * Decimal("0.0365") * Decimal("72") / Decimal("8760")
    )


def test_unpaid_receivable_rebalance_accrues_financing_at_each_left_endpoint() -> None:
    action = CorporateAction(
        "A",
        D2,
        "dividend",
        D1,
        amount_cents=Decimal("10"),
        payment_date=D3,
    )
    result = _run(
        _dataset(actions=(action,)),
        (
            TargetDecision(D0, {"A": Decimal(1)}),
            TargetDecision(D1, {"A": Decimal(1)}),
        ),
        end=D3,
        costs=_costs(annual_financing_bps=365),
    )

    rate = Decimal("0.0365")
    first_intraday = Decimal(1000) * rate * Decimal("6.5") / Decimal("8760")
    negative_close_cash = Decimal(1000) + first_intraday
    next_overnight = negative_close_cash * rate * Decimal("17.5") / Decimal("8760")
    next_intraday = (first_intraday + next_overnight) * rate * Decimal("6.5") / Decimal("8760")
    assert Decimal(result.rows[1]["receivables_cents"]) == Decimal("1000")
    assert Decimal(result.rows[1]["cash_cents"]) == pytest.approx(-negative_close_cash)
    assert Decimal(result.rows[1]["financing_cost_cents"]) == pytest.approx(first_intraday)
    assert Decimal(result.rows[2]["receivables_cents"]) == 0
    assert Decimal(result.rows[2]["cash_cents"]) < 0
    assert Decimal(result.rows[2]["financing_cost_cents"]) == pytest.approx(
        next_overnight + next_intraday
    )


def test_replay_is_independent_of_and_does_not_mutate_caller_decimal_context() -> None:
    dataset = _dataset()
    decisions = (
        TargetDecision(
            D0,
            {"A": Decimal("0.333333333333333333"), "B": Decimal("0.666666666666666667")},
        ),
    )
    original_precision = getcontext().prec
    with localcontext() as caller_context:
        caller_context.prec = 6
        low_precision_rows = _run(
            dataset,
            decisions,
            costs=_costs(per_side_bps=10, slippage_bps=3),
        ).rows
        assert caller_context.prec == 6
    with localcontext() as caller_context:
        caller_context.prec = 42
        high_precision_rows = _run(
            dataset,
            decisions,
            costs=_costs(per_side_bps=10, slippage_bps=3),
        ).rows
        assert caller_context.prec == 42

    assert low_precision_rows == high_precision_rows
    assert getcontext().prec == original_precision


@pytest.mark.parametrize("hostile", [False, True])
def test_replay_ignores_caller_rounding_traps_and_exponent_limits(
    hostile: bool, monkeypatch
) -> None:
    dataset = _dataset()
    decisions = (TargetDecision(D0, {"A": Decimal(1)}),)
    expected = _run(dataset, decisions, costs=_costs(per_side_bps=10)).rows
    if hostile:
        for name, value in {
            "prec": 2,
            "rounding": ROUND_UP,
            "Emin": -1,
            "Emax": 1,
            "capitals": 0,
            "clamp": 1,
        }.items():
            monkeypatch.setattr(DefaultContext, name, value)
        for signal in DefaultContext.traps:
            monkeypatch.setitem(DefaultContext.traps, signal, True)
            monkeypatch.setitem(DefaultContext.flags, signal, True)
    for rounding in (ROUND_DOWN, ROUND_UP):
        with localcontext() as context:
            context.rounding = rounding
            if hostile:
                context.prec = 3
                context.Emin, context.Emax = -2, 2
                context.clamp, context.capitals = 1, 0
                context.traps[Inexact] = True
                context.traps[Rounded] = True
            context.flags[Rounded] = True
            before = repr(context)
            try:
                assert _run(dataset, decisions, costs=_costs(per_side_bps=10)).rows == expected
                with pytest.raises(BacktestValidationError):
                    _run(dataset, decisions, capital=0)
            finally:
                assert repr(context) == before


def test_r_float_tolerance_conversion_does_not_round_or_flag_caller_context() -> None:
    with localcontext() as context:
        context.prec = 1
        context.rounding = ROUND_DOWN
        before = repr(context)
        decision = TargetDecision.from_r_floats(D0, {"A": 1.0000000000001e-12})
        assert repr(context) == before
        assert decision.weights["A"] == Decimal("1.0000000000001e-12")
        with pytest.raises(BacktestValidationError, match="finite"):
            TargetDecision.from_r_floats(D0, {"A": float("nan")})
        assert repr(context) == before


def test_serialized_rows_are_identical_across_process_hash_seeds() -> None:
    source_root = Path(__file__).parents[3] / "src"
    script = textwrap.dedent(
        """
        import json
        from datetime import date, datetime, timezone
        from decimal import Decimal as D, localcontext

        from sibyl.research.r_backtest.accounting import CostSpec, TargetDecision, replay_target_book
        from sibyl.research.r_backtest.data import MarketSession, Membership, PriceBar, StrictDataset

        days = (date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7))
        sessions = tuple(
            MarketSession(
                day,
                datetime(day.year, day.month, day.day, 14, 30, tzinfo=timezone.utc),
                datetime(day.year, day.month, day.day, 21, 0, tzinfo=timezone.utc),
            )
            for day in days
        )
        ids = tuple(str(index) for index in range(37))
        prices = {}
        for index, security_id in enumerate(ids):
            last = D(1000) + D(index) * D("123.45678901234567890123456789")
            prices[security_id] = {
                days[0]: PriceBar(D(1000), D(1000), D(1000), D(1000), D("1e12")),
                days[1]: PriceBar(D(1000), D(1000), D(1000), D(1000), D("1e12")),
                days[2]: PriceBar(last, last, last, last, D("1e12")),
            }
        membership = tuple(
            Membership(security_id, security_id, days[0], None, days[0], None)
            for security_id in ids
        )
        dataset = StrictDataset(
            "determinism",
            sessions,
            prices,
            membership,
            (),
            "0" * 64,
            days[0],
            days[-1],
            {
                "schema_version": 1,
                "provider": "unit fixture",
                "price_basis": "raw",
                "generated_at": "2026-01-01T00:00:00+00:00",
                "sessions_source": "fixture",
                "membership_source": "fixture",
                "corporate_actions_source": "fixture",
            },
        )
        weights = {security_id: D("0.01") for security_id in ids[:-1]}
        weights[ids[-1]] = D("0.64")
        result = replay_target_book(
            dataset,
            (TargetDecision(days[0], weights), TargetDecision(days[1], weights)),
            start=days[1],
            end=days[2],
            capital_base_cents=100000,
            book="long_only",
            max_gross=1,
            costs=CostSpec(per_side_bps=D(1000), slippage_bps=D(1000)),
        )
        print(json.dumps(result.rows, sort_keys=True, separators=(",", ":")))
        """
    )
    outputs = []
    for seed in ("1", "2", "3"):
        environment = os.environ.copy()
        environment["PYTHONHASHSEED"] = seed
        environment["PYTHONPATH"] = str(source_root)
        completed = subprocess.run(
            [sys.executable, "-c", script],
            check=True,
            capture_output=True,
            text=True,
            env=environment,
        )
        outputs.append(completed.stdout)

    assert outputs[0] == outputs[1] == outputs[2]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("per_side_bps", True),
        ("slippage_bps", -1),
        ("slippage_bps", float("inf")),
        ("annual_borrow_bps", 10001),
        ("max_participation", 0),
        ("max_participation", Decimal("1.1")),
        ("adv_lookback", False),
        ("adv_lookback", 0),
    ],
)
def test_invalid_cost_inputs_fail(field: str, value: object) -> None:
    with pytest.raises(BacktestValidationError):
        _costs(**{field: value})


@pytest.mark.parametrize(
    ("book", "max_gross", "weights"),
    [
        ("long_only", 1, {"A": Decimal("-0.1")}),
        ("long_only", 1, {"A": Decimal("-0.0000000000001")}),
        ("long_only", 1, {"A": Decimal("1.1")}),
        ("neutral", 2, {"A": Decimal("-0.5"), "B": Decimal("0.4")}),
        ("neutral", 1, {"A": Decimal("-1"), "B": Decimal("1")}),
    ],
)
def test_book_constraints_fail(book: str, max_gross: object, weights: dict[str, Decimal]) -> None:
    with pytest.raises(BacktestValidationError):
        _run(
            _dataset(),
            (TargetDecision(D0, weights),),
            book=book,
            max_gross=max_gross,
        )


def test_exact_decimal_decision_does_not_inherit_tolerance_from_a_float() -> None:
    with pytest.raises(BacktestValidationError, match="from_r_floats"):
        TargetDecision(
            D0,
            {"A": Decimal("-0.0000000000001"), "B": 0.5},  # type: ignore[dict-item]
        )


def test_r_float_factory_stores_decimals_and_allows_only_aggregate_tolerance() -> None:
    decision = TargetDecision.from_r_floats(
        D0,
        {"A": 0.5000000000001, "B": -0.5},
    )

    assert decision.weights == {
        "A": Decimal("0.5000000000001"),
        "B": Decimal("-0.5"),
    }
    assert all(isinstance(value, Decimal) for value in decision.weights.values())
    result = _run(
        _dataset(),
        (decision,),
        book="neutral",
        max_gross=1,
    )
    assert result.ending_holdings


def test_r_float_factory_rejects_mixed_exact_decimal_input() -> None:
    with pytest.raises(BacktestValidationError, match="R-float"):
        TargetDecision.from_r_floats(
            D0,
            {"A": 0.5, "B": Decimal("-0.5")},  # type: ignore[dict-item]
        )


def test_nonpositive_nav_fails_loudly() -> None:
    action = CorporateAction("A", D2, "dividend", D2, amount_cents=Decimal("3000"), payment_date=D3)
    with pytest.raises(BacktestValidationError, match="NAV"):
        _run(
            _dataset(days=(D0, D1, D2), actions=(action,)),
            (TargetDecision(D0, {"A": Decimal("-0.5"), "B": Decimal("0.5")}),),
            end=D2,
            book="neutral",
            max_gross=1,
        )


def test_hold_only_session_fails_when_opening_nav_is_nonpositive() -> None:
    bars = {
        "A": {
            D0: _bar(),
            D1: _bar(),
            D2: _bar("4000", "1000"),
        },
        "B": {D0: _bar(), D1: _bar(), D2: _bar()},
    }
    dataset = _dataset(days=(D0, D1, D2), bars=bars)

    with pytest.raises(BacktestValidationError, match="opening NAV"):
        _run(
            dataset,
            (
                TargetDecision(
                    D0,
                    {"A": Decimal("-0.5"), "B": Decimal("0.5")},
                ),
            ),
            end=D2,
            book="neutral",
            max_gross=1,
        )


def test_row_nested_shapes_are_json_compatible_decimal_strings() -> None:
    result = _run(
        _dataset(),
        (TargetDecision(D0, {"A": Decimal(1)}),),
    )
    row = result.rows[0]

    assert isinstance(result.rows, list)
    assert set(row) == {
        "date",
        "gross_return",
        "net_return",
        "nav_cents",
        "cash_cents",
        "receivables_cents",
        "transaction_cost_cents",
        "borrow_cost_cents",
        "financing_cost_cents",
        "trades",
        "holdings",
        "decision",
        "status",
    }
    assert row["trades"]["A"] == {
        "shares": "100",
        "notional_cents": "100000",
    }
    assert row["holdings"]["A"] == {
        "shares": "100",
        "close_price_cents": "1000",
        "market_value_cents": "100000",
    }


@pytest.mark.parametrize("terminal_day", [D0, D1, D2])
def test_terminal_security_cannot_be_reentered_on_or_after_termination(
    terminal_day: date,
) -> None:
    """A stale membership row or quote must not resurrect a terminated ID."""

    terminal = CorporateAction(
        "A",
        terminal_day,
        "terminal",
        terminal_day,
        amount_cents=Decimal("1200"),
        payment_date=terminal_day,
    )
    dataset = _dataset(days=(D0, D1, D2, D3), actions=(terminal,))
    decision_day = D1 if terminal_day <= D1 else D2
    fill_day = D2 if decision_day == D1 else D3

    with pytest.raises(
        BacktestValidationError,
        match=rf"terminated security 'A'.*{fill_day.isoformat()}",
    ):
        _run(
            dataset,
            (TargetDecision(decision_day, {"A": Decimal(1)}),),
            start=decision_day,
            end=fill_day,
        )


@pytest.mark.parametrize("kind", ["split", "dividend", "terminal"])
def test_required_later_known_action_is_not_booked_retrospectively(kind: str) -> None:
    """A held-name event with future knowledge cannot establish today's NAV."""

    kwargs: dict[str, object]
    if kind == "split":
        kwargs = {"ratio": Decimal(2)}
    else:
        kwargs = {"amount_cents": Decimal(100), "payment_date": D3}
    action = CorporateAction("A", D2, kind, D3, **kwargs)  # type: ignore[arg-type]
    dataset = _dataset(actions=(action,))

    with pytest.raises(BacktestValidationError, match="not knowable until 2026-03-10"):
        _run(
            dataset,
            (TargetDecision(D0, {"A": Decimal(1)}),),
            start=D1,
            end=D2,
        )


def test_cash_only_replay_cannot_escape_combined_dataset_coverage() -> None:
    dataset = replace(_dataset(), coverage_end=D1)

    with pytest.raises(BacktestValidationError, match="outside dataset coverage"):
        _run(dataset, (), start=D2, end=D2)


@pytest.mark.parametrize("bad_version", [1.0, True])
def test_replay_provenance_schema_version_requires_nonbool_integer_one(
    bad_version: object,
) -> None:
    dataset = replace(
        _dataset(),
        provenance={**_dataset().provenance, "schema_version": bad_version},
    )

    with pytest.raises(BacktestValidationError, match="schema version"):
        _run(dataset, (), start=D1, end=D1)
