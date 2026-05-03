"""Tests for RollScheduler — futures roll-signal generation policy.

Three invariants:

1. Roll signal fires on the trigger date (FND-N for physical, expiry-N for cash).
2. Held contract resolves correctly across CME month-code conventions
   (ES quarterly, CL monthly, ZN quarterly, VX monthly).
3. Back month is the next contract in the family's cycle, with year-wrap.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from sibyl.markets.base import Position, Side
from sibyl.markets.futures_registry import FuturesContractRegistry
from sibyl.markets.roll_scheduler import (
    RollScheduler,
    RollSchedulerConfig,
    RollWindow,
    default_overrides,
)


@pytest.fixture(scope="module")
def registry() -> FuturesContractRegistry:
    return FuturesContractRegistry()


@pytest.fixture
def scheduler(registry: FuturesContractRegistry) -> RollScheduler:
    return RollScheduler(registry, RollSchedulerConfig(overrides=default_overrides()))


def _es_long(contract_month: str = "M26", quantity: int = 1) -> Position:
    return Position(
        contract_id=f"ES{contract_month}",
        side=Side.BUY,
        quantity=quantity,
        avg_entry_cents=527_500,
        multiplier=50,
    )


def _zn_long() -> Position:
    return Position(
        contract_id="ZNM26",
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=11_000,
        multiplier=1000,
    )


def _vx_long() -> Position:
    return Position(
        contract_id="VXK26",  # May 2026
        side=Side.BUY,
        quantity=1,
        avg_entry_cents=2_000,
        multiplier=1000,
    )


# ---------------------------------------------------------------------------
# Trigger timing — cash-settled contracts (ES)
# ---------------------------------------------------------------------------


def test_es_long_fires_roll_8_days_before_expiry(scheduler: RollScheduler) -> None:
    """ESM26 expires 2026-06-19. Default window: 8 days before. So 2026-06-11
    is the first date the scheduler should emit a roll signal."""
    pos = _es_long()
    # 1 day before window: no signal
    signals = scheduler.evaluate([pos], as_of=date(2026, 6, 10))
    assert signals == []
    # On window: signal fires
    signals = scheduler.evaluate([pos], as_of=date(2026, 6, 11))
    assert len(signals) == 1
    sig = signals[0]
    assert sig.family_root == "ES"
    assert sig.near_instrument.contract_month == "M26"
    assert sig.far_instrument.contract_month == "U26"
    assert "expiry_window" in sig.reason


def test_es_long_no_signal_well_before_window(scheduler: RollScheduler) -> None:
    pos = _es_long()
    signals = scheduler.evaluate([pos], as_of=date(2026, 5, 2))
    assert signals == []


# ---------------------------------------------------------------------------
# Trigger timing — physical-delivery contracts (ZN)
# ---------------------------------------------------------------------------


def test_zn_long_fires_roll_10_days_before_fnd(scheduler: RollScheduler) -> None:
    """ZNM26 last_trading_day computed by registry; FND offset = -30. So FND
    is ~30 days before expiry. Trigger = FND - 10 days. Compute and verify."""
    pos = _zn_long()
    registry = scheduler.registry
    zn = registry.front_month("ZN", as_of=date(2026, 5, 2))
    assert zn.first_notice_day is not None
    trigger = zn.first_notice_day - timedelta(days=10)

    # Day before trigger: no signal
    signals = scheduler.evaluate([pos], as_of=trigger - timedelta(days=1))
    assert signals == []
    # On trigger: signal fires
    signals = scheduler.evaluate([pos], as_of=trigger)
    assert len(signals) == 1
    sig = signals[0]
    assert sig.family_root == "ZN"
    assert "fnd_imminent" in sig.reason


# ---------------------------------------------------------------------------
# Pair semantics — close-near + open-far
# ---------------------------------------------------------------------------


def test_long_es_roll_closes_long_near_and_opens_long_far(scheduler: RollScheduler) -> None:
    pos = _es_long(quantity=2)
    signals = scheduler.evaluate([pos], as_of=date(2026, 6, 11))
    sig = signals[0]
    # Long position rolling: close near (sell 2) + open far (buy 2)
    assert sig.near_quantity == -2  # negative = close-from-long
    assert sig.far_quantity == 2  # positive = open long
    assert sig.near_quantity == -sig.far_quantity


def test_short_es_roll_inverts_signs(scheduler: RollScheduler) -> None:
    pos = Position(
        contract_id="ESM26",
        side=Side.SELL,
        quantity=3,
        avg_entry_cents=527_500,
        multiplier=50,
    )
    signals = scheduler.evaluate([pos], as_of=date(2026, 6, 11))
    sig = signals[0]
    # Short position rolling: close near (buy 3) + open far (sell 3)
    assert sig.near_quantity == 3
    assert sig.far_quantity == -3


# ---------------------------------------------------------------------------
# Back-month resolution
# ---------------------------------------------------------------------------


def test_back_month_for_z_wraps_to_next_year_h(scheduler: RollScheduler) -> None:
    """Holding ESZ26 (Dec 2026), back month is ESH27 (March 2027) — year wrap."""
    pos = _es_long(contract_month="Z26")
    # ESZ26 expires 2026-12-18. Trigger = 8 days before = 2026-12-10
    signals = scheduler.evaluate([pos], as_of=date(2026, 12, 10))
    assert len(signals) == 1
    sig = signals[0]
    assert sig.near_instrument.contract_month == "Z26"
    assert sig.far_instrument.contract_month == "H27"
    assert sig.far_instrument.expiry_date.year == 2027


def test_back_month_for_vix_uses_monthly_cycle(scheduler: RollScheduler) -> None:
    """VIX has a monthly cycle (all 12 month codes). Holding VXK26 (May 2026)
    rolls to VXM26 (June 2026), not VXN26."""
    pos = _vx_long()
    registry = scheduler.registry
    held = registry.resolve("VX", 2026, "K")
    trigger = held.last_trading_day - timedelta(days=3)
    signals = scheduler.evaluate([pos], as_of=trigger)
    assert len(signals) == 1
    sig = signals[0]
    assert sig.near_instrument.contract_month == "K26"
    assert sig.far_instrument.contract_month == "M26"  # next monthly code


# ---------------------------------------------------------------------------
# Non-futures positions are skipped
# ---------------------------------------------------------------------------


def test_non_futures_position_skipped(scheduler: RollScheduler) -> None:
    """Kalshi prediction-market position should not produce a roll signal."""
    pos = Position(
        contract_id="KXBTC-26MAY02-T55000",
        side=Side.YES,
        quantity=10,
        avg_entry_cents=50,
    )
    signals = scheduler.evaluate([pos], as_of=date(2026, 5, 2))
    assert signals == []


def test_zero_quantity_position_skipped(scheduler: RollScheduler) -> None:
    pos = _es_long(quantity=0)
    signals = scheduler.evaluate([pos], as_of=date(2026, 6, 11))
    assert signals == []


def test_disabled_scheduler_emits_nothing(registry: FuturesContractRegistry) -> None:
    config = RollSchedulerConfig(enabled=False, overrides=default_overrides())
    sched = RollScheduler(registry, config)
    signals = sched.evaluate([_es_long()], as_of=date(2026, 6, 11))
    assert signals == []


# ---------------------------------------------------------------------------
# next_roll_date — dashboard surfacing
# ---------------------------------------------------------------------------


def test_next_roll_date_es(scheduler: RollScheduler) -> None:
    """As of 2026-05-02, ES front month is M26 (June). Trigger = 2026-06-11."""
    next_roll = scheduler.next_roll_date("ES", as_of=date(2026, 5, 2))
    assert next_roll == date(2026, 6, 11)


def test_next_roll_date_unknown_family(scheduler: RollScheduler) -> None:
    assert scheduler.next_roll_date("XYZ", as_of=date(2026, 5, 2)) is None


# ---------------------------------------------------------------------------
# Per-family policy overrides
# ---------------------------------------------------------------------------


def test_treasury_uses_longer_window_than_es(scheduler: RollScheduler) -> None:
    """ZN window is 10 days before FND; ES window is 8 days before expiry.
    Confirm seed defaults are honored."""
    es_window = scheduler.config.window_for("ES")
    zn_window = scheduler.config.window_for("ZN")
    assert es_window.days_before_expiry == 8
    assert zn_window.days_before_fnd == 10


def test_unknown_family_uses_default_window(scheduler: RollScheduler) -> None:
    """A family with no override should fall back to the default."""
    window = scheduler.config.window_for("XYZ")
    assert window.days_before_fnd == scheduler.config.default_days_before_fnd
    assert window.days_before_expiry == scheduler.config.default_days_before_expiry


def test_custom_target_spread_propagates_to_signal(
    registry: FuturesContractRegistry,
) -> None:
    """A roll window with target_spread_cents set should appear in emitted signals."""
    overrides = default_overrides()
    overrides["ES"] = RollWindow("ES", days_before_expiry=8, target_spread_cents=15)
    sched = RollScheduler(registry, RollSchedulerConfig(overrides=overrides))
    signals = sched.evaluate([_es_long()], as_of=date(2026, 6, 11))
    assert signals[0].target_spread_cents == 15


# ---------------------------------------------------------------------------
# Pair_id is unique per (family, near, far, date)
# ---------------------------------------------------------------------------


def test_pair_id_encodes_full_roll_context(scheduler: RollScheduler) -> None:
    pos = _es_long()
    signals = scheduler.evaluate([pos], as_of=date(2026, 6, 11))
    pair_id = signals[0].pair_id
    assert "ES" in pair_id
    assert "M26" in pair_id  # near contract
    assert "U26" in pair_id  # far contract
    assert "2026-06-11" in pair_id
