"""Strict, research-only share-and-cash replay for approved R backtests.

The replay is deliberately local and deterministic: it consumes only a validated
``StrictDataset`` and never fetches, fills, or infers market data.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, Never

from sibyl.research.r_backtest.data import (
    BacktestValidationError,
    CorporateAction,
    MarketSession,
    StrictDataset,
)

_BPS = Decimal("10000")
_SECONDS_PER_ACT_365F_YEAR = Decimal(365 * 24 * 60 * 60)
_WEIGHT_TOLERANCE = Decimal("1e-12")
_CONSERVATION_TOLERANCE = Decimal("1e-35")
_PROVENANCE_FIELDS = frozenset(
    {
        "schema_version",
        "provider",
        "price_basis",
        "generated_at",
        "sessions_source",
        "membership_source",
        "corporate_actions_source",
    }
)


def _fail(message: str) -> Never:
    raise BacktestValidationError(message)


def _decimal(value: object, *, label: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        _fail(f"{label} must be numeric")
    if isinstance(value, float) and not math.isfinite(value):
        _fail(f"{label} must be finite")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise BacktestValidationError(f"{label} must be numeric") from exc
    if not result.is_finite():
        _fail(f"{label} must be finite")
    return result


def _decimal_string(value: Decimal) -> str:
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


class _ValidatedWeights(dict[str, Decimal]):
    """Decimal weights plus the explicitly authorized aggregate tolerance."""

    def __init__(
        self,
        values: Mapping[str, Decimal] | None = None,
        *,
        aggregate_tolerance: Decimal = Decimal(0),
    ) -> None:
        super().__init__({} if values is None else values)
        self.aggregate_tolerance = aggregate_tolerance


@dataclass(frozen=True)
class CostSpec:
    """Declared static cost and capacity assumptions for one replay."""

    per_side_bps: Decimal = Decimal(0)
    slippage_bps: Decimal = Decimal(0)
    annual_borrow_bps: Decimal = Decimal(0)
    annual_financing_bps: Decimal = Decimal(0)
    max_participation: Decimal = Decimal(1)
    adv_lookback: int = 1

    def __post_init__(self) -> None:
        rate_limits = {
            "per_side_bps": Decimal("1000"),
            "slippage_bps": Decimal("1000"),
            "annual_borrow_bps": Decimal("10000"),
            "annual_financing_bps": Decimal("10000"),
        }
        for field_name, upper in rate_limits.items():
            value = _decimal(getattr(self, field_name), label=field_name)
            if value < 0 or value > upper:
                _fail(f"{field_name} must be between 0 and {upper} bps")
            object.__setattr__(self, field_name, value)

        participation = _decimal(
            self.max_participation, label="max_participation"
        )
        if participation <= 0 or participation > 1:
            _fail("max_participation must be in (0, 1]")
        object.__setattr__(self, "max_participation", participation)

        if (
            isinstance(self.adv_lookback, bool)
            or not isinstance(self.adv_lookback, int)
            or self.adv_lookback <= 0
        ):
            _fail("adv_lookback must be a positive integer")


@dataclass(frozen=True)
class TargetDecision:
    """A strict target-weight decision made with information through ``day``."""

    day: date
    weights: Mapping[str, Decimal]

    def __post_init__(self) -> None:
        if not isinstance(self.day, date) or isinstance(self.day, datetime):
            _fail("decision day must be a date")
        if not isinstance(self.weights, Mapping):
            _fail("decision weights must be a mapping")
        normalized = _ValidatedWeights()
        for security_id, raw_weight in self.weights.items():
            if not isinstance(security_id, str) or not security_id.strip():
                _fail("decision security IDs must be nonempty strings")
            if not isinstance(raw_weight, Decimal):
                _fail(
                    "decision weights must be Decimal; use from_r_floats for "
                    "an R numeric vector"
                )
            weight = _decimal(
                raw_weight, label=f"decision weight for {security_id!r}"
            )
            normalized[security_id] = weight
        object.__setattr__(self, "weights", normalized)

    @classmethod
    def from_r_floats(
        cls, day: date, weights: Mapping[str, float]
    ) -> TargetDecision:
        """Convert one R numeric target vector to stored Decimal weights.

        R numerics cross the process boundary as binary floats. This factory is
        the only path that grants the documented aggregate ``1e-12`` conversion
        tolerance; the regular constructor remains exact-Decimal-only.
        """

        if not isinstance(weights, Mapping):
            _fail("R-float decision weights must be a mapping")
        converted: dict[str, Decimal] = {}
        for security_id, raw_weight in weights.items():
            if not isinstance(raw_weight, float):
                _fail("R-float decision weights must contain only floats")
            value = _decimal(
                raw_weight, label=f"R-float decision weight for {security_id!r}"
            )
            if abs(value) <= _WEIGHT_TOLERANCE:
                value = Decimal(0)
            converted[security_id] = value
        decision = cls(day, converted)
        object.__setattr__(
            decision,
            "weights",
            _ValidatedWeights(
                converted, aggregate_tolerance=_WEIGHT_TOLERANCE
            ),
        )
        return decision


@dataclass(frozen=True)
class ReplayResult:
    """Replay rows plus horizon-dependent state kept outside those rows."""

    rows: list[dict[str, Any]]
    pending_decisions: tuple[TargetDecision, ...]
    ending_holdings: dict[str, str]


@dataclass
class _Receivable:
    payment_date: date
    amount_cents: Decimal


def _validate_book(
    decision: TargetDecision, *, book: str, max_gross: Decimal
) -> None:
    weights = tuple(
        decision.weights[security_id] for security_id in sorted(decision.weights)
    )
    tolerance = (
        decision.weights.aggregate_tolerance
        if isinstance(decision.weights, _ValidatedWeights)
        else Decimal(0)
    )
    gross = sum((abs(weight) for weight in weights), Decimal(0))
    if gross > max_gross + tolerance:
        _fail(
            f"decision {decision.day} gross {gross} exceeds max_gross {max_gross}"
        )
    if book == "long_only":
        if any(weight < -tolerance for weight in weights):
            _fail(f"decision {decision.day} has a negative long-only weight")
        net = sum(weights, Decimal(0))
        if net > Decimal(1) + tolerance:
            _fail(f"decision {decision.day} long-only weights exceed 1")
    elif abs(sum(weights, Decimal(0))) > tolerance:
        _fail(f"decision {decision.day} neutral weights do not sum to zero")


def _validate_dataset_provenance(dataset: StrictDataset) -> None:
    if set(dataset.provenance) != _PROVENANCE_FIELDS:
        _fail("dataset provenance is missing or has an unexpected shape")
    if (
        type(dataset.provenance["schema_version"]) is not int
        or dataset.provenance["schema_version"] != 1
    ):
        _fail("dataset provenance has an unsupported schema version")
    if dataset.provenance["price_basis"] != "raw":
        _fail("dataset provenance must declare raw prices")
    for field in _PROVENANCE_FIELDS - {"schema_version"}:
        value = dataset.provenance[field]
        if not isinstance(value, str) or not value.strip():
            _fail(f"dataset provenance {field!r} must be a nonempty string")
    if len(dataset.manifest_hash) != 64 or any(
        character not in "0123456789abcdef" for character in dataset.manifest_hash
    ):
        _fail("dataset provenance manifest hash is invalid")


def _required_price(
    dataset: StrictDataset, security_id: str, day: date, field: str
) -> Decimal:
    security_prices = dataset.prices.get(security_id)
    if security_prices is None:
        _fail(f"missing prices for required security {security_id!r}")
    bar = security_prices.get(day)
    if bar is None:
        _fail(f"missing required price bar for {security_id!r} on {day}")
    value = bar.open_cents if field == "open" else bar.close_cents
    if value is None or value <= 0:
        _fail(f"missing or nonpositive required {field} for {security_id!r} on {day}")
    return value


def _actual_member(dataset: StrictDataset, security_id: str, day: date) -> bool:
    return any(
        row.security_id == security_id
        and row.effective_from <= day
        and (row.effective_to is None or day < row.effective_to)
        for row in dataset.membership
    )


def _elapsed_years(left: datetime, right: datetime) -> Decimal:
    if left.tzinfo is None or left.utcoffset() is None:
        _fail("session timestamps must be timezone-aware")
    if right.tzinfo is None or right.utcoffset() is None:
        _fail("session timestamps must be timezone-aware")
    delta = right.astimezone(UTC) - left.astimezone(UTC)
    microseconds = (
        delta.days * 86_400_000_000
        + delta.seconds * 1_000_000
        + delta.microseconds
    )
    if microseconds < 0:
        _fail("session clock moves backwards")
    return Decimal(microseconds) / Decimal(1_000_000) / _SECONDS_PER_ACT_365F_YEAR


def _accrual(
    *,
    short_value: Decimal,
    cash: Decimal,
    years: Decimal,
    costs: CostSpec,
) -> tuple[Decimal, Decimal]:
    borrow = short_value * (costs.annual_borrow_bps / _BPS) * years
    financing = max(-cash, Decimal(0)) * (
        costs.annual_financing_bps / _BPS
    ) * years
    return borrow, financing


def _receivables_total(receivables: Sequence[_Receivable]) -> Decimal:
    ordered = sorted(
        receivables, key=lambda item: (item.payment_date, item.amount_cents)
    )
    return sum((item.amount_cents for item in ordered), Decimal(0))


def _security_value_total(values: Mapping[str, Decimal]) -> Decimal:
    return sum((values[security_id] for security_id in sorted(values)), Decimal(0))


def _apply_actions(
    actions: Sequence[CorporateAction],
    *,
    holdings: dict[str, Decimal],
    receivables: list[_Receivable],
) -> None:
    for action in sorted(
        actions,
        key=lambda item: (
            item.kind != "split",
            item.security_id,
            item.kind,
            item.payment_date or item.day,
        ),
    ):
        shares = holdings.get(action.security_id, Decimal(0))
        if shares != 0 and action.known_from > action.day:
            _fail(
                f"{action.kind} for held security {action.security_id!r} on "
                f"{action.day} was not knowable until {action.known_from}"
            )
        if action.kind == "split":
            if action.ratio is None or action.ratio <= 0:
                _fail(f"split for {action.security_id!r} lacks a positive ratio")
            if shares != 0:
                holdings[action.security_id] = shares * action.ratio
            continue
        if action.amount_cents is None or action.payment_date is None:
            _fail(f"{action.kind} for {action.security_id!r} lacks sourced cash terms")
        amount = shares * action.amount_cents
        if amount != 0:
            receivables.append(_Receivable(action.payment_date, amount))
        if action.kind == "terminal":
            holdings.pop(action.security_id, None)


def _settle_receivables(
    day: date, receivables: list[_Receivable], cash: Decimal
) -> Decimal:
    unsettled: list[_Receivable] = []
    for item in sorted(
        receivables, key=lambda value: (value.payment_date, value.amount_cents)
    ):
        if item.payment_date <= day:
            cash += item.amount_cents
        else:
            unsettled.append(item)
    receivables[:] = unsettled
    return cash


def _marked_values(
    dataset: StrictDataset,
    holdings: Mapping[str, Decimal],
    day: date,
    field: str,
) -> dict[str, Decimal]:
    return {
        security_id: shares * _required_price(dataset, security_id, day, field)
        for security_id, shares in sorted(holdings.items())
        if shares != 0
    }


def _solve_post_cost_nav(
    pre_nav: Decimal,
    *,
    weights: Mapping[str, Decimal],
    old_values: Mapping[str, Decimal],
    transaction_rate: Decimal,
) -> Decimal:
    if transaction_rate == 0:
        return pre_nav

    security_ids = sorted(frozenset(weights) | frozenset(old_values))

    def residual(candidate: Decimal) -> Decimal:
        turnover = sum(
            (
                abs(
                    weights.get(security_id, Decimal(0)) * candidate
                    - old_values.get(security_id, Decimal(0))
                )
                for security_id in security_ids
            ),
            Decimal(0),
        )
        return candidate + transaction_rate * turnover - pre_nav

    low = Decimal(0)
    if residual(low) > 0:
        _fail("transaction costs exhaust NAV")
    gross = sum(
        (abs(weights[security_id]) for security_id in sorted(weights)),
        Decimal(0),
    )
    high = pre_nav / (Decimal(1) - transaction_rate * gross)
    if residual(high) < 0:
        _fail("could not bound the self-financing target")
    for _ in range(256):
        midpoint = (low + high) / 2
        if midpoint == low or midpoint == high:
            break
        if residual(midpoint) <= 0:
            low = midpoint
        else:
            high = midpoint
    if low <= 0:
        _fail("transaction costs leave nonpositive NAV")
    return low


def _adv_cents(
    dataset: StrictDataset,
    *,
    security_id: str,
    decision_index: int,
    costs: CostSpec,
) -> Decimal:
    lookback = costs.adv_lookback
    if decision_index + 1 < lookback:
        _fail(f"incomplete ADV history for {security_id!r}")
    values: list[Decimal] = []
    for session in dataset.sessions[decision_index - lookback + 1 : decision_index + 1]:
        bar = dataset.prices.get(security_id, {}).get(session.day)
        if bar is None or bar.close_cents is None or bar.close_cents <= 0:
            _fail(f"incomplete ADV close history for {security_id!r}")
        if bar.volume is None or bar.volume < 0:
            _fail(f"incomplete ADV volume history for {security_id!r}")
        values.append(bar.close_cents * bar.volume)
    return sum(values, Decimal(0)) / Decimal(lookback)


def _execute_target(
    dataset: StrictDataset,
    decision: TargetDecision,
    *,
    fill_session: MarketSession,
    session_index: Mapping[date, int],
    holdings: dict[str, Decimal],
    cash: Decimal,
    receivables: Sequence[_Receivable],
    costs: CostSpec,
) -> tuple[Decimal, dict[str, dict[str, str]], Decimal]:
    weights = {
        security_id: weight
        for security_id, weight in decision.weights.items()
        if weight != 0
    }
    known_members = dataset.members_on(decision.day, known_on=decision.day)
    for security_id in weights:
        if security_id not in known_members:
            _fail(
                f"target {security_id!r} was not known as a member on {decision.day}"
            )
        if not _actual_member(dataset, security_id, fill_session.day):
            _fail(
                f"target {security_id!r} lacks actual effective membership on "
                f"{fill_session.day}"
            )
        terminal = next(
            (
                action
                for action in dataset.actions
                if action.security_id == security_id
                and action.kind == "terminal"
                and action.day <= fill_session.day
            ),
            None,
        )
        if terminal is not None:
            _fail(
                f"target references terminated security {security_id!r} on "
                f"{fill_session.day} (terminal event {terminal.day})"
            )

    old_values = _marked_values(dataset, holdings, fill_session.day, "open")
    for security_id in weights:
        if security_id not in old_values:
            _required_price(dataset, security_id, fill_session.day, "open")
    pre_nav = cash + _security_value_total(old_values) + _receivables_total(receivables)
    if pre_nav <= 0:
        _fail(f"nonpositive NAV before target execution on {fill_session.day}")
    transaction_rate = (costs.per_side_bps + costs.slippage_bps) / _BPS
    post_nav = _solve_post_cost_nav(
        pre_nav,
        weights=weights,
        old_values=old_values,
        transaction_rate=transaction_rate,
    )

    trades: dict[str, dict[str, str]] = {}
    new_holdings: dict[str, Decimal] = {}
    signed_notional = Decimal(0)
    absolute_notional = Decimal(0)
    for security_id in sorted(frozenset(weights) | frozenset(holdings)):
        price = _required_price(dataset, security_id, fill_session.day, "open")
        target_value = weights.get(security_id, Decimal(0)) * post_nav
        target_shares = target_value / price
        old_shares = holdings.get(security_id, Decimal(0))
        delta_shares = target_shares - old_shares
        # Values define the target and therefore the traded notional.  Reusing
        # rounded fractional shares here would introduce a context-precision
        # tail (for example, 52500 / 1100 * 1100) into otherwise exact money.
        notional = target_value - old_values.get(security_id, Decimal(0))
        if notional != 0:
            adv = _adv_cents(
                dataset,
                security_id=security_id,
                decision_index=session_index[decision.day],
                costs=costs,
            )
            if abs(notional) > costs.max_participation * adv:
                _fail(
                    f"trade for {security_id!r} exceeds max_participation of ADV"
                )
            trades[security_id] = {
                "shares": _decimal_string(delta_shares),
                "notional_cents": _decimal_string(notional),
            }
            signed_notional += notional
            absolute_notional += abs(notional)
        if target_shares != 0:
            new_holdings[security_id] = target_shares

    transaction_cost = absolute_notional * transaction_rate
    cash -= signed_notional + transaction_cost
    holdings.clear()
    holdings.update(new_holdings)
    conserved = cash + sum(
        (
            shares * _required_price(dataset, security_id, fill_session.day, "open")
            for security_id, shares in sorted(holdings.items())
        ),
        Decimal(0),
    ) + _receivables_total(receivables)
    tolerance = max(abs(post_nav), Decimal(1)) * _CONSERVATION_TOLERANCE
    if abs(conserved - post_nav) > tolerance:
        _fail(f"cash/share conservation failed on {fill_session.day}")
    return cash, trades, transaction_cost


def _serialize_holdings(
    dataset: StrictDataset,
    holdings: Mapping[str, Decimal],
    day: date,
) -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for security_id in sorted(holdings):
        shares = holdings[security_id]
        close = _required_price(dataset, security_id, day, "close")
        result[security_id] = {
            "shares": _decimal_string(shares),
            "close_price_cents": _decimal_string(close),
            "market_value_cents": _decimal_string(shares * close),
        }
    return result


def replay_target_book(
    dataset: StrictDataset,
    decisions: Sequence[TargetDecision],
    *,
    start: date,
    end: date,
    capital_base_cents: int,
    book: str,
    max_gross: object,
    costs: CostSpec,
) -> ReplayResult:
    """Replay close decisions into next-session-open fractional-share fills."""

    with localcontext() as context:
        context.prec = 50
        if not isinstance(dataset, StrictDataset):
            _fail("dataset must be a StrictDataset")
        _validate_dataset_provenance(dataset)
        if not isinstance(start, date) or isinstance(start, datetime):
            _fail("start must be a date")
        if not isinstance(end, date) or isinstance(end, datetime):
            _fail("end must be a date")
        if start > end:
            _fail("start must not be after end")
        if (
            start < dataset.coverage_start
            or start > dataset.coverage_end
            or end < dataset.coverage_start
            or end > dataset.coverage_end
        ):
            _fail("replay start/end are outside dataset coverage")
        if (
            isinstance(capital_base_cents, bool)
            or not isinstance(capital_base_cents, int)
            or capital_base_cents <= 0
        ):
            _fail("capital_base_cents must be a positive integer")
        if book not in {"neutral", "long_only"}:
            _fail("book must be 'neutral' or 'long_only'")
        gross_cap = _decimal(max_gross, label="max_gross")
        if gross_cap <= 0 or gross_cap > 3:
            _fail("max_gross must be positive and at most 3")
        if not isinstance(costs, CostSpec):
            _fail("costs must be a CostSpec")
        transaction_rate = (costs.per_side_bps + costs.slippage_bps) / _BPS
        if transaction_rate * gross_cap >= 1:
            _fail("total transaction rate times max_gross must be less than 1")

        sessions = dataset.sessions
        session_index = {session.day: index for index, session in enumerate(sessions)}
        if len(session_index) != len(sessions):
            _fail("dataset has duplicate session labels")
        if start not in session_index or end not in session_index:
            _fail("start and end must be supplied canonical sessions")
        start_index = session_index[start]
        end_index = session_index[end]
        if start_index > end_index:
            _fail("start must not be after end in the canonical calendar")

        by_day: dict[date, TargetDecision] = {}
        for decision in decisions:
            if not isinstance(decision, TargetDecision):
                _fail("decisions must contain TargetDecision objects")
            if decision.day in by_day:
                _fail(f"duplicate decision for {decision.day}")
            if decision.day not in session_index:
                _fail(f"decision {decision.day} is not a canonical session")
            if (
                decision.day < dataset.coverage_start
                or decision.day > dataset.coverage_end
            ):
                _fail(f"decision {decision.day} is outside dataset coverage")
            if session_index[decision.day] > end_index:
                _fail(f"decision {decision.day} is after replay end")
            _validate_book(decision, book=book, max_gross=gross_cap)
            by_day[decision.day] = decision

        execution_by_day: dict[date, TargetDecision] = {}
        pending: list[TargetDecision] = []
        for decision in by_day.values():
            index = session_index[decision.day]
            fill = sessions[index + 1] if index + 1 < len(sessions) else None
            if fill is None or fill.day > end:
                pending.append(decision)
                continue
            if fill.day < start:
                _fail(
                    f"decision {decision.day} would execute before replay start"
                )
            execution_by_day[fill.day] = decision

        holdings: dict[str, Decimal] = {}
        receivables: list[_Receivable] = []
        cash = Decimal(capital_base_cents)
        prior_nav = Decimal(capital_base_cents)
        prior_session: MarketSession | None = None
        prior_close_values: dict[str, Decimal] = {}
        rows: list[dict[str, Any]] = []

        for session in sessions[start_index : end_index + 1]:
            borrow_cost = Decimal(0)
            financing_cost = Decimal(0)
            if prior_session is not None:
                overnight_years = _elapsed_years(
                    prior_session.close_at, session.open_at
                )
                overnight_borrow, overnight_financing = _accrual(
                    short_value=sum(
                        (
                            -prior_close_values[security_id]
                            for security_id in sorted(prior_close_values)
                            if prior_close_values[security_id] < 0
                        ),
                        Decimal(0),
                    ),
                    cash=cash,
                    years=overnight_years,
                    costs=costs,
                )
                borrow_cost += overnight_borrow
                financing_cost += overnight_financing
                cash -= overnight_borrow + overnight_financing

            _apply_actions(
                tuple(action for action in dataset.actions if action.day == session.day),
                holdings=holdings,
                receivables=receivables,
            )
            cash = _settle_receivables(session.day, receivables, cash)

            opening_values = _marked_values(
                dataset, holdings, session.day, "open"
            )
            opening_nav = (
                cash
                + _security_value_total(opening_values)
                + _receivables_total(receivables)
            )
            if opening_nav <= 0:
                _fail(f"nonpositive opening NAV on {session.day}")

            trades: dict[str, dict[str, str]] = {}
            transaction_cost = Decimal(0)
            executing = execution_by_day.get(session.day)
            if executing is not None:
                cash, trades, transaction_cost = _execute_target(
                    dataset,
                    executing,
                    fill_session=session,
                    session_index=session_index,
                    holdings=holdings,
                    cash=cash,
                    receivables=receivables,
                    costs=costs,
                )

            open_values = _marked_values(dataset, holdings, session.day, "open")
            intraday_years = _elapsed_years(session.open_at, session.close_at)
            intraday_borrow, intraday_financing = _accrual(
                short_value=sum(
                    (
                        -open_values[security_id]
                        for security_id in sorted(open_values)
                        if open_values[security_id] < 0
                    ),
                    Decimal(0),
                ),
                cash=cash,
                years=intraday_years,
                costs=costs,
            )
            borrow_cost += intraday_borrow
            financing_cost += intraday_financing
            cash -= intraday_borrow + intraday_financing

            close_values = _marked_values(dataset, holdings, session.day, "close")
            nav = (
                cash
                + _security_value_total(close_values)
                + _receivables_total(receivables)
            )
            if nav <= 0:
                _fail(f"nonpositive NAV at close on {session.day}")
            net_return = nav / prior_nav - 1
            explicit_costs = transaction_cost + borrow_cost + financing_cost
            gross_return = net_return + explicit_costs / prior_nav
            todays_decision = by_day.get(session.day)
            rows.append(
                {
                    "date": session.day.isoformat(),
                    "gross_return": float(gross_return),
                    "net_return": float(net_return),
                    "nav_cents": _decimal_string(nav),
                    "cash_cents": _decimal_string(cash),
                    "receivables_cents": _decimal_string(
                        _receivables_total(receivables)
                    ),
                    "transaction_cost_cents": _decimal_string(transaction_cost),
                    "borrow_cost_cents": _decimal_string(borrow_cost),
                    "financing_cost_cents": _decimal_string(financing_cost),
                    "trades": trades,
                    "holdings": _serialize_holdings(
                        dataset, holdings, session.day
                    ),
                    "decision": (
                        None
                        if todays_decision is None
                        else {
                            security_id: _decimal_string(weight)
                            for security_id, weight in sorted(
                                todays_decision.weights.items()
                            )
                        }
                    ),
                    "status": "hold" if todays_decision is None else "target",
                }
            )
            prior_nav = nav
            prior_session = session
            prior_close_values = close_values

        return ReplayResult(
            rows=rows,
            pending_decisions=tuple(sorted(pending, key=lambda item: item.day)),
            ending_holdings={
                security_id: _decimal_string(shares)
                for security_id, shares in sorted(holdings.items())
            },
        )


__all__ = ["CostSpec", "ReplayResult", "TargetDecision", "replay_target_book"]
